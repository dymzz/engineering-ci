"""Trivy inventory, SBOM conversion, independent vulnerability evaluation & native rule tests (IP09.S3)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from engineering_ci import check_contract, tool_assets
from engineering_ci.security import trivy

BINARY = os.environ.get("TRIVY_BIN") or shutil.which("trivy")
_HAS_PINNED_TRIVY = False
if BINARY and os.name == "nt":
    try:
        _HAS_PINNED_TRIVY = (
            hashlib.sha256(Path(BINARY).read_bytes()).hexdigest()
            == trivy.TRIVY_WINDOWS_X64_SHA256
        )
    except OSError:
        _HAS_PINNED_TRIVY = False

requires_trivy = pytest.mark.skipif(
    not _HAS_PINNED_TRIVY,
    reason="pinned Windows x64 Trivy 0.76.1 binary is not available",
)


def _make_fake_trivy_asset(
    tmp_path: Path,
) -> tuple[Path, tool_assets.PreparedToolAsset]:
    fake_bin = tmp_path / ("trivy-fake.exe" if os.name == "nt" else "trivy-fake")
    raw = b"synthetic-trivy-binary-bytes-0.76.1"
    fake_bin.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    asset = tool_assets.bind_prepared_asset(
        tool_assets.ToolAssetRef(
            tool_id="trivy",
            tool_id_source="eci_pinned_asset",
            version=trivy.TRIVY_VERSION,
            platform=trivy._canonical_host_platform(),
            source="https://example.invalid/trivy-0.76.1",
            artifact_sha256=sha,
        ),
        tool_assets.ToolAccessRef(
            access_id="trivy/scan",
            authority="eci_local_entry",
            tool_id="trivy",
        ),
        executable_path=str(fake_bin),
        executable_sha256=sha,
    )
    return fake_bin, asset


class _FakeTrivyRunner:
    """Deterministic Trivy subprocess double preserving exact CLI contract."""

    def __init__(
        self,
        *,
        db_updated_at: str | None = "2026-11-16T01:11:02Z",
        db_version: int | None = 2,
        check_bundle_digest: str | None = "sha256:" + "a" * 64,
        inventory_doc: dict | None = None,
        sbom_cdx_doc: dict | None = None,
        sbom_spdx_doc: dict | None = None,
        vuln_doc: dict | None = None,
        vuln_exit: int = 0,
        vuln_stderr: str = "",
        rule_doc: dict | None = None,
        rule_exit: int = 0,
        on_scan: object = None,
    ) -> None:
        self.db_updated_at = db_updated_at
        self.db_version = db_version
        self.check_bundle_digest = check_bundle_digest
        self.inventory_doc = inventory_doc
        self.sbom_cdx_doc = sbom_cdx_doc
        self.sbom_spdx_doc = sbom_spdx_doc
        self.vuln_doc = vuln_doc
        self.vuln_exit = vuln_exit
        self.vuln_stderr = vuln_stderr
        self.rule_doc = rule_doc
        self.rule_exit = rule_exit
        self.on_scan = on_scan
        self.calls: list[list[str]] = []

    def __call__(
        self, argv: list[str], root: Path | str
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        sub = argv[1] if len(argv) > 1 else ""
        if sub == "version":
            payload: dict = {"Version": trivy.TRIVY_VERSION}
            if self.db_version is not None and self.db_updated_at is not None:
                payload["VulnerabilityDB"] = {
                    "Version": self.db_version,
                    "UpdatedAt": self.db_updated_at,
                    "NextUpdate": "2026-11-17T01:11:02Z",
                    "DownloadedAt": self.db_updated_at,
                }
            if self.check_bundle_digest is not None:
                payload["CheckBundle"] = {
                    "Digest": self.check_bundle_digest,
                    "DownloadedAt": "2026-11-16T03:00:00Z",
                }
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

        out_path = Path(argv[argv.index("--output") + 1])
        if sub == "convert":
            fmt = argv[argv.index("--format") + 1]
            doc = self.sbom_cdx_doc if fmt == "cyclonedx" else self.sbom_spdx_doc
            if doc is not None:
                out_path.write_text(json.dumps(doc), encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "", "")

        if sub == "sbom":
            if self.vuln_doc is not None:
                out_path.write_text(json.dumps(self.vuln_doc), encoding="utf-8")
            return subprocess.CompletedProcess(
                argv, self.vuln_exit, "", self.vuln_stderr
            )

        if sub in {"fs", "image"}:
            scanners_val = argv[argv.index("--scanners") + 1]
            if callable(self.on_scan):
                self.on_scan(argv, root)
            if scanners_val == "":
                if self.inventory_doc is not None:
                    out_path.write_text(
                        json.dumps(self.inventory_doc), encoding="utf-8"
                    )
                return subprocess.CompletedProcess(argv, 0, "", "")
            if scanners_val == "vuln":
                if self.vuln_doc is not None:
                    out_path.write_text(json.dumps(self.vuln_doc), encoding="utf-8")
                return subprocess.CompletedProcess(
                    argv, self.vuln_exit, "", self.vuln_stderr
                )
            if self.rule_doc is not None:
                out_path.write_text(json.dumps(self.rule_doc), encoding="utf-8")
            return subprocess.CompletedProcess(argv, self.rule_exit, "", "")

        return subprocess.CompletedProcess(argv, 1, "", "unexpected subcommand")


def _sample_inventory_doc(*, complete_attrs: bool = True) -> dict:
    pkg: dict = {
        "ID": "lodash@4.17.15",
        "Name": "lodash",
        "Version": "4.17.15" if complete_attrs else "",
        "Relationship": "indirect",
        "AnalyzedBy": "npm",
    }
    if complete_attrs:
        pkg["Identifier"] = {
            "PURL": "pkg:npm/lodash@4.17.15",
            "UID": "bfc9b2ac8ba364d6",
        }
    return {
        "SchemaVersion": 2,
        "Trivy": {"Version": trivy.TRIVY_VERSION},
        "ArtifactType": "filesystem",
        "Results": [
            {
                "Target": "package-lock.json",
                "Class": "lang-pkgs",
                "Type": "npm" if complete_attrs else None,
                "Packages": [pkg],
            }
        ],
    }


def _sample_cdx_doc(*, include_lodash: bool = True) -> dict:
    components = (
        [
            {
                "type": "library",
                "name": "lodash",
                "version": "4.17.15",
                "purl": "pkg:npm/lodash@4.17.15",
            }
        ]
        if include_lodash
        else []
    )
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.7",
        "components": components,
    }


def _sample_spdx_doc(*, include_lodash: bool = True) -> dict:
    packages = (
        [
            {
                "name": "lodash",
                "versionInfo": "4.17.15",
                "externalRefs": [
                    {
                        "referenceType": "purl",
                        "referenceLocator": "pkg:npm/lodash@4.17.15",
                    }
                ],
            }
        ]
        if include_lodash
        else []
    )
    return {"spdxVersion": "SPDX-2.3", "packages": packages}


def _sample_vuln_doc(artifact_type: str = "cyclonedx", *vuln_ids: str) -> dict:
    ids = vuln_ids or ("CVE-2021-23337",)
    return {
        "SchemaVersion": 2,
        "Trivy": {"Version": trivy.TRIVY_VERSION},
        "ArtifactType": artifact_type,
        "Results": [
            {
                "Target": "package-lock.json",
                "Vulnerabilities": [
                    {
                        "VulnerabilityID": vid,
                        "Severity": "HIGH",
                        "PkgName": "lodash",
                    }
                    for vid in ids
                ],
            }
        ],
    }


# ---------------------------------------------------------------------------
# Deterministic contract tests (run on every OS without requiring real Trivy)
# ---------------------------------------------------------------------------


def test_trivy_check_contract_registration_and_projection(tmp_path):
    definition = check_contract.definition_for("trivy")
    assert definition is not None
    assert definition.check_id == "eci/security/trivy-scan"
    assert definition.check_id in check_contract.PROCESS_CHECK_IDS
    resolved = check_contract.resolve_definitions(["trivy"])
    assert resolved["conflicts"] == []
    assert len(resolved["definitions"]) == 1
    assert resolved["definitions"][0]["check_id"] == "eci/security/trivy-scan"

    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text("{}", encoding="utf-8")
    runner = _FakeTrivyRunner(
        inventory_doc=_sample_inventory_doc(),
        sbom_cdx_doc=_sample_cdx_doc(),
        vuln_doc=_sample_vuln_doc("cyclonedx", "CVE-2021-23337"),
    )
    bound = trivy.bind_scan_target(root, tool_asset=asset, runner=runner)
    inv = trivy.observe_inventory(bound, runner=runner)
    sbom = trivy.convert_sbom(inv, sbom_format="cyclonedx", runner=runner)
    ev = trivy.evaluate_vulnerabilities(bound, sbom=sbom, runner=runner)

    src = check_contract.source_ref("worktree", declared_target_tree="a" * 40)

    # 1. Findings with authentic exit 0 -> advisory (preserves exit 0 without
    # fabricating a native failure exit; does NOT satisfy default PASS gate).
    native_adv = trivy.to_native_check_result(
        ev, source=src, result_instance="trivy-sbom-advisory"
    )
    validated_adv = check_contract.validate_result(native_adv)
    assert validated_adv["check"]["check_id"] == "eci/security/trivy-scan"
    assert validated_adv["tool"]["access_id"] == "trivy/sbom"
    assert validated_adv["status"] == "advisory"
    assert validated_adv["native_exit_code"] == 0
    assert "CVE-2021-23337" not in json.dumps(validated_adv)
    sat_adv = check_contract.evaluate_check_satisfaction(definition, [validated_adv])
    assert sat_adv["status"] == "unsatisfied"

    # 2. Findings with configured blocking --exit-code 1 -> failed.
    runner_fail = _FakeTrivyRunner(
        vuln_doc=_sample_vuln_doc("cyclonedx", "CVE-2021-23337"),
        vuln_exit=1,
    )
    ev_fail = trivy.evaluate_vulnerabilities(
        bound, sbom=sbom, exit_code=1, runner=runner_fail
    )
    validated_fail = check_contract.validate_result(
        trivy.to_native_check_result(
            ev_fail, source=src, result_instance="trivy-sbom-fail"
        )
    )
    assert validated_fail["status"] == "failed"
    assert validated_fail["native_exit_code"] == 1
    assert (
        check_contract.evaluate_check_satisfaction(definition, [validated_fail])[
            "status"
        ]
        == "unsatisfied"
    )

    # 3. Clean native rule scan with exit 0 -> passed and satisfies registered Check.
    runner_clean = _FakeTrivyRunner(
        rule_doc={
            "SchemaVersion": 2,
            "Trivy": {"Version": trivy.TRIVY_VERSION},
            "ArtifactType": "filesystem",
            "Results": [],
        },
        rule_exit=0,
    )
    clean_res = trivy.scan_native_rules(
        bound, scanners=("secret",), runner=runner_clean
    )
    validated_pass = check_contract.validate_result(
        trivy.to_native_check_result(
            clean_res, source=src, result_instance="trivy-scan-pass"
        )
    )
    assert validated_pass["tool"]["access_id"] == "trivy/scan"
    assert validated_pass["status"] == "passed"
    assert validated_pass["native_exit_code"] == 0
    sat_pass = check_contract.evaluate_check_satisfaction(definition, [validated_pass])
    assert sat_pass["status"] == "satisfied"


def test_trivy_rejects_target_outside_root_symlink_license_and_floating_image(tmp_path):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "target"
    root.mkdir()
    with pytest.raises(trivy.TrivyError) as e_out:
        trivy.bind_scan_target(
            root, target="../outside", scanners=("secret",), tool_asset=asset
        )
    assert e_out.value.code == "trivy_target_outside_root"

    for bad_scanner in (("unknown",), ("license",)):
        with pytest.raises(trivy.TrivyError) as e_sc:
            trivy.bind_scan_target(
                root, target=".", scanners=bad_scanner, tool_asset=asset
            )
        assert e_sc.value.code == "trivy_scanners_invalid"

    # OCI image target must carry immutable @sha256:<64hex> digest.
    with pytest.raises(trivy.TrivyError) as e_img:
        trivy.bind_scan_target(
            target="ubuntu:latest", target_kind="image", tool_asset=asset
        )
    assert e_img.value.code == "trivy_image_digest_required"

    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    try:
        (root / "link").symlink_to(outside)
    except OSError:
        pass
    else:
        with pytest.raises(trivy.TrivyError) as e_sym:
            trivy.bind_scan_target(
                root, target=".", scanners=("secret",), tool_asset=asset
            )
        assert e_sym.value.code == "trivy_target_symlink"


def test_trivy_sanitizes_vulns_secrets_and_splits_misconfig_statuses():
    with pytest.raises(trivy.TrivyError) as e_bad:
        trivy._sanitize({})
    assert e_bad.value.code == "trivy_report_invalid"

    findings, _ = trivy._sanitize(
        {
            "SchemaVersion": 2,
            "Trivy": {"Version": trivy.TRIVY_VERSION},
            "ArtifactType": "filesystem",
            "Results": [
                {
                    "Target": "a.txt",
                    "Vulnerabilities": [
                        {
                            "VulnerabilityID": "CVE-2026-12345",
                            "Severity": "HIGH",
                            "PkgName": "openssl",
                        }
                    ],
                }
            ],
        }
    )
    assert findings[0]["kind"] == "vulnerability"
    assert "vulnerability_id" not in findings[0]
    assert findings[0]["vulnerability_sha256"].startswith("sha256:")
    assert "CVE-2026-12345" not in json.dumps(findings)

    m_findings, m_summary = trivy._sanitize(
        {
            "SchemaVersion": 2,
            "Trivy": {"Version": trivy.TRIVY_VERSION},
            "ArtifactType": "filesystem",
            "Results": [
                {
                    "Target": "Dockerfile",
                    "Misconfigurations": [
                        {"ID": "DS001", "Status": "FAIL", "Severity": "HIGH"},
                        {"ID": "DS002", "Status": "PASS", "Severity": "LOW"},
                        {"ID": "DS003", "Status": "EXCEPTION", "Severity": "MEDIUM"},
                    ],
                }
            ],
        }
    )
    assert m_summary == {"fail": 1, "pass": 1, "exception": 1}
    assert len(m_findings) == 1
    assert m_findings[0]["rule_sha256"] == (
        "sha256:" + hashlib.sha256(b"DS001").hexdigest()
    )


def test_trivy_rejects_wrong_binary_before_execution_and_respects_empty_env(tmp_path):
    with pytest.raises(trivy.TrivyError) as e_env:
        trivy.find_binary({})
    assert e_env.value.code == "trivy_binary_missing"

    fake_bin, asset = _make_fake_trivy_asset(tmp_path)
    fake_bin.write_bytes(b"tampered-binary")
    root = tmp_path / "proj"
    root.mkdir()
    runner = _FakeTrivyRunner()
    with pytest.raises(trivy.TrivyError) as e_hash:
        trivy.bind_scan_target(root, tool_asset=asset, runner=runner)
    assert e_hash.value.code == "trivy_asset_mismatch"
    assert runner.calls == []


def test_trivy_inventory_convert_sbom_and_db_change_reevaluation_without_rescan(
    tmp_path,
):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text("{}", encoding="utf-8")

    runner = _FakeTrivyRunner(
        db_updated_at="2026-11-16T01:11:02Z",
        inventory_doc=_sample_inventory_doc(complete_attrs=True),
        sbom_cdx_doc=_sample_cdx_doc(include_lodash=True),
        sbom_spdx_doc=_sample_spdx_doc(include_lodash=True),
        vuln_doc=_sample_vuln_doc("cyclonedx", "CVE-2021-23337"),
    )
    bound = trivy.bind_scan_target(
        root,
        tool_asset=asset,
        db_mode="offline_pinned",
        runner=runner,
        environ={"TRIVY_SKIP_FILES": "**"},
    )
    assert "TRIVY_SKIP_FILES" in bound.ignored_env_keys
    assert "TRIVY_SKIP_FILES" not in bound.child_env
    assert bound.db.authority == "observed_local_db"
    assert bound.evaluation_cache_key is not None

    # 1. Extract inventory ONCE (zero vulnerability DB required).
    inv = trivy.observe_inventory(bound, runner=runner)
    assert inv.status == "observed"
    assert inv.adequate_for_sbom_vuln_eval is True
    assert len(inv.packages) == 1
    assert inv.packages[0].purl == "pkg:npm/lodash@4.17.15"

    # 2. Convert same inventory bytes to CycloneDX and SPDX-JSON without rescanning target.
    cdx = trivy.convert_sbom(inv, sbom_format="cyclonedx", runner=runner)
    spdx = trivy.convert_sbom(inv, sbom_format="spdx-json", runner=runner)
    assert (
        cdx.coverage_verified is True
        and cdx.source_inventory_sha256 == inv.raw_report_sha256
    )
    assert (
        spdx.coverage_verified is True
        and spdx.source_inventory_sha256 == inv.raw_report_sha256
    )
    assert sum(1 for c in runner.calls if len(c) > 1 and c[1] == "fs") == 1

    # 3. Evaluate vulnerabilities at DB T1, then advance DB to T2 -> new eval key & findings without rescan!
    ev1 = trivy.evaluate_vulnerabilities(bound, sbom=cdx, runner=runner)
    assert ev1.status == "findings" and len(ev1.findings) == 1
    assert ev1.evaluation_source == "sbom"

    runner.db_updated_at = "2026-11-17T01:11:02Z"
    runner.vuln_doc = _sample_vuln_doc("cyclonedx", "CVE-2021-23337", "CVE-2026-99999")
    ev2 = trivy.evaluate_vulnerabilities(bound, sbom=cdx, runner=runner)
    assert ev2.status == "findings" and len(ev2.findings) == 2
    assert ev2.db.updated_at == "2026-11-17T01:11:02Z"
    assert ev2.evaluation_cache_key != ev1.evaluation_cache_key
    assert sum(1 for c in runner.calls if len(c) > 1 and c[1] == "fs") == 1

    # 4. Online DB mode never fabricates a pinned evaluation_cache_key.
    bound_online = trivy.bind_scan_target(
        root, tool_asset=asset, db_mode="online", runner=runner
    )
    assert bound_online.evaluation_cache_key is None


def test_trivy_rejects_dropped_sbom_packages_inadequate_inventory_and_image_rule_scan(
    tmp_path,
):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text("{}", encoding="utf-8")

    # Dropped package during convert fails closed.
    runner_drop = _FakeTrivyRunner(
        inventory_doc=_sample_inventory_doc(complete_attrs=True),
        sbom_cdx_doc=_sample_cdx_doc(include_lodash=False),
    )
    bound = trivy.bind_scan_target(root, tool_asset=asset, runner=runner_drop)
    inv = trivy.observe_inventory(bound, runner=runner_drop)
    with pytest.raises(trivy.TrivyError) as e_cov:
        trivy.convert_sbom(inv, sbom_format="cyclonedx", runner=runner_drop)
    assert e_cov.value.code == "trivy_sbom_coverage_mismatch"

    # Incomplete inventory attributes mark SBOM inadequate for vulnerability evaluation.
    runner_inc = _FakeTrivyRunner(
        inventory_doc=_sample_inventory_doc(complete_attrs=False),
        sbom_cdx_doc={
            "bomFormat": "CycloneDX",
            "specVersion": "1.7",
            "components": [{"name": "lodash", "version": ""}],
        },
    )
    bound_inc = trivy.bind_scan_target(root, tool_asset=asset, runner=runner_inc)
    inv_inc = trivy.observe_inventory(bound_inc, runner=runner_inc)
    assert inv_inc.adequate_for_sbom_vuln_eval is False
    sbom_inc = trivy.convert_sbom(inv_inc, sbom_format="cyclonedx", runner=runner_inc)
    assert sbom_inc.adequate_for_vuln_eval is False
    with pytest.raises(trivy.TrivyError) as e_inad:
        trivy.evaluate_vulnerabilities(bound_inc, sbom=sbom_inc, runner=runner_inc)
    assert e_inad.value.code == "trivy_sbom_inadequate_for_vuln_eval"

    # Native secret/misconfig rule scan refuses non-filesystem image target and vuln scanner.
    img_bound = trivy.bind_scan_target(
        root,
        target=f"ghcr.io/example/app@sha256:{'b' * 64}",
        target_kind="image",
        tool_asset=asset,
        runner=runner_drop,
    )
    with pytest.raises(trivy.TrivyError) as e_img_rule:
        trivy.scan_native_rules(img_bound, runner=runner_drop)
    assert e_img_rule.value.code == "trivy_native_rules_require_source"

    with pytest.raises(trivy.TrivyError) as e_vuln_rule:
        trivy.scan_native_rules(bound, scanners=("vuln",), runner=runner_drop)
    assert e_vuln_rule.value.code == "trivy_scanners_invalid"


def test_trivy_toctou_target_and_config_changes_and_s1_admission_block(tmp_path):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    target_file = root / "a.txt"
    target_file.write_text("clean\n", encoding="utf-8")
    cfg = tmp_path / "trivy.yaml"
    cfg.write_text("quiet: true\n", encoding="utf-8")

    # 1. Protected S1 admission denial blocks BEFORE version probe (0 subprocess calls).
    r_deny = _FakeTrivyRunner()
    with pytest.raises(trivy.TrivyError) as e_adm:
        trivy.bind_scan_target(
            root,
            tool_asset=asset,
            runner=r_deny,
            admission_fn=lambda tool, access, ver, **_kw: {
                "decision": "deny",
                "allowed": False,
                "reason": "matched_deny",
            },
        )
    assert e_adm.value.code == "matched_deny"
    assert r_deny.calls == []

    # 2. Target changed mid-scan returns trivy_target_changed.
    clean_rule_doc = {
        "SchemaVersion": 2,
        "Trivy": {"Version": trivy.TRIVY_VERSION},
        "ArtifactType": "filesystem",
        "Results": [],
    }
    r_target_drift = _FakeTrivyRunner(
        rule_doc=clean_rule_doc,
        on_scan=lambda _argv, _root: target_file.write_text(
            "mutated\n", encoding="utf-8"
        ),
    )
    bound_t = trivy.bind_scan_target(
        root, config_path=cfg, tool_asset=asset, runner=r_target_drift
    )
    res_t = trivy.scan_native_rules(
        bound_t, scanners=("secret",), runner=r_target_drift
    )
    assert res_t.status == "error" and res_t.reason == "trivy_target_changed"

    # 3. Config changed mid-scan returns trivy_config_changed.
    r_cfg_drift = _FakeTrivyRunner(
        rule_doc=clean_rule_doc,
        on_scan=lambda _argv, _root: cfg.write_text("quiet: false\n", encoding="utf-8"),
    )
    bound_c = trivy.bind_scan_target(
        root, config_path=cfg, tool_asset=asset, runner=r_cfg_drift
    )
    res_c = trivy.scan_native_rules(bound_c, scanners=("secret",), runner=r_cfg_drift)
    assert res_c.status == "error" and res_c.reason == "trivy_config_changed"


# ---------------------------------------------------------------------------
# Real native Trivy 0.76.1 end-to-end tests (run when pinned binary is present)
# ---------------------------------------------------------------------------


@requires_trivy
def test_real_trivy_inventory_convert_and_sbom_vulnerability_evaluation(tmp_path):
    assert BINARY is not None
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "fixture",
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "fixture", "version": "1.0.0"},
                    "node_modules/lodash": {"version": "4.17.15"},
                },
            }
        ),
        encoding="utf-8",
    )
    env = {**os.environ, "TRIVY_BIN": BINARY}

    # Inventory works even against an empty cache dir (no DB needed).
    empty_cache = tmp_path / "empty-cache"
    empty_cache.mkdir()
    bound_empty = trivy.bind_scan_target(
        root, cache_dir=empty_cache, db_mode="offline_pinned", environ=env
    )
    assert bound_empty.db.authority == "unknown"
    inv = trivy.observe_inventory(bound_empty)
    assert inv.status == "observed"
    assert inv.adequate_for_sbom_vuln_eval is True
    assert any(p.name == "lodash" and p.version == "4.17.15" for p in inv.packages)

    # Convert the exact same inventory bytes to CycloneDX and SPDX-JSON.
    cdx = trivy.convert_sbom(inv, sbom_format="cyclonedx")
    spdx = trivy.convert_sbom(inv, sbom_format="spdx-json")
    assert cdx.coverage_verified and cdx.spec_version
    assert spdx.coverage_verified and spdx.spec_version.startswith("SPDX-")

    # Offline evaluation against empty DB fails closed with trivy_db_missing.
    ev_missing = trivy.evaluate_vulnerabilities(bound_empty, sbom=cdx)
    assert ev_missing.status == "error"
    assert ev_missing.reason == "trivy_db_missing"

    # Evaluate against the host's local Trivy cache DB (if populated on this machine).
    bound_local = trivy.bind_scan_target(root, db_mode="offline_pinned", environ=env)
    if bound_local.db.authority == "observed_local_db":
        ev_cdx = trivy.evaluate_vulnerabilities(bound_local, sbom=cdx)
        ev_spdx = trivy.evaluate_vulnerabilities(bound_local, sbom=spdx)
        ev_fs = trivy.evaluate_vulnerabilities(bound_local)
        assert ev_cdx.status == "findings" and len(ev_cdx.findings) >= 1
        assert len(ev_cdx.findings) == len(ev_spdx.findings) == len(ev_fs.findings)
        assert ev_cdx.evaluation_cache_key is not None
        assert "CVE-" not in json.dumps([dict(f) for f in ev_cdx.findings])


@requires_trivy
def test_real_trivy_secret_redaction_env_isolation_and_misconfig(tmp_path):
    assert BINARY is not None
    root = tmp_path / "proj"
    root.mkdir()
    secret_val = "glpat-abcdefghijklmnopqrst"
    (root / "a.txt").write_text(f'token = "{secret_val}"\n', encoding="utf-8")
    (root / "Dockerfile").write_text(
        "FROM ubuntu:latest\nUSER root\n", encoding="utf-8"
    )
    env = {**os.environ, "TRIVY_BIN": BINARY, "TRIVY_SKIP_FILES": "**"}

    bound = trivy.bind_scan_target(root, scanners=("secret", "misconfig"), environ=env)
    res = trivy.scan_native_rules(bound, scanners=("secret", "misconfig"))
    assert res.status == "findings"
    assert res.native_exit_code == 0
    assert "TRIVY_SKIP_FILES" in res.policy["ignored_env_keys"]
    assert res.limitations == ("current_files_only_not_git_history",)
    assert any(f["kind"] == "secret" for f in res.findings)
    assert any(f["kind"] == "misconfiguration" for f in res.findings)
    assert res.misconfig_summary["fail"] >= 1
    serialized = json.dumps(res.as_dict())
    assert secret_val not in serialized
    assert "Content" not in serialized

    # Configured --exit-code 1 with findings preserves native_exit_code=1 and status="findings".
    res_exit1 = trivy.scan_filesystem(
        root, target="a.txt", scanners=("secret",), exit_code=1, environ=env
    )
    assert res_exit1["status"] == "findings"
    assert res_exit1["native_exit_code"] == 1
    assert secret_val not in json.dumps(res_exit1)

    # Clean directory returns passed, exit 0, empty findings.
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    (clean_dir / "note.txt").write_text("hello world\n", encoding="utf-8")
    res_clean = trivy.scan_filesystem(
        clean_dir, target=".", scanners=("secret",), environ=env
    )
    assert res_clean["status"] == "passed"
    assert res_clean["native_exit_code"] == 0
    assert res_clean["findings"] == []


def test_trivy_s1_policy_admission_integration_allow_and_midflight_revoke(tmp_path):
    import datetime as dt

    from test_security_policy import (
        PolicyAPI,
        anchor,
        policy_document,
        published_manifest,
    )

    from engineering_ci import security_policy

    now = dt.datetime(2026, 11, 1, 0, 0, tzinfo=dt.UTC)
    fake_bin, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text("{}", encoding="utf-8")

    host_os, host_arch = trivy._canonical_host_platform().split("/", 1)
    host_plat = {"os": host_os, "arch": host_arch}
    state_path = tmp_path / "policy-state.json"
    man_allow = published_manifest()
    raw_allow = security_policy.encode(
        policy_document(
            revision=7,
            rules=[
                {
                    "rule_id": "allow-trivy",
                    "effect": "allow",
                    "reason": "approved trivy",
                    "asset": {
                        "tool_id": "trivy",
                        "access_id": None,
                        "version": trivy.TRIVY_VERSION,
                        "platform": host_plat,
                        "source": None,
                        "digest": asset.executable_sha256,
                    },
                }
            ],
        )
    ).encode("utf-8")
    pub_allow = security_policy.publish(raw_allow, man_allow)
    snap_allow = security_policy.receive(
        raw_allow,
        pub_allow,
        man_allow,
        anchor(),
        state_path,
        now=now,
        bootstrap=True,
        api=PolicyAPI(raw_allow, pub_allow, man_allow),
    )

    def admit_with_s1(tool_name, access_id, version, **kwargs):
        res = security_policy.evaluate_tool_admission(
            snap_allow,
            {
                "tool_id": tool_name,
                "access_id": access_id,
                "version": version,
                "platform": host_plat,
                "digest": asset.executable_sha256,
            },
            state_path=state_path,
            selection_id="trivy-s1-test",
            protected_profile="ci-security",
            now=now,
            observed_executable_path=kwargs.get("launch_executable"),
            observed_platform=host_plat,
            verify_executable=True,
        )
        return res.payload

    runner = _FakeTrivyRunner(
        inventory_doc=_sample_inventory_doc(),
        sbom_cdx_doc=_sample_cdx_doc(),
        vuln_doc=_sample_vuln_doc("cyclonedx", "CVE-2021-23337"),
    )
    bound = trivy.bind_scan_target(
        root, tool_asset=asset, runner=runner, admission_fn=admit_with_s1
    )
    inv = trivy.observe_inventory(bound, runner=runner)
    assert inv.status == "observed"

    # Advance policy state to revision 8 denying trivy/convert -> convert_sbom is blocked!
    man_deny = published_manifest()
    raw_deny = security_policy.encode(
        policy_document(
            revision=8,
            rules=[
                {
                    "rule_id": "deny-trivy-convert",
                    "effect": "deny",
                    "reason": "revoked",
                    "asset": {"tool_id": "trivy"},
                }
            ],
        )
    ).encode("utf-8")
    pub_deny = security_policy.publish(raw_deny, man_deny)
    security_policy.receive(
        raw_deny,
        pub_deny,
        man_deny,
        anchor(),
        state_path,
        now=now,
        api=PolicyAPI(raw_deny, pub_deny, man_deny),
    )
    calls_before = len(runner.calls)
    with pytest.raises(trivy.TrivyError) as revoked_err:
        trivy.convert_sbom(inv, sbom_format="cyclonedx", runner=runner)
    assert revoked_err.value.code == "policy_superseded"
    assert len(runner.calls) == calls_before
    assert fake_bin.is_file()


@pytest.mark.parametrize(
    "bad_decision,expected_code",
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
def test_s1_trivy_admission_requires_exact_allow_and_bool_true(
    tmp_path, bad_decision, expected_code
):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text("{}", encoding="utf-8")
    runner = _FakeTrivyRunner(
        inventory_doc=_sample_inventory_doc(),
        sbom_cdx_doc=_sample_cdx_doc(),
        vuln_doc=_sample_vuln_doc(),
        rule_doc={
            "SchemaVersion": 2,
            "Trivy": {"Version": trivy.TRIVY_VERSION},
            "ArtifactType": "filesystem",
            "Results": [],
        },
    )
    # 1. Blocked before version probe in bind_scan_target.
    with pytest.raises(trivy.TrivyError) as e_bind:
        trivy.bind_scan_target(
            root,
            tool_asset=asset,
            runner=runner,
            admission_fn=lambda tool, access, ver, **_kw: bad_decision,
        )
    assert e_bind.value.code == expected_code
    assert runner.calls == []

    # 2. Valid allow+True binds cleanly, then bad decision blocks inventory, convert, eval & rules with 0 calls.
    bound = trivy.bind_scan_target(
        root,
        tool_asset=asset,
        runner=runner,
        admission_fn=lambda tool, access, ver, **_kw: {
            "decision": "allow",
            "allowed": True,
            "reason": "ok",
        },
    )
    calls_after_bind = len(runner.calls)
    with pytest.raises(trivy.TrivyError) as e_inv:
        trivy.observe_inventory(
            bound,
            runner=runner,
            admission_fn=lambda tool, access, ver, **_kw: bad_decision,
        )
    assert e_inv.value.code == expected_code
    assert len(runner.calls) == calls_after_bind

    inv = trivy.observe_inventory(bound, runner=runner)
    calls_after_inv = len(runner.calls)
    with pytest.raises(trivy.TrivyError) as e_conv:
        trivy.convert_sbom(
            inv,
            sbom_format="cyclonedx",
            runner=runner,
            admission_fn=lambda tool, access, ver, **_kw: bad_decision,
        )
    assert e_conv.value.code == expected_code
    assert len(runner.calls) == calls_after_inv

    sbom = trivy.convert_sbom(inv, sbom_format="cyclonedx", runner=runner)
    calls_after_sbom = len(runner.calls)
    with pytest.raises(trivy.TrivyError) as e_ev:
        trivy.evaluate_vulnerabilities(
            bound,
            sbom=sbom,
            runner=runner,
            admission_fn=lambda tool, access, ver, **_kw: bad_decision,
        )
    assert e_ev.value.code == expected_code
    assert len(runner.calls) == calls_after_sbom

    with pytest.raises(trivy.TrivyError) as e_rule:
        trivy.scan_native_rules(
            bound,
            scanners=("secret",),
            runner=runner,
            admission_fn=lambda tool, access, ver, **_kw: bad_decision,
        )
    assert e_rule.value.code == expected_code
    assert len(runner.calls) == calls_after_sbom


def test_s3_bound_binary_recheck_blocks_swaps_between_bind_inventory_convert_and_eval(
    tmp_path,
):
    fake_bin, asset = _make_fake_trivy_asset(tmp_path)
    orig_bytes = fake_bin.read_bytes()
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text("{}", encoding="utf-8")
    runner = _FakeTrivyRunner(
        inventory_doc=_sample_inventory_doc(),
        sbom_cdx_doc=_sample_cdx_doc(),
        vuln_doc=_sample_vuln_doc(),
        rule_doc={
            "SchemaVersion": 2,
            "Trivy": {"Version": trivy.TRIVY_VERSION},
            "ArtifactType": "filesystem",
            "Results": [],
        },
    )

    bound = trivy.bind_scan_target(root, tool_asset=asset, runner=runner)
    calls_after_bind = len(runner.calls)

    # Swap binary between bind and observe_inventory -> refused with 0 launches.
    fake_bin.write_bytes(b"swapped-before-inventory")
    with pytest.raises(trivy.TrivyError) as e_inv:
        trivy.observe_inventory(bound, runner=runner)
    assert e_inv.value.code == "trivy_asset_mismatch"
    assert len(runner.calls) == calls_after_bind

    # Restore -> observe_inventory succeeds; swap before convert_sbom -> refused with 0 launches.
    fake_bin.write_bytes(orig_bytes)
    inv = trivy.observe_inventory(bound, runner=runner)
    calls_after_inv = len(runner.calls)
    fake_bin.write_bytes(b"swapped-before-convert")
    with pytest.raises(trivy.TrivyError) as e_conv:
        trivy.convert_sbom(inv, sbom_format="cyclonedx", runner=runner)
    assert e_conv.value.code == "trivy_asset_mismatch"
    assert len(runner.calls) == calls_after_inv

    # Restore -> convert succeeds; swap before evaluate_vulnerabilities & scan_native_rules -> refused with 0 launches.
    fake_bin.write_bytes(orig_bytes)
    sbom = trivy.convert_sbom(inv, sbom_format="cyclonedx", runner=runner)
    calls_after_sbom = len(runner.calls)
    fake_bin.write_bytes(b"swapped-before-eval")
    with pytest.raises(trivy.TrivyError) as e_ev:
        trivy.evaluate_vulnerabilities(bound, sbom=sbom, runner=runner)
    assert e_ev.value.code == "trivy_asset_mismatch"
    assert len(runner.calls) == calls_after_sbom

    with pytest.raises(trivy.TrivyError) as e_rule:
        trivy.scan_native_rules(bound, scanners=("secret",), runner=runner)
    assert e_rule.value.code == "trivy_asset_mismatch"
    assert len(runner.calls) == calls_after_sbom

    # Restore; swap inside admission callback right before launch -> refused with 0 launches.
    fake_bin.write_bytes(orig_bytes)

    def swap_during_admit(tool, access, ver, **_kw):
        fake_bin.write_bytes(b"swapped-during-admit")
        return {"decision": "allow", "allowed": True, "reason": "ok"}

    with pytest.raises(trivy.TrivyError) as e_cb:
        trivy.scan_native_rules(
            bound, scanners=("secret",), runner=runner, admission_fn=swap_during_admit
        )
    assert e_cb.value.code == "trivy_asset_mismatch"
    assert len(runner.calls) == calls_after_sbom


def test_s3_sbom_package_identity_rejects_ecosystem_mismatch_and_partial_omission(
    tmp_path,
):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text("{}", encoding="utf-8")
    (root / "requirements.txt").write_text("demo==1.0.0\n", encoding="utf-8")

    multi_eco_inv = {
        "SchemaVersion": 2,
        "Trivy": {"Version": trivy.TRIVY_VERSION},
        "ArtifactType": "filesystem",
        "Results": [
            {
                "Target": "package-lock.json",
                "Class": "lang-pkgs",
                "Type": "npm",
                "Packages": [
                    {
                        "ID": "demo@1.0.0",
                        "Name": "demo",
                        "Version": "1.0.0",
                        "Identifier": {"PURL": "pkg:npm/demo@1.0.0", "UID": "npm-1"},
                    }
                ],
            },
            {
                "Target": "requirements.txt",
                "Class": "lang-pkgs",
                "Type": "pip",
                "Packages": [
                    {
                        "ID": "demo@1.0.0",
                        "Name": "demo",
                        "Version": "1.0.0",
                        "Identifier": {"PURL": "pkg:pypi/demo@1.0.0", "UID": "pypi-1"},
                    }
                ],
            },
        ],
    }

    cdx_both = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "components": [
            {"name": "demo", "version": "1.0.0", "purl": "pkg:npm/demo@1.0.0"},
            {"name": "demo", "version": "1.0.0", "purl": "pkg:pypi/demo@1.0.0"},
        ],
    }
    spdx_both = {
        "spdxVersion": "SPDX-2.3",
        "packages": [
            {
                "name": "demo",
                "versionInfo": "1.0.0",
                "externalRefs": [
                    {"referenceType": "purl", "referenceLocator": "pkg:npm/demo@1.0.0"}
                ],
            },
            {
                "name": "demo",
                "versionInfo": "1.0.0",
                "externalRefs": [
                    {"referenceType": "purl", "referenceLocator": "pkg:pypi/demo@1.0.0"}
                ],
            },
        ],
    }
    # 1. Correct complete coverage passes for both formats.
    r_ok = _FakeTrivyRunner(
        inventory_doc=multi_eco_inv, sbom_cdx_doc=cdx_both, sbom_spdx_doc=spdx_both
    )
    bound = trivy.bind_scan_target(root, tool_asset=asset, runner=r_ok)
    inv = trivy.observe_inventory(bound, runner=r_ok)
    assert trivy.convert_sbom(
        inv, sbom_format="cyclonedx", runner=r_ok
    ).coverage_verified
    assert trivy.convert_sbom(
        inv, sbom_format="spdx-json", runner=r_ok
    ).coverage_verified

    # 2. Ecosystem mismatch (only npm present; pypi missing despite identical name@version).
    for label, cdx_bad, spdx_bad in (
        (
            "single-npm-only",
            {
                "bomFormat": "CycloneDX",
                "specVersion": "1.6",
                "components": [
                    {"name": "demo", "version": "1.0.0", "purl": "pkg:npm/demo@1.0.0"}
                ],
            },
            {
                "spdxVersion": "SPDX-2.3",
                "packages": [
                    {
                        "name": "demo",
                        "versionInfo": "1.0.0",
                        "externalRefs": [
                            {
                                "referenceType": "purl",
                                "referenceLocator": "pkg:npm/demo@1.0.0",
                            }
                        ],
                    }
                ],
            },
        ),
        (
            "two-npm-no-pypi",
            {
                "bomFormat": "CycloneDX",
                "specVersion": "1.6",
                "components": [
                    {"name": "demo", "version": "1.0.0", "purl": "pkg:npm/demo@1.0.0"},
                    {"name": "demo", "version": "1.0.0", "purl": "pkg:npm/demo@1.0.0"},
                ],
            },
            {
                "spdxVersion": "SPDX-2.3",
                "packages": [
                    {
                        "name": "demo",
                        "versionInfo": "1.0.0",
                        "externalRefs": [
                            {
                                "referenceType": "purl",
                                "referenceLocator": "pkg:npm/demo@1.0.0",
                            }
                        ],
                    },
                    {
                        "name": "demo",
                        "versionInfo": "1.0.0",
                        "externalRefs": [
                            {
                                "referenceType": "purl",
                                "referenceLocator": "pkg:npm/demo@1.0.0",
                            }
                        ],
                    },
                ],
            },
        ),
        (
            "all-missing",
            {"bomFormat": "CycloneDX", "specVersion": "1.6", "components": []},
            {"spdxVersion": "SPDX-2.3", "packages": []},
        ),
    ):
        r_bad = _FakeTrivyRunner(
            inventory_doc=multi_eco_inv, sbom_cdx_doc=cdx_bad, sbom_spdx_doc=spdx_bad
        )
        for fmt in ("cyclonedx", "spdx-json"):
            with pytest.raises(trivy.TrivyError) as err:
                trivy.convert_sbom(inv, sbom_format=fmt, runner=r_bad)
            assert err.value.code == "trivy_sbom_coverage_mismatch", f"{label}/{fmt}"

    # 3. Partial omission: two distinct npm lockfile entries cannot both be satisfied by 1 SBOM component.
    dup_npm_inv = {
        "SchemaVersion": 2,
        "Trivy": {"Version": trivy.TRIVY_VERSION},
        "ArtifactType": "filesystem",
        "Results": [
            {
                "Target": "a/package-lock.json",
                "Class": "lang-pkgs",
                "Type": "npm",
                "Packages": [
                    {
                        "ID": "demo@1.0.0",
                        "Name": "demo",
                        "Version": "1.0.0",
                        "Identifier": {"PURL": "pkg:npm/demo@1.0.0", "UID": "u1"},
                    }
                ],
            },
            {
                "Target": "b/package-lock.json",
                "Class": "lang-pkgs",
                "Type": "npm",
                "Packages": [
                    {
                        "ID": "demo@1.0.0",
                        "Name": "demo",
                        "Version": "1.0.0",
                        "Identifier": {"PURL": "pkg:npm/demo@1.0.0", "UID": "u2"},
                    }
                ],
            },
        ],
    }
    r_partial = _FakeTrivyRunner(
        inventory_doc=dup_npm_inv,
        sbom_cdx_doc={
            "bomFormat": "CycloneDX",
            "specVersion": "1.6",
            "components": [
                {"name": "demo", "version": "1.0.0", "purl": "pkg:npm/demo@1.0.0"}
            ],
        },
        sbom_spdx_doc={
            "spdxVersion": "SPDX-2.3",
            "packages": [
                {
                    "name": "demo",
                    "versionInfo": "1.0.0",
                    "externalRefs": [
                        {
                            "referenceType": "purl",
                            "referenceLocator": "pkg:npm/demo@1.0.0",
                        }
                    ],
                }
            ],
        },
    )
    inv_dup = trivy.observe_inventory(bound, runner=r_partial)
    for fmt in ("cyclonedx", "spdx-json"):
        with pytest.raises(trivy.TrivyError) as err_dup:
            trivy.convert_sbom(inv_dup, sbom_format=fmt, runner=r_partial)
        assert err_dup.value.code == "trivy_sbom_coverage_mismatch"


def test_s3_sbom_config_drift_before_and_during_eval_and_explicit_rebind(tmp_path):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text("{}", encoding="utf-8")
    cfg = tmp_path / "trivy.yaml"
    cfg.write_text("quiet: true\n", encoding="utf-8")

    runner = _FakeTrivyRunner(
        inventory_doc=_sample_inventory_doc(),
        sbom_cdx_doc=_sample_cdx_doc(),
        vuln_doc=_sample_vuln_doc("cyclonedx", "CVE-2021-23337"),
    )
    bound = trivy.bind_scan_target(
        root, config_path=cfg, tool_asset=asset, runner=runner
    )
    inv = trivy.observe_inventory(bound, runner=runner)
    sbom = trivy.convert_sbom(inv, sbom_format="cyclonedx", runner=runner)

    # 1. Same config -> succeeds and records matching pre/post config digests.
    ev_ok = trivy.evaluate_vulnerabilities(bound, sbom=sbom, runner=runner)
    assert ev_ok.status == "findings"
    assert ev_ok.policy["config_sha256"] == bound.config_sha256
    assert ev_ok.policy["config_after_sha256"] == bound.config_sha256

    # 2. Config changed BEFORE SBOM re-evaluation or rule scan -> fails closed with 0 launches.
    cfg.write_text("quiet: false\n", encoding="utf-8")
    calls_before = len(runner.calls)
    ev_pre = trivy.evaluate_vulnerabilities(bound, sbom=sbom, runner=runner)
    assert ev_pre.status == "error"
    assert ev_pre.reason == "trivy_config_changed"
    assert ev_pre.evaluation_cache_key is None
    assert len(runner.calls) == calls_before
    rule_pre = trivy.scan_native_rules(bound, scanners=("secret",), runner=runner)
    assert rule_pre.status == "error"
    assert rule_pre.reason == "trivy_config_changed"
    assert rule_pre.launch_outcome.launch_status == "preparation_refused"
    assert len(runner.calls) == calls_before

    # 3. Explicit config rebind uses the new config digest without rescanning target.
    ev_rebound = trivy.evaluate_vulnerabilities(
        bound, sbom=sbom, config_path=cfg, runner=runner
    )
    assert ev_rebound.status == "findings"
    assert ev_rebound.policy["config_sha256"] != bound.config_sha256
    assert (
        ev_rebound.policy["config_after_sha256"] == ev_rebound.policy["config_sha256"]
    )
    assert ev_rebound.evaluation_cache_key != ev_ok.evaluation_cache_key

    # 4. Config changed DURING SBOM evaluation -> fails closed with trivy_config_changed.
    cfg.write_text("quiet: true\n", encoding="utf-8")

    class MidSbomConfigMutator(_FakeTrivyRunner):
        def __call__(self, argv, cwd):
            res = super().__call__(argv, cwd)
            if len(argv) > 1 and argv[1] == "sbom":
                cfg.write_text("quiet: false\n", encoding="utf-8")
            return res

    r_mid = MidSbomConfigMutator(
        vuln_doc=_sample_vuln_doc("cyclonedx", "CVE-2021-23337")
    )
    ev_mid = trivy.evaluate_vulnerabilities(bound, sbom=sbom, runner=r_mid)
    assert ev_mid.status == "error"
    assert ev_mid.reason == "trivy_config_changed"
    assert ev_mid.evaluation_cache_key is None
    assert ev_mid.policy["config_after_sha256"] != ev_mid.policy["config_sha256"]


def test_s3_evaluation_cache_key_distinguishes_source_digest_exit_db_and_binding_preview(
    tmp_path,
):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text("{}", encoding="utf-8")

    runner = _FakeTrivyRunner(
        db_updated_at="2026-11-16T01:11:02Z",
        inventory_doc=_sample_inventory_doc(),
        sbom_cdx_doc=_sample_cdx_doc(),
        sbom_spdx_doc=_sample_spdx_doc(),
        vuln_doc=_sample_vuln_doc("cyclonedx", "CVE-2021-23337"),
    )
    bound = trivy.bind_scan_target(root, tool_asset=asset, runner=runner)
    inv = trivy.observe_inventory(bound, runner=runner)
    cdx = trivy.convert_sbom(inv, sbom_format="cyclonedx", runner=runner)
    spdx = trivy.convert_sbom(inv, sbom_format="spdx-json", runner=runner)

    r_fs = _FakeTrivyRunner(
        db_updated_at="2026-11-16T01:11:02Z",
        vuln_doc=_sample_vuln_doc("filesystem", "CVE-2021-23337"),
    )
    r_cdx_0 = _FakeTrivyRunner(
        db_updated_at="2026-11-16T01:11:02Z",
        vuln_doc=_sample_vuln_doc("cyclonedx", "CVE-2021-23337"),
        vuln_exit=0,
    )
    r_cdx_1 = _FakeTrivyRunner(
        db_updated_at="2026-11-16T01:11:02Z",
        vuln_doc=_sample_vuln_doc("cyclonedx", "CVE-2021-23337"),
        vuln_exit=1,
    )
    r_spdx = _FakeTrivyRunner(
        db_updated_at="2026-11-16T01:11:02Z",
        vuln_doc=_sample_vuln_doc("spdx", "CVE-2021-23337"),
    )

    ev_target = trivy.evaluate_vulnerabilities(bound, runner=r_fs)
    ev_cdx_a = trivy.evaluate_vulnerabilities(bound, sbom=cdx, runner=r_cdx_0)
    ev_cdx_b = trivy.evaluate_vulnerabilities(bound, sbom=cdx, runner=r_cdx_0)
    ev_cdx_exit1 = trivy.evaluate_vulnerabilities(
        bound, sbom=cdx, exit_code=1, runner=r_cdx_1
    )
    ev_spdx = trivy.evaluate_vulnerabilities(bound, sbom=spdx, runner=r_spdx)

    # Identical inputs -> stable key; distinct preview vs target vs cdx vs spdx vs exit_code.
    assert ev_cdx_a.evaluation_cache_key == ev_cdx_b.evaluation_cache_key
    distinct_keys = {
        bound.binding_evaluation_cache_key,
        ev_target.evaluation_cache_key,
        ev_cdx_a.evaluation_cache_key,
        ev_cdx_exit1.evaluation_cache_key,
        ev_spdx.evaluation_cache_key,
    }
    assert None not in distinct_keys
    assert len(distinct_keys) == 5

    # Online mode keeps evaluation_cache_key disabled.
    ev_online = trivy.evaluate_vulnerabilities(
        bound, sbom=cdx, db_mode="online", runner=r_cdx_0
    )
    assert ev_online.evaluation_cache_key is None


def test_s3_rule_scan_passes_severity_and_records_effective_scope(tmp_path):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "Dockerfile").write_text(
        "FROM ubuntu:latest\nUSER root\n", encoding="utf-8"
    )
    runner = _FakeTrivyRunner(
        rule_doc={
            "SchemaVersion": 2,
            "Trivy": {"Version": trivy.TRIVY_VERSION},
            "ArtifactType": "filesystem",
            "Results": [],
        }
    )
    bound = trivy.bind_scan_target(
        root,
        scanners=("misconfig",),
        severities=("HIGH",),
        tool_asset=asset,
        runner=runner,
    )
    res_high = trivy.scan_native_rules(bound, scanners=("misconfig",), runner=runner)
    fs_call = next(c for c in runner.calls if len(c) > 1 and c[1] == "fs")
    assert fs_call[fs_call.index("--severity") + 1] == "HIGH"
    assert res_high.policy["severities"] == ["HIGH"]

    res_low = trivy.scan_native_rules(
        bound, scanners=("misconfig",), severities=("LOW",), runner=runner
    )
    fs_call_low = [c for c in runner.calls if len(c) > 1 and c[1] == "fs"][-1]
    assert fs_call_low[fs_call_low.index("--severity") + 1] == "LOW"
    assert res_low.policy["severities"] == ["LOW"]


def test_s3_controlled_raw_artifact_delivery_and_failure_isolation(tmp_path):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text("{}", encoding="utf-8")
    secret_val = "glpat-abcdefghijklmnopqrst"
    rule_doc = {
        "SchemaVersion": 2,
        "Trivy": {"Version": trivy.TRIVY_VERSION},
        "ArtifactType": "filesystem",
        "Results": [
            {
                "Target": "a.txt",
                "Secrets": [
                    {
                        "RuleID": "gitlab-pat",
                        "Severity": "CRITICAL",
                        "StartLine": 1,
                        "EndLine": 1,
                        "Match": secret_val,
                    }
                ],
            }
        ],
    }
    runner = _FakeTrivyRunner(
        inventory_doc=_sample_inventory_doc(),
        sbom_cdx_doc=_sample_cdx_doc(),
        vuln_doc=_sample_vuln_doc("cyclonedx", "CVE-2021-23337"),
        vuln_exit=1,
        rule_doc=rule_doc,
        rule_exit=1,
    )
    bound = trivy.bind_scan_target(root, tool_asset=asset, runner=runner)
    inv = trivy.observe_inventory(bound, runner=runner)
    sbom = trivy.convert_sbom(inv, sbom_format="cyclonedx", runner=runner)
    raw_store = tmp_path / "controlled-raw"

    # 1. Rule scan delivers raw original before temp dir cleanup while keeping reports sanitized.
    rule_res = trivy.scan_native_rules(
        bound,
        scanners=("secret",),
        exit_code=1,
        raw_artifact_dir=raw_store,
        invocation_id="rule-inv-1",
        runner=runner,
    )
    assert rule_res.status == "findings" and rule_res.native_exit_code == 1
    assert rule_res.raw_delivery is not None
    assert rule_res.raw_delivery.status == "delivered"
    assert rule_res.raw_delivery.artifact_path is not None
    assert rule_res.raw_delivery.manifest_path is not None
    raw_bytes, manifest = trivy.read_raw_report_artifact(
        rule_res.raw_delivery.manifest_path,
        expected_sha256=rule_res.report_sha256,
        expected_invocation_id="rule-inv-1",
    )
    assert secret_val.encode("utf-8") in raw_bytes
    assert secret_val not in json.dumps(manifest)
    assert secret_val not in json.dumps(rule_res.as_dict())
    src = check_contract.source_ref("worktree", declared_target_tree="a" * 40)
    native_rule = trivy.to_native_check_result(
        rule_res, source=src, result_instance="trivy-rule-raw-1"
    )
    assert secret_val not in json.dumps(native_rule)
    assert rule_res.raw_delivery.artifact_path in native_rule["artifact_refs"]
    assert rule_res.raw_delivery.manifest_path in native_rule["artifact_refs"]

    # 2. Vulnerability evaluation delivers raw original with matching digest.
    ev_res = trivy.evaluate_vulnerabilities(
        bound,
        sbom=sbom,
        exit_code=1,
        raw_artifact_dir=raw_store,
        invocation_id="vuln-inv-1",
        runner=runner,
    )
    assert ev_res.raw_delivery is not None and ev_res.raw_delivery.status == "delivered"
    assert ev_res.raw_delivery.manifest_path is not None
    ev_raw_bytes, ev_manifest = trivy.read_raw_report_artifact(
        ev_res.raw_delivery.manifest_path,
        expected_sha256=ev_res.report_sha256,
        expected_invocation_id="vuln-inv-1",
    )
    assert b"CVE-2021-23337" in ev_raw_bytes
    assert "CVE-2021-23337" not in json.dumps(ev_manifest)

    # 3. Delivery failure (bad destination file or duplicate invocation_id) is isolated from tool exit!
    blocked_dest = tmp_path / "not-a-dir"
    blocked_dest.write_text("file", encoding="utf-8")
    rule_fail_deliv = trivy.scan_native_rules(
        bound,
        scanners=("secret",),
        exit_code=1,
        raw_artifact_dir=blocked_dest,
        invocation_id="rule-inv-fail",
        runner=runner,
    )
    assert rule_fail_deliv.status == "findings"
    assert rule_fail_deliv.native_exit_code == 1
    assert len(rule_fail_deliv.findings) == 1
    assert rule_fail_deliv.raw_delivery is not None
    assert rule_fail_deliv.raw_delivery.status == "failed"
    assert rule_fail_deliv.raw_delivery.error == "raw_artifact_dir_invalid"

    # Tampering raw artifact on disk fails read_raw_report_artifact closed.
    Path(rule_res.raw_delivery.artifact_path).write_bytes(b'{"tampered":true}')
    with pytest.raises(trivy.TrivyError) as tamper_err:
        trivy.read_raw_report_artifact(rule_res.raw_delivery.manifest_path)
    assert tamper_err.value.code == "trivy_raw_artifact_mismatch"


def test_s3_raw_artifact_inside_target_does_not_trigger_false_target_changed(tmp_path):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text("{}", encoding="utf-8")
    (root / "note.txt").write_text("clean\n", encoding="utf-8")

    clean_rule_doc = {
        "SchemaVersion": 2,
        "Trivy": {"Version": trivy.TRIVY_VERSION},
        "ArtifactType": "filesystem",
        "Results": [],
    }
    clean_vuln_doc = {
        "SchemaVersion": 2,
        "Trivy": {"Version": trivy.TRIVY_VERSION},
        "ArtifactType": "filesystem",
        "Results": [],
    }
    runner = _FakeTrivyRunner(
        inventory_doc=_sample_inventory_doc(),
        sbom_cdx_doc=_sample_cdx_doc(),
        vuln_doc=clean_vuln_doc,
        rule_doc=clean_rule_doc,
    )
    in_target_raw = root / ".artifacts" / "trivy-raw"

    # 1. Rule scan writing raw artifact inside target succeeds without false target drift.
    bound_rule = trivy.bind_scan_target(root, tool_asset=asset, runner=runner)
    r_rule = trivy.scan_native_rules(
        bound_rule,
        scanners=("secret",),
        raw_artifact_dir=in_target_raw,
        invocation_id="in-target-rule-1",
        runner=runner,
    )
    assert r_rule.status == "passed" and r_rule.native_exit_code == 0
    assert r_rule.raw_delivery is not None and r_rule.raw_delivery.status == "delivered"
    assert r_rule.raw_delivery.manifest_path is not None
    trivy.read_raw_report_artifact(
        r_rule.raw_delivery.manifest_path, expected_receipt=r_rule.raw_delivery
    )

    # 2. Direct vulnerability evaluation writing raw artifact inside target succeeds.
    bound_eval = trivy.bind_scan_target(root, tool_asset=asset, runner=runner)
    r_eval = trivy.evaluate_vulnerabilities(
        bound_eval,
        raw_artifact_dir=in_target_raw,
        invocation_id="in-target-eval-1",
        runner=runner,
    )
    assert r_eval.status == "passed" and r_eval.native_exit_code == 0
    assert r_eval.raw_delivery is not None and r_eval.raw_delivery.status == "delivered"
    assert r_eval.raw_delivery.manifest_path is not None
    trivy.read_raw_report_artifact(
        r_eval.raw_delivery.manifest_path, expected_receipt=r_eval.raw_delivery
    )

    # 3. Genuine external target mutation during scan STILL fails with trivy_target_changed.
    r_mut = _FakeTrivyRunner(
        rule_doc=clean_rule_doc,
        on_scan=lambda _argv, _cwd: (root / "note.txt").write_text(
            "externally-mutated\n", encoding="utf-8"
        ),
    )
    bound_mut = trivy.bind_scan_target(root, tool_asset=asset, runner=r_mut)
    res_mut = trivy.scan_native_rules(
        bound_mut,
        scanners=("secret",),
        raw_artifact_dir=in_target_raw,
        invocation_id="in-target-mut-1",
        runner=r_mut,
    )
    assert res_mut.status == "error" and res_mut.reason == "trivy_target_changed"


def test_s3_raw_artifact_reader_strict_metadata_and_verification_reporting(tmp_path):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.txt").write_text("clean\n", encoding="utf-8")
    runner = _FakeTrivyRunner(
        rule_doc={
            "SchemaVersion": 2,
            "Trivy": {"Version": trivy.TRIVY_VERSION},
            "ArtifactType": "filesystem",
            "Results": [],
        }
    )
    bound = trivy.bind_scan_target(root, tool_asset=asset, runner=runner)
    raw_dir = tmp_path / "raw-meta"
    res = trivy.scan_native_rules(
        bound,
        scanners=("secret",),
        raw_artifact_dir=raw_dir,
        invocation_id="meta-rule-1",
        runner=runner,
    )
    assert res.raw_delivery is not None and res.raw_delivery.status == "delivered"
    assert res.raw_delivery.manifest_path is not None
    assert res.raw_delivery.manifest_sha256 is not None
    manifest_file = Path(res.raw_delivery.manifest_path)
    orig_manifest_bytes = manifest_file.read_bytes()

    # 1. Reading with expected_receipt verifies manifest digest and leaves zero unverified fields.
    _, full_man = trivy.read_raw_report_artifact(
        manifest_file, expected_receipt=res.raw_delivery
    )
    assert full_man["verification"]["manifest_digest_verified"] is True
    assert full_man["verification"]["unverified_fields"] == []

    # 2. Reading with only expected_invocation_id + expected_sha256 explicitly marks unverified metadata.
    _, partial_man = trivy.read_raw_report_artifact(
        manifest_file,
        expected_invocation_id="meta-rule-1",
        expected_sha256=res.report_sha256,
    )
    assert partial_man["verification"]["manifest_digest_verified"] is False
    assert "target_sha256" in partial_man["verification"]["unverified_fields"]
    assert "native_exit_code" in partial_man["verification"]["unverified_fields"]

    # 3. Changing artifact_kind to vuln while keeping rule-report.raw.json -> rejected!
    m_kind = json.loads(orig_manifest_bytes.decode("utf-8"))
    m_kind["artifact_kind"] = "trivy_vuln_report_raw"
    manifest_file.write_text(json.dumps(m_kind, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(trivy.TrivyError) as e_kind:
        trivy.read_raw_report_artifact(
            manifest_file,
            expected_invocation_id="meta-rule-1",
            expected_sha256=res.report_sha256,
        )
    assert e_kind.value.code == "trivy_raw_artifact_invalid"

    # 4. Changing schema_version to boolean True -> rejected!
    m_bool = json.loads(orig_manifest_bytes.decode("utf-8"))
    m_bool["schema_version"] = True
    manifest_file.write_text(json.dumps(m_bool, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(trivy.TrivyError) as e_bool:
        trivy.read_raw_report_artifact(
            manifest_file,
            expected_invocation_id="meta-rule-1",
            expected_sha256=res.report_sha256,
        )
    assert e_bool.value.code == "trivy_raw_artifact_invalid"

    # 5. Changing target_sha256 or native_exit_code (0 -> 19) -> rejected by manifest digest AND expected fields!
    for field, tampered_val, kw in (
        (
            "target_sha256",
            "sha256:" + "f" * 64,
            {"expected_target_sha256": bound.target.input_sha256},
        ),
        ("native_exit_code", 19, {"expected_native_exit_code": 0}),
    ):
        m_mod = json.loads(orig_manifest_bytes.decode("utf-8"))
        m_mod[field] = tampered_val
        manifest_file.write_text(json.dumps(m_mod, indent=2) + "\n", encoding="utf-8")
        with pytest.raises(trivy.TrivyError) as e_man:
            trivy.read_raw_report_artifact(
                manifest_file, expected_receipt=res.raw_delivery
            )
        assert e_man.value.code == "trivy_raw_artifact_manifest_mismatch"
        with pytest.raises(trivy.TrivyError) as e_exp:
            trivy.read_raw_report_artifact(
                manifest_file,
                expected_invocation_id="meta-rule-1",
                expected_sha256=res.report_sha256,
                **kw,
            )
        assert e_exp.value.code == "trivy_raw_artifact_mismatch"

    manifest_file.write_bytes(orig_manifest_bytes)

    # 6. Rule manifest claiming non-rule scanner ("vuln") is rejected.
    m_vuln_scan = json.loads(orig_manifest_bytes.decode("utf-8"))
    m_vuln_scan["scanners"] = ["vuln"]
    manifest_file.write_text(json.dumps(m_vuln_scan, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(trivy.TrivyError) as e_rscan:
        trivy.read_raw_report_artifact(
            manifest_file,
            expected_invocation_id="meta-rule-1",
            expected_sha256=res.report_sha256,
        )
    assert e_rscan.value.code == "trivy_raw_artifact_invalid"
    manifest_file.write_bytes(orig_manifest_bytes)


def test_s3_vuln_raw_artifact_strict_source_and_format_validation(tmp_path):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text("{}", encoding="utf-8")

    runner_inv = _FakeTrivyRunner(
        inventory_doc=_sample_inventory_doc(),
        sbom_cdx_doc=_sample_cdx_doc(),
        sbom_spdx_doc=_sample_spdx_doc(),
    )
    bound = trivy.bind_scan_target(root, tool_asset=asset, runner=runner_inv)
    inv = trivy.observe_inventory(bound, runner=runner_inv)
    cdx = trivy.convert_sbom(inv, sbom_format="cyclonedx", runner=runner_inv)
    spdx = trivy.convert_sbom(inv, sbom_format="spdx-json", runner=runner_inv)

    raw_dir = tmp_path / "vuln-raw-meta"
    ev_target = trivy.evaluate_vulnerabilities(
        bound,
        raw_artifact_dir=raw_dir,
        invocation_id="vuln-meta-target",
        runner=_FakeTrivyRunner(
            vuln_doc=_sample_vuln_doc("filesystem", "CVE-2021-23337")
        ),
    )
    ev_cdx = trivy.evaluate_vulnerabilities(
        bound,
        sbom=cdx,
        raw_artifact_dir=raw_dir,
        invocation_id="vuln-meta-cdx",
        runner=_FakeTrivyRunner(
            vuln_doc=_sample_vuln_doc("cyclonedx", "CVE-2021-23337")
        ),
    )
    ev_spdx = trivy.evaluate_vulnerabilities(
        bound,
        sbom=spdx,
        raw_artifact_dir=raw_dir,
        invocation_id="vuln-meta-spdx",
        runner=_FakeTrivyRunner(vuln_doc=_sample_vuln_doc("spdx", "CVE-2021-23337")),
    )

    # 1. Valid direct-target, CycloneDX SBOM, and SPDX-JSON SBOM artifacts pass BOTH
    #    full expected_receipt verification and partial invocation+sha256 verification.
    for ev_res, inv_id in (
        (ev_target, "vuln-meta-target"),
        (ev_cdx, "vuln-meta-cdx"),
        (ev_spdx, "vuln-meta-spdx"),
    ):
        assert ev_res.raw_delivery is not None
        assert ev_res.raw_delivery.status == "delivered"
        assert ev_res.raw_delivery.manifest_path is not None
        _, full_m = trivy.read_raw_report_artifact(
            ev_res.raw_delivery.manifest_path, expected_receipt=ev_res.raw_delivery
        )
        assert full_m["verification"]["manifest_digest_verified"] is True
        assert full_m["verification"]["unverified_fields"] == []

        _, partial_m = trivy.read_raw_report_artifact(
            ev_res.raw_delivery.manifest_path,
            expected_invocation_id=inv_id,
            expected_sha256=ev_res.report_sha256,
        )
        assert partial_m["verification"]["manifest_digest_verified"] is False
        assert "target_sha256" in partial_m["verification"]["unverified_fields"]
        assert "native_exit_code" in partial_m["verification"]["unverified_fields"]

    # 2. Non-string evaluation_source / source_format (list/dict/int/None) raise domain
    #    TrivyError("trivy_raw_artifact_invalid") — NEVER TypeError — on both target & SBOM.
    for ev_res, inv_id in (
        (ev_target, "vuln-meta-target"),
        (ev_cdx, "vuln-meta-cdx"),
    ):
        assert ev_res.raw_delivery is not None
        assert ev_res.raw_delivery.manifest_path is not None
        man_path = Path(ev_res.raw_delivery.manifest_path)
        orig_bytes = man_path.read_bytes()
        for field_name, bad_vals in (
            ("evaluation_source", [["target"], {"kind": "sbom"}, 123, None]),
            ("source_format", [["filesystem"], {"fmt": "cyclonedx"}, 123, None]),
        ):
            for bad_val in bad_vals:
                mod = json.loads(orig_bytes.decode("utf-8"))
                mod[field_name] = bad_val
                man_path.write_text(json.dumps(mod, indent=2) + "\n", encoding="utf-8")
                with pytest.raises(trivy.TrivyError) as e_part:
                    trivy.read_raw_report_artifact(
                        man_path,
                        expected_invocation_id=inv_id,
                        expected_sha256=ev_res.report_sha256,
                    )
                assert e_part.value.code == "trivy_raw_artifact_invalid"
                with pytest.raises(trivy.TrivyError) as e_rec:
                    trivy.read_raw_report_artifact(
                        man_path, expected_receipt=ev_res.raw_delivery
                    )
                assert e_rec.value.code == "trivy_raw_artifact_manifest_mismatch"
        man_path.write_bytes(orig_bytes)

    # 3. Direct target manifest rejects cyclonedx, spdx-json, unknown format, image mismatch,
    #    and mismatched source_digest != target_sha256.
    assert ev_target.raw_delivery is not None
    assert ev_target.raw_delivery.manifest_path is not None
    t_man_path = Path(ev_target.raw_delivery.manifest_path)
    t_orig = t_man_path.read_bytes()
    for bad_fmt, expected_code in (
        ("cyclonedx", "trivy_raw_artifact_invalid"),
        ("spdx-json", "trivy_raw_artifact_invalid"),
        ("unknown_fmt", "trivy_raw_artifact_invalid"),
        ("image", "trivy_raw_artifact_mismatch"),
    ):
        mod = json.loads(t_orig.decode("utf-8"))
        mod["source_format"] = bad_fmt
        t_man_path.write_text(json.dumps(mod, indent=2) + "\n", encoding="utf-8")
        with pytest.raises(trivy.TrivyError) as e_tfmt:
            trivy.read_raw_report_artifact(
                t_man_path,
                expected_invocation_id="vuln-meta-target",
                expected_sha256=ev_target.report_sha256,
            )
        assert e_tfmt.value.code == expected_code
    mod_sd = json.loads(t_orig.decode("utf-8"))
    mod_sd["source_digest"] = "sha256:" + "0" * 64
    t_man_path.write_text(json.dumps(mod_sd, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(trivy.TrivyError) as e_sd:
        trivy.read_raw_report_artifact(
            t_man_path,
            expected_invocation_id="vuln-meta-target",
            expected_sha256=ev_target.report_sha256,
        )
    assert e_sd.value.code == "trivy_raw_artifact_invalid"
    t_man_path.write_bytes(t_orig)

    # 4. SBOM manifest rejects filesystem/artifact/image/unknown formats AND cross-format
    #    cyclonedx vs spdx-json mismatch against raw ArtifactType.
    assert ev_cdx.raw_delivery is not None
    assert ev_cdx.raw_delivery.manifest_path is not None
    c_man_path = Path(ev_cdx.raw_delivery.manifest_path)
    c_orig = c_man_path.read_bytes()
    for bad_fmt, expected_code in (
        ("filesystem", "trivy_raw_artifact_invalid"),
        ("artifact", "trivy_raw_artifact_invalid"),
        ("image", "trivy_raw_artifact_invalid"),
        ("unknown_fmt", "trivy_raw_artifact_invalid"),
        ("spdx-json", "trivy_raw_artifact_mismatch"),
    ):
        mod = json.loads(c_orig.decode("utf-8"))
        mod["source_format"] = bad_fmt
        c_man_path.write_text(json.dumps(mod, indent=2) + "\n", encoding="utf-8")
        with pytest.raises(trivy.TrivyError) as e_cfmt:
            trivy.read_raw_report_artifact(
                c_man_path,
                expected_invocation_id="vuln-meta-cdx",
                expected_sha256=ev_cdx.report_sha256,
            )
        assert e_cfmt.value.code == expected_code
    c_man_path.write_bytes(c_orig)


def test_s3_filesystem_and_cli_raw_artifact_roundtrip_and_strict_kind_scanners(
    tmp_path, monkeypatch, capsys
):
    _, asset = _make_fake_trivy_asset(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package-lock.json").write_text("{}", encoding="utf-8")
    (root / "note.txt").write_text("clean\n", encoding="utf-8")

    clean_fs_doc = {
        "SchemaVersion": 2,
        "Trivy": {"Version": trivy.TRIVY_VERSION},
        "ArtifactType": "filesystem",
        "Results": [],
    }
    runner = _FakeTrivyRunner(vuln_doc=clean_fs_doc, rule_doc=clean_fs_doc)
    raw_dir = tmp_path / "fs-cli-raw"

    # 1. scan_filesystem across pure-rule, pure-vuln, and mixed vuln+secret.
    cases = [
        (("secret",), "fs-secret-1", "trivy_rule_report_raw", "rule-report.raw.json"),
        (
            ("vuln",),
            "fs-vuln-1",
            "trivy_filesystem_report_raw",
            "filesystem-report.raw.json",
        ),
        (
            ("vuln", "secret"),
            "fs-mixed-1",
            "trivy_filesystem_report_raw",
            "filesystem-report.raw.json",
        ),
    ]
    delivered_manifests: dict[str, tuple[Path, trivy.RawArtifactDeliveryReceipt]] = {}
    for scanners_arg, inv_id, expected_kind, expected_file in cases:
        res_dict = trivy.scan_filesystem(
            root,
            scanners=scanners_arg,
            raw_artifact_dir=raw_dir,
            invocation_id=inv_id,
            tool_asset=asset,
            runner=runner,
        )
        assert res_dict["status"] == "passed" and res_dict["native_exit_code"] == 0
        rd = res_dict["raw_delivery"]
        assert rd["status"] == "delivered"
        assert rd["artifact_kind"] == expected_kind
        assert Path(rd["artifact_path"]).name == expected_file
        receipt = trivy.RawArtifactDeliveryReceipt(**rd)
        # Full receipt read
        _, full_m = trivy.read_raw_report_artifact(
            rd["manifest_path"], expected_receipt=receipt
        )
        assert full_m["verification"]["manifest_digest_verified"] is True
        assert full_m["verification"]["unverified_fields"] == []
        # Partial invocation + sha256 read
        _, part_m = trivy.read_raw_report_artifact(
            rd["manifest_path"],
            expected_invocation_id=inv_id,
            expected_sha256=res_dict["report_sha256"],
        )
        assert part_m["verification"]["manifest_digest_verified"] is False
        assert "target_sha256" in part_m["verification"]["unverified_fields"]
        delivered_manifests[inv_id] = (Path(rd["manifest_path"]), receipt)

    # 2. CLI main(argv) with --scanners vuln produces readable trivy_filesystem_report_raw.
    orig_scan_fs = trivy.scan_filesystem

    def _bound_scan_fs(*args, **kwargs):
        kwargs.setdefault("tool_asset", asset)
        kwargs.setdefault("runner", runner)
        return orig_scan_fs(*args, **kwargs)

    monkeypatch.setattr(trivy, "scan_filesystem", _bound_scan_fs)
    cli_exit = trivy.main(
        [
            "scan",
            "--root",
            str(root),
            "--scanners",
            "vuln",
            "--raw-artifact-dir",
            str(raw_dir),
            "--invocation-id",
            "cli-vuln-1",
            "--json",
        ]
    )
    assert cli_exit == 0
    cli_payload = json.loads(capsys.readouterr().out)
    cli_rd = cli_payload["raw_delivery"]
    assert cli_rd["status"] == "delivered"
    assert cli_rd["artifact_kind"] == "trivy_filesystem_report_raw"
    cli_receipt = trivy.RawArtifactDeliveryReceipt(**cli_rd)
    _, cli_full = trivy.read_raw_report_artifact(
        cli_rd["manifest_path"], expected_receipt=cli_receipt
    )
    assert cli_full["verification"]["unverified_fields"] == []
    _, cli_part = trivy.read_raw_report_artifact(
        cli_rd["manifest_path"],
        expected_invocation_id="cli-vuln-1",
        expected_sha256=cli_payload["report_sha256"],
    )
    assert cli_part["verification"]["manifest_digest_verified"] is False

    # 3. Direct evaluate_vulnerabilities remains trivy_vuln_report_raw and readable in both modes.
    bound = trivy.bind_scan_target(root, tool_asset=asset, runner=runner)
    ev_direct = trivy.evaluate_vulnerabilities(
        bound,
        raw_artifact_dir=raw_dir,
        invocation_id="direct-eval-1",
        runner=runner,
    )
    assert ev_direct.raw_delivery is not None
    assert ev_direct.raw_delivery.artifact_kind == "trivy_vuln_report_raw"
    assert ev_direct.raw_delivery.manifest_path is not None
    trivy.read_raw_report_artifact(
        ev_direct.raw_delivery.manifest_path, expected_receipt=ev_direct.raw_delivery
    )
    trivy.read_raw_report_artifact(
        ev_direct.raw_delivery.manifest_path,
        expected_invocation_id="direct-eval-1",
        expected_sha256=ev_direct.report_sha256,
    )

    # 4. Strict kind/scanner enforcement: rule rejects vuln; filesystem requires vuln;
    #    both reject duplicates, unknown scanners, non-string entries, and kind swaps.
    rule_man_path, rule_receipt = delivered_manifests["fs-secret-1"]
    rule_orig = rule_man_path.read_bytes()
    for bad_patch in (
        {"scanners": ["vuln"]},
        {"scanners": ["vuln", "secret"]},
        {"scanners": ["secret", "secret"]},
        {"scanners": ["unknown"]},
        {"scanners": [["secret"]]},
        {"scanners": []},
        {"severities": ["HIGH", "HIGH"]},
        {"severities": [["HIGH"]]},
        {"artifact_kind": "trivy_filesystem_report_raw"},
    ):
        mod = json.loads(rule_orig.decode("utf-8"))
        mod.update(bad_patch)
        rule_man_path.write_text(json.dumps(mod, indent=2) + "\n", encoding="utf-8")
        with pytest.raises(trivy.TrivyError) as e_rule:
            trivy.read_raw_report_artifact(
                rule_man_path,
                expected_invocation_id="fs-secret-1",
                expected_sha256=rule_receipt.sha256,
            )
        assert e_rule.value.code == "trivy_raw_artifact_invalid"
    rule_man_path.write_bytes(rule_orig)

    fs_man_path, fs_receipt = delivered_manifests["fs-vuln-1"]
    fs_orig = fs_man_path.read_bytes()
    for bad_patch in (
        {"scanners": ["secret"]},
        {"scanners": ["misconfig"]},
        {"scanners": ["vuln", "vuln"]},
        {"scanners": ["vuln", "unknown"]},
        {"scanners": [["vuln"]]},
        {"scanners": []},
        {"artifact_kind": "trivy_rule_report_raw"},
        {"artifact_kind": "trivy_vuln_report_raw"},
    ):
        mod = json.loads(fs_orig.decode("utf-8"))
        mod.update(bad_patch)
        fs_man_path.write_text(json.dumps(mod, indent=2) + "\n", encoding="utf-8")
        with pytest.raises(trivy.TrivyError) as e_fs:
            trivy.read_raw_report_artifact(
                fs_man_path,
                expected_invocation_id="fs-vuln-1",
                expected_sha256=fs_receipt.sha256,
            )
        assert e_fs.value.code == "trivy_raw_artifact_invalid"
    fs_man_path.write_bytes(fs_orig)


@requires_trivy
def test_real_trivy_severity_filter_config_drift_eval_keys_and_raw_delivery(
    tmp_path, monkeypatch, capsys
):
    assert BINARY is not None
    root = tmp_path / "proj"
    root.mkdir()
    (root / "Dockerfile").write_text(
        "FROM ubuntu:latest\nUSER root\n", encoding="utf-8"
    )
    (root / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "fixture",
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "fixture", "version": "1.0.0"},
                    "node_modules/lodash": {"version": "4.17.15"},
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = tmp_path / "trivy.yaml"
    cfg.write_text("quiet: true\n", encoding="utf-8")
    env = {**os.environ, "TRIVY_BIN": BINARY}

    # 1. Real Trivy --severity filtering on Dockerfile misconfig.
    b_low = trivy.bind_scan_target(
        root, scanners=("misconfig",), severities=("LOW",), environ=env
    )
    r_low = trivy.scan_native_rules(b_low, scanners=("misconfig",))
    assert r_low.policy["severities"] == ["LOW"]
    assert r_low.findings and {f["severity"] for f in r_low.findings} == {"LOW"}

    b_high = trivy.bind_scan_target(
        root, scanners=("misconfig",), severities=("HIGH",), environ=env
    )
    r_high = trivy.scan_native_rules(b_high, scanners=("misconfig",))
    assert r_high.policy["severities"] == ["HIGH"]
    assert r_high.findings and {f["severity"] for f in r_high.findings} == {"HIGH"}

    b_all = trivy.bind_scan_target(root, scanners=("misconfig",), environ=env)
    r_all = trivy.scan_native_rules(
        b_all,
        scanners=("misconfig",),
        raw_artifact_dir=tmp_path / "real-raw",
        invocation_id="real-rule-1",
    )
    assert {"LOW", "HIGH"} <= {f["severity"] for f in r_all.findings}
    assert r_all.raw_delivery is not None and r_all.raw_delivery.status == "delivered"
    assert r_all.raw_delivery.manifest_path is not None
    raw_bytes, _ = trivy.read_raw_report_artifact(
        r_all.raw_delivery.manifest_path,
        expected_sha256=r_all.report_sha256,
        expected_invocation_id="real-rule-1",
    )
    assert json.loads(raw_bytes.decode("utf-8"))["SchemaVersion"] == 2

    # 2. Real Trivy SBOM config drift + distinct completed evaluation keys.
    bound = trivy.bind_scan_target(
        root, config_path=cfg, db_mode="offline_pinned", environ=env
    )
    inv = trivy.observe_inventory(bound)
    cdx = trivy.convert_sbom(inv, sbom_format="cyclonedx")
    spdx = trivy.convert_sbom(inv, sbom_format="spdx-json")
    if bound.db.authority == "observed_local_db":
        ev_fs = trivy.evaluate_vulnerabilities(bound)
        ev_cdx_0 = trivy.evaluate_vulnerabilities(bound, sbom=cdx)
        ev_cdx_1 = trivy.evaluate_vulnerabilities(bound, sbom=cdx, exit_code=1)
        ev_spdx = trivy.evaluate_vulnerabilities(bound, sbom=spdx)
        keys = {
            bound.binding_evaluation_cache_key,
            ev_fs.evaluation_cache_key,
            ev_cdx_0.evaluation_cache_key,
            ev_cdx_1.evaluation_cache_key,
            ev_spdx.evaluation_cache_key,
        }
        assert None not in keys and len(keys) == 5

        cfg.write_text("quiet: false\n", encoding="utf-8")
        ev_drift = trivy.evaluate_vulnerabilities(bound, sbom=cdx)
        assert ev_drift.status == "error" and ev_drift.reason == "trivy_config_changed"
        assert ev_drift.evaluation_cache_key is None

    # 3. Real Trivy 0.76.1 writing raw artifacts inside target directory succeeds for rule & direct eval.
    clean_proj = tmp_path / "clean-in-target"
    clean_proj.mkdir()
    (clean_proj / "note.txt").write_text("hello\n", encoding="utf-8")
    (clean_proj / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "clean-fixture",
                "lockfileVersion": 3,
                "packages": {"": {"name": "clean-fixture", "version": "1.0.0"}},
            }
        ),
        encoding="utf-8",
    )
    in_target_dir = clean_proj / ".artifacts" / "raw"
    b_clean_rule = trivy.bind_scan_target(clean_proj, scanners=("secret",), environ=env)
    res_in_rule = trivy.scan_native_rules(
        b_clean_rule,
        scanners=("secret",),
        raw_artifact_dir=in_target_dir,
        invocation_id="real-in-target-rule",
    )
    assert res_in_rule.status == "passed" and res_in_rule.native_exit_code == 0
    assert (
        res_in_rule.raw_delivery is not None
        and res_in_rule.raw_delivery.status == "delivered"
        and res_in_rule.raw_delivery.manifest_path is not None
    )
    trivy.read_raw_report_artifact(
        res_in_rule.raw_delivery.manifest_path,
        expected_receipt=res_in_rule.raw_delivery,
    )
    b_clean_eval = trivy.bind_scan_target(
        clean_proj, db_mode="offline_pinned", environ=env
    )
    if b_clean_eval.db.authority == "observed_local_db":
        res_in_eval = trivy.evaluate_vulnerabilities(
            b_clean_eval,
            raw_artifact_dir=in_target_dir,
            invocation_id="real-in-target-eval",
        )
        assert res_in_eval.status == "passed" and res_in_eval.native_exit_code == 0
        assert (
            res_in_eval.raw_delivery is not None
            and res_in_eval.raw_delivery.status == "delivered"
            and res_in_eval.raw_delivery.manifest_path is not None
        )
        trivy.read_raw_report_artifact(
            res_in_eval.raw_delivery.manifest_path,
            expected_receipt=res_in_eval.raw_delivery,
        )
        # 4. Real Trivy 0.76.1 vuln raw artifact rejects list evaluation_source & invalid source_format.
        real_man_path = Path(res_in_eval.raw_delivery.manifest_path)
        real_orig = real_man_path.read_bytes()
        for patch_fields in (
            {"evaluation_source": ["target"]},
            {"source_format": "cyclonedx"},
            {"source_format": "unknown_fmt"},
        ):
            mod = json.loads(real_orig.decode("utf-8"))
            mod.update(patch_fields)
            real_man_path.write_text(json.dumps(mod, indent=2) + "\n", encoding="utf-8")
            with pytest.raises(trivy.TrivyError) as real_err:
                trivy.read_raw_report_artifact(
                    real_man_path,
                    expected_invocation_id="real-in-target-eval",
                    expected_sha256=res_in_eval.report_sha256,
                )
            assert real_err.value.code == "trivy_raw_artifact_invalid"
        real_man_path.write_bytes(real_orig)

        # 5. Real Trivy 0.76.1 roundtrip across all 5 filesystem/CLI/direct-eval raw entries.
        fs_raw_dir = tmp_path / "real-fs-roundtrip"
        for scanners_arg, inv_id, exp_kind in (
            (("secret",), "real-fs-secret", "trivy_rule_report_raw"),
            (("vuln",), "real-fs-vuln", "trivy_filesystem_report_raw"),
            (("vuln", "secret"), "real-fs-mixed", "trivy_filesystem_report_raw"),
        ):
            r_fs = trivy.scan_filesystem(
                clean_proj,
                scanners=scanners_arg,
                raw_artifact_dir=fs_raw_dir,
                invocation_id=inv_id,
                environ=env,
            )
            assert r_fs["status"] == "passed" and r_fs["native_exit_code"] == 0
            rd = r_fs["raw_delivery"]
            assert rd["status"] == "delivered" and rd["artifact_kind"] == exp_kind
            rec = trivy.RawArtifactDeliveryReceipt(**rd)
            _, fm = trivy.read_raw_report_artifact(
                rd["manifest_path"], expected_receipt=rec
            )
            assert fm["verification"]["unverified_fields"] == []
            _, pm = trivy.read_raw_report_artifact(
                rd["manifest_path"],
                expected_invocation_id=inv_id,
                expected_sha256=r_fs["report_sha256"],
            )
            assert pm["verification"]["manifest_digest_verified"] is False

        monkeypatch.setenv("TRIVY_BIN", BINARY)
        capsys.readouterr()
        assert (
            trivy.main(
                [
                    "scan",
                    "--root",
                    str(clean_proj),
                    "--scanners",
                    "vuln",
                    "--raw-artifact-dir",
                    str(fs_raw_dir),
                    "--invocation-id",
                    "real-cli-vuln",
                    "--json",
                ]
            )
            == 0
        )
        cli_out = json.loads(capsys.readouterr().out)
        cli_rd = cli_out["raw_delivery"]
        assert (
            cli_rd["status"] == "delivered"
            and cli_rd["artifact_kind"] == "trivy_filesystem_report_raw"
        )
        cli_rec = trivy.RawArtifactDeliveryReceipt(**cli_rd)
        trivy.read_raw_report_artifact(
            cli_rd["manifest_path"], expected_receipt=cli_rec
        )
        trivy.read_raw_report_artifact(
            cli_rd["manifest_path"],
            expected_invocation_id="real-cli-vuln",
            expected_sha256=cli_out["report_sha256"],
        )
