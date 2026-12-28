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
