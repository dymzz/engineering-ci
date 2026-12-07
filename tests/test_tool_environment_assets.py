"""Tests for IP12.C2 shared tool environment binding and prepared ToolAsset contracts."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from engineering_ci import check_contract, tool_assets, tool_environment

SHA_A = "a" * 64
SHA_B = "b" * 64


def _make_fake_venv(root: Path, *, tool_name: str | None = None) -> tuple[Path, Path]:
    bin_sub = "Scripts" if os.name == "nt" else "bin"
    bin_dir = root / bin_sub
    bin_dir.mkdir(parents=True, exist_ok=True)
    (root / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    py_name = "python.exe" if os.name == "nt" else "python"
    py_exe = bin_dir / py_name
    py_exe.write_bytes(b"")
    if tool_name is not None:
        exe_name = f"{tool_name}.exe" if os.name == "nt" else tool_name
        (bin_dir / exe_name).write_bytes(b"")
    return root, py_exe


class TestBindEnvironmentAndReadiness:
    def test_bind_environment_reads_checkout_and_runtime_metadata(self, tmp_path: Path):
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".python-version").write_text("3.14\n", encoding="utf-8")
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "engineering-ci"\nrequires-python = ">=3.14"\n'
            '[dependency-groups]\ndev = ["lefthook==2.2.2"]\n',
            encoding="utf-8",
        )
        (repo / "uv.lock").write_text(
            '[[package]]\nname = "lefthook"\nversion = "2.2.2"\n',
            encoding="utf-8",
        )
        (repo / ".dagger").mkdir()
        (repo / ".dagger" / "pyproject.toml").write_text(
            '[project]\nname = "engineering-ci-module"\nrequires-python = ">=3.14"\n',
            encoding="utf-8",
        )
        venv_root, py_exe = _make_fake_venv(tmp_path / "env")
        calls: list[tuple[object, ...]] = []

        def fake_check_output(cmd, **kwargs):
            calls.append((tuple(cmd), kwargs["env"].get("PYTHONPATH")))
            return b""

        bound = tool_environment.bind_environment(
            project_root=repo,
            python_executable=py_exe,
            prefix=venv_root,
            environ={"UV_PROJECT_ENVIRONMENT": str(venv_root), "PYTHONPATH": "/leaked"},
            require_venv=True,
            check_uv_env_agreement=True,
            verify_source_composition=True,
            expected_module_file=repo / "src/engineering_ci/cli/verify.py",
            expected_module_relpath="src/engineering_ci/cli/verify.py",
            check_output=fake_check_output,
        )
        assert bound.managed_eci_source is True
        assert bound.candidate_source == (repo / "src").resolve()
        assert bound.is_venv is True
        assert bound.source_composition_verified is True
        assert bound.python_version_file == "3.14"
        assert bound.requires_python == ">=3.14"
        assert bound.dagger_requires_python == ">=3.14"
        assert bound.lock_path == (repo / "uv.lock").resolve()
        assert len(calls) == 1
        assert calls[0][0][-1] == "check-environment"
        assert calls[0][1] == ""

    def test_bind_environment_rejects_non_venv_uv_mismatch_and_bad_composition(
        self, tmp_path: Path
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "engineering-ci"\n', encoding="utf-8"
        )
        not_venv = tmp_path / "plain"
        (not_venv / "bin").mkdir(parents=True)
        py_plain = not_venv / "bin" / "python"
        py_plain.write_bytes(b"")

        with pytest.raises(
            tool_environment.ToolEnvironmentError,
            match="prepared dependency environment",
        ):
            tool_environment.bind_environment(
                project_root=repo,
                python_executable=py_plain,
                prefix=not_venv,
                require_venv=True,
            )

        venv_root, py_exe = _make_fake_venv(tmp_path / "venv-a")
        other_venv = tmp_path / "venv-b"
        other_venv.mkdir()
        with pytest.raises(
            tool_environment.ToolEnvironmentError,
            match="UV_PROJECT_ENVIRONMENT=",
        ):
            tool_environment.bind_environment(
                project_root=repo,
                python_executable=py_exe,
                prefix=venv_root,
                environ={"UV_PROJECT_ENVIRONMENT": str(other_venv)},
                require_venv=True,
            )

        def fail_composition(cmd, **kwargs):
            raise subprocess.CalledProcessError(
                1, cmd, output=b"engineering-ci still installed"
            )

        with pytest.raises(
            tool_environment.ToolEnvironmentError,
            match="incompatible source-development environment",
        ):
            tool_environment.bind_environment(
                project_root=repo,
                python_executable=py_exe,
                prefix=venv_root,
                environ={"UV_PROJECT_ENVIRONMENT": str(venv_root)},
                require_venv=True,
                verify_source_composition=True,
                check_output=fail_composition,
            )

    def test_resolve_tool_binary_x43_never_trusts_unbound_or_external_markers(
        self, tmp_path: Path
    ):
        _venv_root, py_exe = _make_fake_venv(tmp_path / "venv", tool_name="lefthook")
        sibling = py_exe.parent / ("lefthook.exe" if os.name == "nt" else "lefthook")
        foreign_dir = tmp_path / "foreign"
        foreign_dir.mkdir()
        foreign = foreign_dir / sibling.name
        foreign.write_bytes(b"")

        # Unpaired marker ignored
        assert tool_environment.resolve_tool_binary(
            "lefthook",
            python_executable=py_exe,
            allow_external=True,
            bound_tool_env="ECI_BOUND_LEFTHOOK",
            environ={"ECI_BOUND_LEFTHOOK": str(foreign)},
        ) == str(sibling)
        # Paired marker honored only when allow_external=True
        assert tool_environment.resolve_tool_binary(
            "lefthook",
            python_executable=py_exe,
            allow_external=True,
            bound_tool_env="ECI_BOUND_LEFTHOOK",
            environ={
                "ECI_BOUND_LEFTHOOK": str(foreign),
                "ECI_BOUND_PYTHON": str(py_exe),
            },
        ) == str(foreign)
        # With allow_external=False, even paired foreign marker is refused and sibling is selected
        assert tool_environment.resolve_tool_binary(
            "lefthook",
            python_executable=py_exe,
            allow_external=False,
            bound_tool_env="ECI_BOUND_LEFTHOOK",
            environ={
                "ECI_BOUND_LEFTHOOK": str(foreign),
                "ECI_BOUND_PYTHON": str(py_exe),
            },
            which=lambda _name: str(foreign),
        ) == str(sibling)
        # When sibling is missing and allow_external=False, PATH is never used
        sibling.unlink()
        with pytest.raises(FileNotFoundError, match="lefthook is not available"):
            tool_environment.resolve_tool_binary(
                "lefthook",
                python_executable=py_exe,
                allow_external=False,
                bound_tool_env="ECI_BOUND_LEFTHOOK",
                environ={
                    "ECI_BOUND_LEFTHOOK": str(foreign),
                    "ECI_BOUND_PYTHON": str(py_exe),
                },
                which=lambda _name: str(foreign),
            )

    def test_require_ready_tool_validates_dist_companions_uv_check_and_binary_version(
        self, tmp_path: Path
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "engineering-ci"\n'
            '[dependency-groups]\ndev = ["lefthook==2.2.2"]\n',
            encoding="utf-8",
        )
        venv_root, py_exe = _make_fake_venv(tmp_path / "env", tool_name="lefthook")
        bound = tool_environment.bind_environment(
            project_root=repo,
            python_executable=py_exe,
            prefix=venv_root,
            environ={"UV_PROJECT_ENVIRONMENT": str(venv_root)},
            require_venv=True,
        )
        commands: list[tuple[str, ...]] = []

        def fake_check_output(cmd, **kwargs):
            commands.append(tuple(cmd))
            assert kwargs["env"]["PYTHONPATH"] == ""
            if cmd[0].endswith("uv"):
                assert "--check" in cmd
                assert "--offline" in cmd
                assert "--no-install-project" in cmd
                return b""
            return b"2.2.2\n"

        ready = tool_environment.require_ready_tool(
            bound,
            "lefthook",
            display_name="Lefthook",
            require_companion_bins=("dagger",),
            verify_uv_sync=True,
            check_output=fake_check_output,
            which=lambda name: f"/usr/bin/{name}",
            distributions_lookup=lambda **_: [SimpleNamespace(version="2.2.2")],
        )
        assert ready.expected_version == "2.2.2"
        assert ready.actual_version == "2.2.2"
        assert ready.pin_source == "pyproject.toml"
        assert ready.uv_sync_checked is True
        assert dict(ready.companion_bins) == {"dagger": "/usr/bin/dagger"}
        assert len(commands) == 2

        # Drifted binary version refused
        with pytest.raises(
            tool_environment.ToolEnvironmentError,
            match="Lefthook executable: pyproject.toml requires 2.2.2",
        ):
            tool_environment.require_ready_tool(
                bound,
                "lefthook",
                display_name="Lefthook",
                check_output=lambda *_, **__: b"2.1.0\n",
                distributions_lookup=lambda **_: [SimpleNamespace(version="2.2.2")],
            )

        # Missing/wrong distribution refused before running tool binary
        with pytest.raises(
            tool_environment.ToolEnvironmentError,
            match="Lefthook distribution: pyproject.toml requires 2.2.2, found 2.0.0",
        ):
            tool_environment.require_ready_tool(
                bound,
                "lefthook",
                display_name="Lefthook",
                check_output=lambda *_, **__: pytest.fail("must not execute binary"),
                distributions_lookup=lambda **_: [SimpleNamespace(version="2.0.0")],
            )

        # Missing companion binary refused
        with pytest.raises(FileNotFoundError, match="dagger is not available"):
            tool_environment.require_ready_tool(
                bound,
                "lefthook",
                display_name="Lefthook",
                require_companion_bins=("dagger",),
                which=lambda _name: None,
                check_output=lambda *_, **__: pytest.fail("must not execute binary"),
                distributions_lookup=lambda **_: [SimpleNamespace(version="2.2.2")],
            )


class TestProjectInvocationEnv:
    def test_pytest_session_preserves_safepath_and_does_not_mutate_input(
        self, tmp_path: Path
    ):
        original = {
            "PYTHONPATH": "rel/path",
            "PYTHONSAFEPATH": "1",
            "ECI_BOUND_PYTHON": "/stale/python",
            "CUSTOM": "keep",
        }
        snapshot = dict(original)

        projected_consumer = tool_environment.project_invocation_env(
            original,
            mode="pytest_session",
            candidate_source=tmp_path / "src",
            lock_path=None,
            strip_bound_markers=True,
        )
        assert original == snapshot
        expected_path = os.pathsep.join([str(tmp_path / "src"), "rel/path"])
        assert projected_consumer.env["PYTHONPATH"] == expected_path
        assert (
            projected_consumer.env[tool_environment.SESSION_PYTHONPATH_ENV]
            == expected_path
        )
        assert projected_consumer.env["PYTHONSAFEPATH"] == "1"
        assert "ECI_BOUND_PYTHON" not in projected_consumer.env

        projected_locked = tool_environment.project_invocation_env(
            original,
            mode="pytest_session",
            candidate_source=tmp_path / "src",
            lock_path=tmp_path / "uv.lock",
        )
        assert "PYTHONPATH" not in projected_locked.env
        assert (
            projected_locked.env[tool_environment.SESSION_PYTHONPATH_ENV] == "rel/path"
        )

    def test_consumer_isolation_strips_eci_and_host_while_preserving_target(
        self, tmp_path: Path
    ):
        eci = tmp_path / "eci"
        (eci / "src").mkdir(parents=True)
        eci_venv = eci / ".venv"
        (eci_venv / "Scripts").mkdir(parents=True)
        consumer = tmp_path / "consumer"
        consumer.mkdir()
        target_venv = tmp_path / "target-venv"
        target_venv.mkdir()
        host_venv = tmp_path / "shared-host-venv"
        (host_venv / "bin").mkdir(parents=True)

        base = {
            "ECI_BOUND_PYTHON": str(host_venv / "bin" / "python"),
            "ECI_BOUND_LEFTHOOK": str(host_venv / "bin" / "lefthook"),
            "UV_PROJECT": str(eci),
            "UV_PROJECT_ENVIRONMENT": str(target_venv),
            "VIRTUAL_ENV": str(host_venv),
            "PYTHONPATH": os.pathsep.join([str(eci / "src"), str(consumer / "lib")]),
            "PATH": os.pathsep.join([str(host_venv / "bin"), "/usr/bin"]),
            "UV_NO_SYNC": "1",
        }
        projected = tool_environment.project_invocation_env(
            base,
            mode="consumer_isolation",
            source_root=eci,
            consumer_root=consumer,
            active_prefix=host_venv,
        )
        assert "ECI_BOUND_PYTHON" not in projected.env
        assert "ECI_BOUND_LEFTHOOK" not in projected.env
        assert "UV_PROJECT" not in projected.env
        assert "VIRTUAL_ENV" not in projected.env
        assert (
            Path(projected.env["UV_PROJECT_ENVIRONMENT"]).resolve()
            == target_venv.resolve()
        )
        assert (
            Path(projected.env["PYTHONPATH"]).resolve() == (consumer / "lib").resolve()
        )
        assert projected.env["UV_NO_SYNC"] == "1"
        assert projected.preserved_uv_environment == target_venv.resolve()
        assert str(host_venv / "bin") not in projected.env["PATH"]

    def test_rejects_unknown_mode_and_missing_consumer_roots(self):
        with pytest.raises(tool_environment.ToolEnvironmentError, match="unsupported"):
            tool_environment.project_invocation_env({}, mode="unknown")
        with pytest.raises(tool_environment.ToolEnvironmentError, match="source_root"):
            tool_environment.project_invocation_env({}, mode="consumer_isolation")


class TestPythonVersionAlignment:
    def test_bind_environment_checks_python_version_pin_alignment(self, tmp_path: Path):
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".python-version").write_text("3.14\n", encoding="utf-8")
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "engineering-ci"\nrequires-python = ">=3.14"\n',
            encoding="utf-8",
        )
        venv_root, py_exe = _make_fake_venv(tmp_path / "env")

        bound = tool_environment.bind_environment(
            project_root=repo,
            python_executable=py_exe,
            prefix=venv_root,
            environ={"UV_PROJECT_ENVIRONMENT": str(venv_root)},
            require_venv=True,
            python_version_info=(3, 14),
        )
        assert bound.python_version_file == "3.14"

        with pytest.raises(
            tool_environment.ToolEnvironmentError,
            match="interpreter version mismatch: environment has 3.13, project requires 3.14",
        ) as exc_info:
            tool_environment.bind_environment(
                project_root=repo,
                python_executable=py_exe,
                prefix=venv_root,
                environ={"UV_PROJECT_ENVIRONMENT": str(venv_root)},
                require_venv=True,
                python_version_info=(3, 13),
            )
        assert exc_info.value.code == "python_version_mismatch"

        with pytest.raises(
            tool_environment.ToolEnvironmentError,
            match="interpreter version mismatch: environment has 3.12, project requires 3.14",
        ):
            tool_environment.bind_environment(
                project_root=repo,
                python_executable=py_exe,
                prefix=venv_root,
                environ={"UV_PROJECT_ENVIRONMENT": str(venv_root)},
                require_venv=True,
                check_python_version=True,
                check_output=lambda *_, **__: b"3.12\n",
            )

    def test_require_ready_tool_extracts_last_version_token_and_normalizes_pep503(
        self, tmp_path: Path
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "engineering-ci"\n'
            '[dependency-groups]\ndev = ["Ruff==0.16.10"]\n',
            encoding="utf-8",
        )
        (repo / "uv.lock").write_text(
            '[[package]]\nname = "PyTest_Cov"\nversion = "7.0.0"\n',
            encoding="utf-8",
        )
        assert tool_environment.required_tool_version(repo, "pytest-cov") == (
            "7.0.0",
            "uv.lock",
        )
        venv_root, py_exe = _make_fake_venv(tmp_path / "env", tool_name="ruff")
        bound = tool_environment.bind_environment(
            project_root=repo,
            python_executable=py_exe,
            prefix=venv_root,
            environ={"UV_PROJECT_ENVIRONMENT": str(venv_root)},
            require_venv=True,
        )
        ready = tool_environment.require_ready_tool(
            bound,
            "ruff",
            version_args=("--version",),
            check_output=lambda *_, **__: b"ruff 0.16.10\r\n",
            distributions_lookup=lambda **_: [SimpleNamespace(version="0.16.10")],
        )
        assert ready.expected_version == "0.16.10"
        assert ready.actual_version == "0.16.10"
        assert ready.pin_source == "pyproject.toml"


class TestPreparedToolAsset:
    def test_bind_prepared_asset_accepts_eci_pinned_and_runtime_tool_access(self):
        eci_bound = tool_assets.bind_prepared_asset(
            tool_assets.ToolAssetRef(
                tool_id="ruff",
                tool_id_source="eci_pinned_asset",
                version="0.16.10",
                platform="win32-amd64",
                source="uv.lock",
                artifact_sha256=SHA_A,
            ),
            tool_assets.ToolAccessRef(
                access_id="ruff/check",
                authority="eci_local_entry",
            ),
            cache_scope="uv_cache",
            executable_path="/venv/bin/ruff",
            admission_ref="admission:pending",
        )
        assert eci_bound.to_tool_identity() == check_contract.ToolIdentity(
            access_id="ruff/check",
            tool_id="ruff",
            tool_id_source="eci_pinned_asset",
            version="0.16.10",
            artifact_sha256=SHA_A,
            authority="eci_local_entry",
        )
        assert eci_bound.admission_verified is False
        assert eci_bound.computation_cache_key is None
        assert eci_bound.t2_evidence_eligible is False
        ref = eci_bound.to_tool_ref()
        assert ref["executable"] == "/venv/bin/ruff"
        assert ref["tool_id"] == "ruff"

        runtime_bound = tool_assets.bind_prepared_asset(
            {
                "tool_id": "trivy",
                "tool_id_source": "runtime_tool_asset",
                "version": "0.60.0",
                "platform": "linux-amd64",
                "source": "runtime_registry",
                "artifact_sha256": SHA_B,
            },
            {
                "access_id": "trivy.scan",
                "authority": "runtime_tool_access",
                "group_id": "security",
                "tool_id": "trivy",
            },
            cache_scope="runtime_asset_cache",
            executable_sha256=SHA_A,
        )
        assert runtime_bound.access.authority == "runtime_tool_access"
        assert runtime_bound.access.group_id == "security"
        assert runtime_bound.access.tool_id == "trivy"
        assert runtime_bound.asset.artifact_sha256 == SHA_B
        assert runtime_bound.executable_sha256 == SHA_A
        assert runtime_bound.to_tool_identity().access_id == "trivy.scan"

    @pytest.mark.parametrize(
        ("overrides", "expected_code"),
        [
            ({"tool_id": "eci/tests/pytest"}, "tool_id_cannot_be_check_id"),
            ({"tool_id_source": "self_reported"}, "tool_asset_source_invalid"),
            ({"artifact_sha256": f"sha256:{SHA_A}"}, "tool_artifact_sha256_invalid"),
            ({"artifact_sha256": "A" * 64}, "tool_artifact_sha256_invalid"),
            ({"cache_scope": "computation_cache"}, "tool_cache_scope_invalid"),
            ({"cache_scope": "t2_evidence"}, "tool_cache_scope_invalid"),
            (
                {
                    "authority": "runtime_tool_access",
                    "access_id": "trivy.scan",
                    "tool_id_source": "eci_pinned_asset",
                    "access_tool_id": "ruff",
                },
                "tool_asset_source_mismatch",
            ),
            (
                {
                    "authority": "runtime_tool_access",
                    "access_id": "trivy.scan",
                    "tool_id_source": "runtime_tool_asset",
                },
                "runtime_access_tool_id_missing",
            ),
            (
                {
                    "authority": "runtime_tool_access",
                    "access_id": "trivy.scan",
                    "tool_id_source": "runtime_tool_asset",
                    "access_tool_id": "trivy",
                },
                "runtime_access_tool_id_mismatch",
            ),
            (
                {
                    "access_tool_id": "other-tool",
                },
                "tool_access_tool_id_mismatch",
            ),
            (
                {
                    "executable_sha256": "not-a-digest",
                },
                "tool_executable_sha256_invalid",
            ),
        ],
    )
    def test_bind_prepared_asset_rejects_conflated_ids_sources_and_cache_scopes(
        self, overrides: dict[str, str], expected_code: str
    ):
        asset = {
            "tool_id": "ruff",
            "tool_id_source": "eci_pinned_asset",
            "version": "0.16.10",
            "platform": "linux-amd64",
            "source": "uv.lock",
            "artifact_sha256": SHA_A,
        }
        access = {
            "access_id": "ruff/check",
            "authority": "eci_local_entry",
        }
        overrides = dict(overrides)
        cache_scope = overrides.pop("cache_scope", "tool_install_cache")
        executable_sha256 = overrides.pop("executable_sha256", None)
        access_tool_id = overrides.pop("access_tool_id", None)
        if access_tool_id is not None:
            access["tool_id"] = access_tool_id
        for key, value in overrides.items():
            if key in asset:
                asset[key] = value
            else:
                access[key] = value
        with pytest.raises(tool_assets.ToolAssetError) as exc_info:
            tool_assets.bind_prepared_asset(
                asset,
                access,
                cache_scope=cache_scope,
                executable_sha256=executable_sha256,
            )
        assert exc_info.value.code == expected_code

    def test_project_observed_tool_ref_separates_runtime_pinned_and_unverified_paths(
        self,
    ):
        pinned = tool_assets.ToolAssetRef(
            tool_id="weaver",
            tool_id_source="eci_pinned_asset",
            version="0.28.0",
            platform="linux/amd64",
            source="https://example.invalid/weaver.tar.xz",
            artifact_sha256=SHA_A,
        )
        # 1. Exact pin match binds verified eci_pinned_asset and keeps executable digest separate.
        ref, bound = tool_assets.project_observed_tool_ref(
            "weaver/registry-check",
            pinned_asset=pinned,
            observed_artifact_sha256=SHA_A,
            observed_version="0.28.0",
            executable="/usr/local/bin/weaver",
            executable_sha256=SHA_B,
            cache_scope="dagger_tooling_cache",
        )
        assert bound is not None
        assert bound.asset.artifact_sha256 == SHA_A
        assert bound.executable_sha256 == SHA_B
        assert ref["tool_id"] == "weaver"
        assert ref["tool_id_source"] == "eci_pinned_asset"
        assert ref["authority"] == "eci_local_entry"
        assert ref["artifact_sha256"] == SHA_A

        # 2. Digest or version mismatch degrades cleanly to unverified eci_local_entry.
        unverified_digest, bound_none = tool_assets.project_observed_tool_ref(
            "weaver/registry-check",
            pinned_asset=pinned,
            observed_artifact_sha256=SHA_B,
            observed_version="0.28.0",
        )
        assert bound_none is None
        assert unverified_digest["authority"] == "eci_local_entry"
        assert unverified_digest["tool_id"] is None
        assert unverified_digest["tool_id_source"] is None
        assert unverified_digest["artifact_sha256"] == SHA_B

        unverified_ver, bound_none_ver = tool_assets.project_observed_tool_ref(
            "weaver/registry-check",
            pinned_asset=pinned,
            observed_artifact_sha256=SHA_A,
            observed_version="0.27.0",
        )
        assert bound_none_ver is None
        assert unverified_ver["tool_id"] is None
        assert unverified_ver["tool_id_source"] is None

        # 3. Runtime #27 adopter enforces authoritative ToolAccess.tool_id == ToolAsset.tool_id.
        rt_asset = {
            "tool_id": "weaver",
            "tool_id_source": "runtime_tool_asset",
            "version": "0.28.0",
            "platform": "linux/amd64",
            "source": "runtime_registry",
            "artifact_sha256": SHA_A,
        }
        rt_access = {
            "access_id": "runtime.weaver.check",
            "authority": "runtime_tool_access",
            "tool_id": "weaver",
            "group_id": "semconv",
        }
        rt_ref, rt_bound = tool_assets.project_observed_tool_ref(
            "weaver/registry-check",
            pinned_asset=pinned,
            observed_artifact_sha256=SHA_A,
            observed_version="0.28.0",
            runtime_asset=rt_asset,
            runtime_access=rt_access,
            cache_scope="runtime_asset_cache",
        )
        assert rt_bound is not None
        assert rt_ref["authority"] == "runtime_tool_access"
        assert rt_ref["tool_id_source"] == "runtime_tool_asset"
        assert rt_ref["access_id"] == "runtime.weaver.check"

        with pytest.raises(tool_assets.ToolAssetError) as mismatch:
            tool_assets.project_observed_tool_ref(
                "weaver/registry-check",
                observed_artifact_sha256=SHA_A,
                observed_version="0.28.0",
                runtime_asset=rt_asset,
                runtime_access={**rt_access, "tool_id": "other"},
            )
        assert mismatch.value.code == "runtime_access_tool_id_mismatch"

        with pytest.raises(tool_assets.ToolAssetError) as digest_err:
            tool_assets.project_observed_tool_ref(
                "weaver/registry-check",
                observed_artifact_sha256=SHA_B,
                observed_version="0.28.0",
                runtime_asset=rt_asset,
                runtime_access=rt_access,
            )
        assert digest_err.value.code == "runtime_asset_digest_mismatch"

    @given(
        tool_id=st.from_regex(r"[a-z0-9][a-z0-9._-]{0,20}", fullmatch=True),
        version=st.from_regex(r"[0-9]+\.[0-9]+\.[0-9]+", fullmatch=True),
        digest=st.from_regex(r"[0-9a-f]{64}", fullmatch=True),
        scope=st.sampled_from(sorted(tool_assets.TOOL_CACHE_SCOPES)),
    )
    def test_prepared_asset_never_self_admits_or_promotes_to_t2(
        self, tool_id: str, version: str, digest: str, scope: str
    ):
        bound = tool_assets.bind_prepared_asset(
            tool_assets.ToolAssetRef(
                tool_id=tool_id,
                tool_id_source="eci_pinned_asset",
                version=version,
                platform="linux-amd64",
                source="uv.lock",
                artifact_sha256=digest,
            ),
            tool_assets.ToolAccessRef(
                access_id=f"{tool_id}/run",
                authority="eci_local_entry",
            ),
            cache_scope=scope,
        )
        assert bound.admission_verified is False
        assert bound.t2_evidence_eligible is False
        assert bound.computation_cache_key is None
        assert bound.to_tool_identity().tool_id == tool_id


def test_pytest_tool_standalone_module_has_zero_package_import_at_launch():
    """Stand-alone execution of pytest_tool.py keeps zero top-level engineering_ci imports."""
    script = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "engineering_ci"
        / "pytest_tool.py"
    )
    probe = subprocess.run(
        [
            sys.executable,
            "-P",
            "-c",
            (
                "import importlib.util, sys; "
                f"spec = importlib.util.spec_from_file_location('standalone_pt', {str(script)!r}); "
                "mod = importlib.util.module_from_spec(spec); "
                "spec.loader.exec_module(mod); "
                "assert 'engineering_ci' not in sys.modules; "
                "assert 'engineering_ci/tool_environment.py' in mod.implementation_sources()"
            ),
        ],
        env={**os.environ, "PYTHONPATH": ""},
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr


def test_f03_standalone_tool_environment_cli_matches_python_verdicts(tmp_path: Path):
    """F03: scripts/eci-env.sh delegates directly to standalone tool_environment.py."""
    script = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "engineering_ci"
        / "tool_environment.py"
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".python-version").write_text(
        f"{sys.version_info[0]}.{sys.version_info[1]}\n", encoding="utf-8"
    )
    (repo / "uv.lock").write_text(
        '[[package]]\nname = "PyTest_Cov"\nversion = "7.0.0"\n',
        encoding="utf-8",
    )
    clean_env = {**os.environ, "PYTHONPATH": ""}

    lock_probe = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-X",
            "utf8",
            str(script),
            "lock-version",
            str(repo / "uv.lock"),
            "pytest-cov",
        ],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert lock_probe.returncode == 0, lock_probe.stderr
    assert lock_probe.stdout.strip() == "7.0.0"

    interp_ok = subprocess.run(
        [
            sys.executable,
            "-P",
            "-X",
            "utf8",
            str(script),
            "validate-interpreter",
            str(repo),
            sys.prefix,
        ],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert interp_ok.returncode == 0, interp_ok.stderr

    (repo / ".python-version").write_text("3.9\n", encoding="utf-8")
    interp_mismatch = subprocess.run(
        [
            sys.executable,
            "-P",
            "-X",
            "utf8",
            str(script),
            "validate-interpreter",
            str(repo),
            sys.prefix,
        ],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert interp_mismatch.returncode == 1
    assert "interpreter version mismatch" in interp_mismatch.stderr
