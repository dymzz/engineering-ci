"""Stage 03 (#185) PR 1 tests: IP07.B1 native invocation / E17 delivery separation and minimal IP07.B3 report reducer & reader."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import hashlib
import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest
from _git_repo import init_selection_app

from engineering_ci import (
    check_contract,
    execution,
    hygiene,
    native_producer,
    plan_contract,
    workflow_analysis,
)
from engineering_ci.evidence import process as evidence_process
from engineering_ci.evidence import report as evidence_report

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / ".dagger/src/engineering_ci_module"
SELECTION_FIXTURE = ROOT / "tests/fixtures/selection-app"


def _load_dagger_module(
    monkeypatch, name: str, *, package_name: str = "stage03_dagger"
):
    """Load one Dagger module cleanly under an explicit test double."""
    stub = sys.modules.get("dagger")
    if stub is None or not hasattr(stub, "Platform"):
        stub = types.ModuleType("dagger")
        stub.Directory = object
        stub.File = object
        stub.Container = object
        stub.Secret = object
        stub.Platform = str
        stub.field = lambda *a, **kw: None
        stub.function = lambda fn=None, **kw: (
            fn if fn is not None else (lambda inner: inner)
        )
        stub.check = lambda fn=None, **kw: (
            fn if fn is not None else (lambda inner: inner)
        )
        stub.object_type = lambda cls: cls
        stub.DefaultPath = lambda *a, **kw: object()
        stub.Ignore = lambda *a, **kw: object()
        stub.Doc = lambda *a, **kw: object()
        stub.ReturnType = types.SimpleNamespace(ANY=object())
        stub.dag = types.SimpleNamespace()
        monkeypatch.setitem(sys.modules, "dagger", stub)
    pkg = sys.modules.get(package_name)
    if pkg is None:
        pkg = types.ModuleType(package_name)
        pkg.__path__ = [str(MODULE)]
        monkeypatch.setitem(sys.modules, package_name, pkg)
    spec = importlib.util.spec_from_file_location(
        f"{package_name}.{name}", MODULE / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, loaded)
    spec.loader.exec_module(loaded)
    return loaded


# ---------------------------------------------------------------------------
# IP07.B1: Pre-bound runner invocation & zero TypeError retry (M5-R01 / M5-T04)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("arity", [2, 3])
@pytest.mark.parametrize(
    "entrypoint",
    [
        "invoke_native_process",
        "execution_run_command",
        "workflow_invoke",
        "hygiene_tool",
    ],
)
def test_b1_runner_internal_typeerror_never_retries(tmp_path, arity, entrypoint):
    calls: list[tuple] = []

    if arity == 2:

        def boom_runner(argv, root):
            calls.append((tuple(argv), root))
            raise TypeError("runner internal boom")

    else:

        def boom_runner(argv, root, data):
            calls.append((tuple(argv), root, data))
            raise TypeError("runner internal boom")

    with pytest.raises(TypeError, match="runner internal boom"):
        if entrypoint == "invoke_native_process":
            execution.invoke_native_process(
                ["fake-tool", "--check"], tmp_path, runner=boom_runner
            )
        elif entrypoint == "execution_run_command":
            execution._run_command(
                ["fake-tool", "--check"], tmp_path, runner=boom_runner
            )
        elif entrypoint == "workflow_invoke":
            workflow_analysis._invoke(boom_runner, ["fake-tool", "--check"], tmp_path)
        else:
            hygiene._tool(
                "vulture",
                ["fake-tool", "src"],
                tmp_path,
                boom_runner,
                failure_reason="vulture_failed",
            )

    assert len(calls) == 1


def test_b1_real_spawn_failure_vs_real_process_exit_127_host(tmp_path):
    missing_exe = str(tmp_path / "definitely-missing-eci-binary-9999")
    real_exit_127 = [
        sys.executable,
        "-c",
        "import sys; sys.stderr.write('real127'); raise SystemExit(127)",
    ]
    real_exit_126 = [sys.executable, "-c", "raise SystemExit(126)"]

    # 1) Host prerequisite_action: spawn failure -> not_executed / exit_code=None; real 127 -> failed / 127
    missing_prereq = execution.run_prerequisite_action(
        "missing_tool",
        {"type": "command", "argv": [missing_exe, "--version"]},
        root=tmp_path,
    )
    assert missing_prereq["status"] == "not_executed"
    assert missing_prereq["execution_started"] is False
    assert missing_prereq["exit_code"] is None
    assert missing_prereq["reason"] == "executable_missing"

    exit127_prereq = execution.run_prerequisite_action(
        "real_127",
        {"type": "command", "argv": real_exit_127},
        root=tmp_path,
    )
    assert exit127_prereq["status"] == "failed"
    assert exit127_prereq["execution_started"] is True
    assert exit127_prereq["exit_code"] == 127
    assert exit127_prereq["reason"] == "prerequisite_command_failed"
    assert "real127" in exit127_prereq["stderr"]

    exit126_prereq = execution.run_prerequisite_action(
        "real_126",
        {"type": "command", "argv": real_exit_126},
        root=tmp_path,
    )
    assert exit126_prereq["status"] == "failed"
    assert exit126_prereq["execution_started"] is True
    assert exit126_prereq["exit_code"] == 126

    # 2) hygiene._tool with real hygiene._run: spawn failure -> not_executed / exit_code=None
    missing_hygiene = hygiene._tool(
        "vulture",
        [missing_exe, "src"],
        tmp_path,
        hygiene._run,
        failure_reason="vulture_failed",
    )
    assert missing_hygiene["status"] == "not_executed"
    assert missing_hygiene["execution_started"] is False
    assert missing_hygiene["exit_code"] is None
    assert missing_hygiene["reason"] == "executable_missing"
    assert missing_hygiene["launch_status"] == "spawn_failed"

    exit127_hygiene = hygiene._tool(
        "vulture",
        real_exit_127,
        tmp_path,
        hygiene._run,
        failure_reason="vulture_failed",
    )
    assert exit127_hygiene["status"] == "failed"
    assert exit127_hygiene["exit_code"] == 127
    assert exit127_hygiene["reason"] == "tool_unavailable"

    # 3) workflow_analysis.default_run attaches honest LaunchOutcome
    wf_missing = workflow_analysis.default_run([missing_exe], tmp_path)
    wf_missing_launch = getattr(wf_missing, "launch_outcome", None)
    assert isinstance(wf_missing_launch, evidence_process.LaunchOutcome)
    assert wf_missing_launch.started is False
    assert wf_missing_launch.process_exit is None
    assert wf_missing_launch.spawn_error == "executable_missing"

    wf_real127 = workflow_analysis.default_run(real_exit_127, tmp_path)
    wf_real127_launch = getattr(wf_real127, "launch_outcome", None)
    assert isinstance(wf_real127_launch, evidence_process.LaunchOutcome)
    assert wf_real127_launch.started is True
    assert wf_real127_launch.process_exit == 127
    assert wf_real127_launch.spawn_error is None


def test_b1_dagger_exec_capture_script_distinguishes_spawn_failure_from_real_exit_127(
    monkeypatch, tmp_path
):
    main_mod = _load_dagger_module(monkeypatch, "main", package_name="stage03_b1_main")
    prereq_mod = _load_dagger_module(
        monkeypatch, "native_prerequisite", package_name="stage03_b1_main"
    )
    script = main_mod._EXEC_CAPTURE_SCRIPT

    missing_exe = str(tmp_path / "no-such-container-bin-9999")
    proc_missing = subprocess.run(
        [sys.executable, "-I", "-c", script, missing_exe],
        capture_output=True,
        text=True,
        check=True,
    )
    missing_payload = json.loads(proc_missing.stdout)
    assert missing_payload["execution_started"] is False
    assert missing_payload["process_exit"] is None
    assert missing_payload["spawn_error"] == "executable_missing"

    proc_127 = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            script,
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('ok127'); raise SystemExit(127)",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    real127_payload = json.loads(proc_127.stdout)
    assert real127_payload["execution_started"] is True
    assert real127_payload["process_exit"] == 127
    assert real127_payload["exit_code"] == 127
    assert real127_payload["spawn_error"] is None

    spec = {
        "type": "dagger_command",
        "argv": [missing_exe],
        "image": "example.invalid/python@sha256:" + "b" * 64,
        "platform": "linux/amd64",
        "cache": "source",
    }

    class _FakeDir:
        async def sync(self):
            return self

        async def id(self):
            return "dir-id"

        async def digest(self):
            return "sha256:" + "c" * 64

    class _FakeContainer:
        def from_(self, _img):
            return self

        async def image_ref(self):
            return spec["image"]

        def with_mounted_directory(self, *_a, **_kw):
            return self

        def with_workdir(self, *_a):
            return self

        def with_env_variable(self, *_a):
            return self

        def with_exec(self, *_a):
            return self

        def directory(self, _path):
            return _FakeDir()

    class _FakeClient:
        def container(self, **_kw):
            return _FakeContainer()

    async def _run_case(payload_raw):
        async def _capture(_container, _argv, *, with_container=False):
            outcome = {
                "exit_code": payload_raw["exit_code"],
                "process_exit": payload_raw["process_exit"],
                "execution_started": payload_raw["execution_started"],
                "spawn_error": payload_raw["spawn_error"],
                "process_started_at": payload_raw["process_started_at"],
                "process_finished_at": payload_raw["process_finished_at"],
                "stdout": "",
                "stderr": "witness",
            }
            return (outcome, _FakeContainer()) if with_container else outcome

        return await prereq_mod.run(
            _FakeClient(), _FakeDir(), "gen", spec, capture=_capture
        )

    missing_entry, _ = asyncio.run(_run_case(missing_payload))
    assert missing_entry["status"] == "not_executed"
    assert missing_entry["execution_started"] is False
    assert missing_entry["exit_code"] is None
    assert missing_entry["reason"] == "executable_missing"

    real127_entry, _ = asyncio.run(_run_case(real127_payload))
    assert real127_entry["status"] == "failed"
    assert real127_entry["execution_started"] is True
    assert real127_entry["exit_code"] == 127
    assert real127_entry["reason"] == "prerequisite_command_failed"


def test_b1_native_producer_implementation_tracks_evidence_report_source(
    monkeypatch, tmp_path
):
    before_ref, before_hashes = native_producer.implementation(
        "engineering-ci/test/b1", {}
    )
    assert "engineering_ci/evidence/report.py" in before_hashes
    original_src = Path(evidence_report.__file__).read_bytes()
    assert (
        before_hashes["engineering_ci/evidence/report.py"]
        == hashlib.sha256(original_src).hexdigest()
    )

    mutated = tmp_path / "report.py"
    mutated.write_bytes(original_src + b"\n# b1 implementation witness\n")
    monkeypatch.setattr(evidence_report, "__file__", str(mutated))
    after_ref, after_hashes = native_producer.implementation(
        "engineering-ci/test/b1", {}
    )
    assert after_ref["implementation_sha256"] != before_ref["implementation_sha256"]
    assert (
        after_hashes["engineering_ci/evidence/report.py"]
        != before_hashes["engineering_ci/evidence/report.py"]
    )


# ---------------------------------------------------------------------------
# E17: Dagger prerequisite capture vs delivery failure separation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fail_stage", ["source_digest", "sync", "id", "digest"])
@pytest.mark.parametrize("native_exit", [0, 23, 127])
def test_e17_native_prerequisite_preserves_native_facts_on_post_capture_failure(
    monkeypatch, fail_stage, native_exit
):
    prereq_mod = _load_dagger_module(
        monkeypatch, "native_prerequisite", package_name="stage03_e17_unit"
    )
    spec = {
        "type": "dagger_command",
        "argv": ["python", "gen.py", "{artifact_dir}"],
        "image": "example.invalid/python@sha256:" + "d" * 64,
        "platform": "linux/amd64",
        "cache": "source",
    }

    class _SourceDir:
        async def digest(self):
            if fail_stage == "source_digest":
                raise RuntimeError("source digest boom")
            return "sha256:" + "1" * 64

    class _OutputDir:
        async def sync(self):
            if fail_stage == "sync":
                raise RuntimeError("sync boom")
            return self

        async def id(self):
            if fail_stage == "id":
                raise RuntimeError("id boom")
            return "output-dir-id"

        async def digest(self):
            if fail_stage == "digest":
                raise RuntimeError("digest boom")
            return "sha256:" + "2" * 64

    class _Container:
        def from_(self, _img):
            return self

        async def image_ref(self):
            return spec["image"]

        def with_mounted_directory(self, *_a, **_kw):
            return self

        def with_workdir(self, *_a):
            return self

        def with_env_variable(self, *_a):
            return self

        def with_exec(self, *_a):
            return self

        def directory(self, _path):
            return _OutputDir()

    class _Client:
        def container(self, **_kw):
            return _Container()

    async def _capture(_container, _argv, *, with_container=False):
        outcome = {
            "exit_code": native_exit,
            "process_exit": native_exit,
            "execution_started": True,
            "spawn_error": None,
            "process_started_at": "2026-12-22T10:00:00+00:00",
            "process_finished_at": "2026-12-22T10:00:01+00:00",
            "stdout": "captured stdout witness",
            "stderr": "captured stderr witness",
        }
        return (outcome, _Container()) if with_container else outcome

    entry, outputs = asyncio.run(
        prereq_mod.run(_Client(), _SourceDir(), "gen", spec, capture=_capture)
    )

    assert entry["exit_code"] == native_exit
    assert entry["execution_started"] is True
    assert entry["status"] == ("passed" if native_exit == 0 else "failed")
    assert entry["reason"] == (
        None if native_exit == 0 else "prerequisite_command_failed"
    )
    assert entry["stdout"] == "captured stdout witness"
    assert entry["stderr"] == "captured stderr witness"
    assert entry["observation"]["process_started_at"] == "2026-12-22T10:00:00+00:00"
    assert entry["observation"]["process_finished_at"] == "2026-12-22T10:00:01+00:00"

    if fail_stage == "source_digest":
        assert outputs is not None
        assert entry["observation"]["source_directory_digest"] is None
        assert (
            entry["observation"]["source_directory_digest_error"]["diagnostic"]
            == "source digest boom"
        )
        assert entry["artifact_ref"]["directory_id"] == "output-dir-id"
        assert "artifact_delivery" not in entry
    else:
        assert outputs is None
        assert entry["artifact_delivery"]["status"] == "failed"
        assert entry["artifact_delivery"]["stage"] == fail_stage
        assert (
            entry["artifact_delivery"]["reason"]
            == f"prerequisite_artifact_{fail_stage}_failed"
        )
        assert entry["artifact_delivery"]["diagnostic"] == f"{fail_stage} boom"
        assert entry["artifact_ref"]["status"] == "unavailable"
        if fail_stage == "digest":
            assert entry["artifact_ref"]["directory_id"] == "output-dir-id"


@pytest.mark.parametrize("failure_mode", ["sync", "export"])
@pytest.mark.parametrize("native_exit", [0, 23])
def test_e17_dagger_dag_delivery_failure_blocks_only_data_consumer_and_keeps_siblings(
    monkeypatch, tmp_path, failure_mode, native_exit
):
    from test_plan_result import MemoryDirectory, MemoryFile

    monkeypatch.chdir(tmp_path)
    stub = types.ModuleType("dagger")
    stub.Directory = MemoryDirectory
    stub.File = MemoryFile
    stub.Container = object
    stub.Platform = str
    stub.field = dataclasses.field
    stub.function = lambda fn: fn
    stub.object_type = dataclasses.dataclass
    stub.ReturnType = types.SimpleNamespace(ANY=object())
    stub.dag = types.SimpleNamespace(directory=MemoryDirectory)
    monkeypatch.setitem(sys.modules, "dagger", stub)

    pkg_name = f"stage03_e17_dag_{failure_mode}_{native_exit}"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(MODULE)]
    monkeypatch.setitem(sys.modules, pkg_name, pkg)
    for mod_name in ("plan_result", "plan_execution"):
        spec = importlib.util.spec_from_file_location(
            f"{pkg_name}.{mod_name}", MODULE / f"{mod_name}.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, mod)
        spec.loader.exec_module(mod)
    collector = sys.modules[f"{pkg_name}.plan_execution"]

    action = {
        "type": "dagger_command",
        "argv": ["python", "build.py"],
        "image": "example.invalid/python@sha256:" + "e" * 64,
        "platform": "linux/amd64",
        "cache": "source",
    }
    edge = {
        "producer_ref": {"kind": "prerequisite_action", "name": "gen"},
        "consumer_ref": {"kind": "tests"},
        "dependency_kind": "data",
        "requires_pass": True,
        "output_ref": {"kind": "file", "path": "generated/out.bin"},
        "source_binding_ref": "git",
        "declaration_ref": {
            "path": "ci-selection.toml",
            "sha256": "a" * 64,
            "section": "prerequisite_actions.gen",
        },
        "execution_phase": "pre_execution",
        "resolution": "resolved",
        "unresolved_reason": None,
    }
    plan = {
        "kind": plan_contract.PLAN_KIND,
        "schema_version": 2,
        "generator": {"config_sha256": "a" * 64},
        "git": {"snapshot": "worktree"},
        "selection": {
            "tests": ["tests.test_consumer"],
            "framework": "unittest",
            "prerequisites": ["gen"],
        },
        "check_scope": [{"name": "weaver_registry", "status": "selected"}],
        "prerequisite_actions": {"gen": action},
        "dependency_contract": {
            "schema_version": 2,
            "required_semantics": ["data_dependency"],
            "edges": [edge],
        },
    }

    class _FailingExportDirectory(MemoryDirectory):
        async def export(self, directory):
            raise RuntimeError("export disk full")

    class _NativeStub:
        prereq_calls = 0
        weaver_calls = 0

        async def _run_dagger_prerequisite(self, source, name, spec_arg):
            self.prereq_calls += 1
            base_entry = {
                "name": name,
                "type": "dagger_command",
                "status": "passed" if native_exit == 0 else "failed",
                "reason": None if native_exit == 0 else "prerequisite_command_failed",
                "execution_started": True,
                "exit_code": native_exit,
                "argv": list(spec_arg["argv"]),
                "stdout": "native prereq stdout",
                "stderr": "native prereq stderr",
                "execution_context": "dagger_export",
                "execution_location": "dagger_container",
                "result_origin": "dagger",
                "observation": {
                    "process_started_at": "2026-12-22T10:00:00+00:00",
                    "process_finished_at": "2026-12-22T10:00:02+00:00",
                },
            }
            if failure_mode == "sync":
                base_entry["artifact_delivery"] = {
                    "status": "failed",
                    "stage": "sync",
                    "reason": "prerequisite_artifact_sync_failed",
                    "error_type": "RuntimeError",
                    "diagnostic": "sync transport failed",
                }
                base_entry["artifact_ref"] = {
                    "status": "unavailable",
                    **base_entry["artifact_delivery"],
                }
                return base_entry, None
            base_entry["artifact_ref"] = {
                "directory_id": "synced-dir-id",
                "digest": "sha256:" + "f" * 64,
            }
            return base_entry, _FailingExportDirectory({"generated/out.bin": b"ok"})

        def _uv_container(self, *_args):
            pytest.fail("DATA consumer tests must not launch when delivery failed")

        async def weaver_artifacts(self, *_args):
            self.weaver_calls += 1
            return MemoryDirectory(
                {
                    "report.json": json.dumps(
                        {"name": "weaver_registry", "status": "passed", "exit_code": 0}
                    )
                }
            )

    native = _NativeStub()
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(plan)),
            MemoryDirectory({"ci-selection.toml": "# clean\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    raw_report = asyncio.run(saved.report())
    raw_exit = asyncio.run(saved.artifacts.file("exit-code.txt").contents())
    report = json.loads(raw_report)

    # 1) Native prerequisite facts stay intact even though delivery failed.
    assert native.prereq_calls == 1
    prereq = report["prerequisites"][0]
    assert prereq["exit_code"] == native_exit
    assert prereq["status"] == ("passed" if native_exit == 0 else "failed")
    assert prereq["stdout"] == "native prereq stdout"
    assert prereq["stderr"] == "native prereq stderr"
    assert prereq["artifact_delivery"]["status"] == "failed"
    assert prereq["artifact_delivery"]["stage"] == failure_mode
    assert (
        prereq["artifact_delivery"]["reason"]
        == f"prerequisite_artifact_{failure_mode}_failed"
    )

    # 2) Dependent DATA consumer is blocked; independent sibling still runs.
    assert native.weaver_calls == 1
    assert report["checks"][0]["name"] == "weaver_registry"
    assert report["checks"][0]["status"] == "passed"
    assert report["tests"]["status"] == "not_executed"
    assert report["artifact_delivery"]["status"] == "blocked"
    if native_exit == 0:
        assert (
            report["tests"]["reason"] == f"prerequisite_artifact_{failure_mode}_failed"
        )
        assert report["status"] == "blocked"
        assert report["exit_code"] == 5
        assert report["source_handoff"]["generated_outputs_delivered"] is False
    else:
        assert report["tests"]["reason"] == "pre_execution_prerequisite_failed"
        assert report["status"] == "failed"
        assert report["exit_code"] == native_exit
        assert report["reason"] == "prerequisites_failed"

    # 3) Outer enforce fails closed while preserving immutable artifacts and independent reader facts.
    with pytest.raises(RuntimeError):
        asyncio.run(saved.enforce())
    assert asyncio.run(saved.report()) == raw_report

    view = evidence_report.read_execution_report(raw_report, raw_exit_code=raw_exit)
    assert view.passed is False
    assert view.exit_code_consistent is True
    assert view.authority_claim == "unverified_report_only"
    assert len(view.facts.prerequisite_delivery_failures) == 1
    assert view.facts.prerequisite_delivery_failures[0]["stage"] == failure_mode


# ---------------------------------------------------------------------------
# IP07.B3: Shared pure report reducer & §14.4 Host/Dagger compatibility matrix
# ---------------------------------------------------------------------------


def _valid_check(name: str, status: str, **extra) -> dict:
    return {
        "name": name,
        "status": status,
        "check_contract": {
            "kind": check_contract.CHECK_CONTRACT_KIND,
            "schema_version": check_contract.CONTRACT_VERSION,
            "status": "valid",
        },
        **extra,
    }


@pytest.mark.parametrize(
    ("report_payload", "host_expected", "dagger_expected"),
    [
        pytest.param(
            {
                "targets": ["tests.ok"],
                "tests": {"status": "passed", "exit_code": 0},
                "checks": [_valid_check("docs", "passed", exit_code=0)],
                "prerequisites": [],
            },
            ("passed", 0, None),
            ("passed", 0, None),
            id="row1-valid-pass",
        ),
        pytest.param(
            {
                "targets": [],
                "tests": {"status": "not_executed", "exit_code": 3},
                "checks": [_valid_check("docs", "failed", exit_code=2)],
                "prerequisites": [],
            },
            ("failed", 1, "checks_failed"),
            ("failed", 2, "checks_failed"),
            id="row2-check-failed-exit-2",
        ),
        pytest.param(
            {
                "targets": [],
                "tests": {"status": "not_executed", "exit_code": 3},
                "checks": [_valid_check("vulture", "advisory", exit_code=7)],
                "prerequisites": [],
            },
            ("passed", 0, None),
            ("passed", 0, None),
            id="row3-advisory-exit-7",
        ),
        pytest.param(
            {
                "targets": [],
                "tests": {"status": "not_executed", "exit_code": 3},
                "checks": [
                    _valid_check(
                        "docs",
                        "passed",
                        exit_code=0,
                        native_satisfaction={"status": "unsatisfied"},
                    )
                ],
                "prerequisites": [],
                "artifact_delivery": {
                    "status": "blocked",
                    "reason": "data_artifact_conflict",
                    "consumers": [],
                },
            },
            ("blocked", 5, "data_artifact_conflict"),
            ("blocked", 5, "native_satisfaction_incomplete"),
            id="row4-delivery-blocked-vs-unsatisfied-native",
        ),
        pytest.param(
            {
                "targets": [],
                "tests": {"status": "not_executed", "exit_code": 3},
                "checks": [
                    _valid_check(
                        "docs",
                        "not_executed",
                        exit_code=7,
                        reason="native_execution_error",
                        blocked_by=[
                            {
                                "producer_ref": {
                                    "kind": "prerequisite_action",
                                    "name": "gen",
                                }
                            }
                        ],
                    )
                ],
                "prerequisites": [],
            },
            ("blocked", 5, "native_execution_error"),
            ("blocked", 5, "native_execution_error"),
            id="row5-probe-exit-7-unexecuted",
        ),
        pytest.param(
            {
                "targets": [],
                "tests": {"status": "not_executed", "exit_code": 3},
                "checks": [_valid_check("docs", "passed", exit_code=0)],
                "prerequisites": [
                    {
                        "name": "gen",
                        "status": "passed",
                        "exit_code": 0,
                        "artifact_delivery": {
                            "status": "failed",
                            "stage": "export",
                            "reason": "prerequisite_artifact_export_failed",
                        },
                    }
                ],
            },
            ("blocked", 5, "prerequisite_artifact_export_failed"),
            ("blocked", 5, "prerequisite_artifact_export_failed"),
            id="e17-prereq-pass-with-delivery-failure",
        ),
        pytest.param(
            {
                "targets": [],
                "tests": {"status": "not_executed", "exit_code": 3},
                "checks": [_valid_check("docs", "passed", exit_code=0)],
                "prerequisites": [
                    {
                        "name": "gen",
                        "status": "failed",
                        "exit_code": 23,
                        "artifact_delivery": {
                            "status": "failed",
                            "stage": "sync",
                            "reason": "prerequisite_artifact_sync_failed",
                        },
                    }
                ],
            },
            ("failed", 1, "prerequisites_failed"),
            ("failed", 23, "prerequisites_failed"),
            id="e17-prereq-fail-23-with-delivery-failure",
        ),
    ],
)
def test_b3_shared_reducer_host_and_dagger_compatibility_matrix(
    report_payload, host_expected, dagger_expected
):
    host_report = copy.deepcopy(report_payload)
    dagger_report = copy.deepcopy(report_payload)
    children_before = json.dumps(
        [
            report_payload["tests"],
            report_payload["checks"],
            report_payload["prerequisites"],
        ],
        sort_keys=True,
    )

    evidence_report.apply_report_projection(host_report, projection="host")
    evidence_report.apply_report_projection(dagger_report, projection="dagger")

    assert (
        host_report["status"],
        host_report["exit_code"],
        host_report["reason"],
    ) == host_expected
    assert (
        dagger_report["status"],
        dagger_report["exit_code"],
        dagger_report["reason"],
    ) == dagger_expected
    for out in (host_report, dagger_report):
        assert (
            json.dumps(
                [out["tests"], out["checks"], out["prerequisites"]], sort_keys=True
            )
            == children_before
        )


# ---------------------------------------------------------------------------
# IP07.B3: Strict independent report/exit reader (M5-T01)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_report", "raw_exit", "expected_error"),
    [
        pytest.param("{not-json", "0\n", "plan_result_invalid", id="malformed-json"),
        pytest.param("[]", "0\n", "plan_result_invalid", id="list-root"),
        pytest.param(
            {
                "kind": "wrong-kind",
                "schema_version": 1,
                "status": "passed",
                "exit_code": 0,
            },
            "0\n",
            "plan_result_invalid",
            id="wrong-kind",
        ),
        pytest.param(
            {
                "kind": evidence_report.REPORT_KIND,
                "schema_version": True,
                "status": "passed",
                "exit_code": 0,
            },
            "0\n",
            "plan_result_invalid",
            id="bool-schema-version",
        ),
        pytest.param(
            {
                "kind": evidence_report.REPORT_KIND,
                "schema_version": 1.0,
                "status": "passed",
                "exit_code": 0,
            },
            "0\n",
            "plan_result_invalid",
            id="float-schema-version",
        ),
        pytest.param(
            {
                "kind": evidence_report.REPORT_KIND,
                "schema_version": 2,
                "status": "passed",
                "exit_code": 0,
            },
            "0\n",
            "plan_result_invalid",
            id="unknown-schema-version",
        ),
        pytest.param(
            {
                "kind": evidence_report.REPORT_KIND,
                "schema_version": 1,
                "status": "passed",
                "exit_code": 0,
            },
            "not-an-int\n",
            "plan_result_exit_invalid",
            id="non-int-exit-file",
        ),
        pytest.param(
            {
                "kind": evidence_report.REPORT_KIND,
                "schema_version": 1,
                "status": "passed",
                "exit_code": 0,
            },
            "1_0\n",
            "plan_result_exit_invalid",
            id="underscore-int-exit-file",
        ),
    ],
)
def test_b3_strict_report_reader_rejects_malformed_wire(
    raw_report, raw_exit, expected_error
):
    with pytest.raises(evidence_report.ReportValidationError) as exc_info:
        evidence_report.read_execution_report(raw_report, raw_exit_code=raw_exit)
    assert exc_info.value.code == expected_error


@pytest.mark.parametrize(
    ("report_exit", "file_exit", "status", "expected_passed", "expected_consistent"),
    [
        pytest.param(0, "0\n", "passed", True, True, id="consistent-pass"),
        pytest.param(0, "1\n", "passed", False, False, id="exit-file-mismatch"),
        pytest.param(True, "0\n", "passed", False, False, id="bool-report-exit"),
        pytest.param("0", "0\n", "passed", False, False, id="str-report-exit"),
        pytest.param(None, "0\n", "passed", False, False, id="none-report-exit"),
        pytest.param(2, "2\n", "failed", False, True, id="consistent-fail"),
    ],
)
def test_b3_strict_report_reader_exit_consistency_and_contradiction(
    report_exit, file_exit, status, expected_passed, expected_consistent
):
    payload = {
        "kind": evidence_report.REPORT_KIND,
        "schema_version": 1,
        "status": status,
        "exit_code": report_exit,
        "tests": {"status": "not_executed"},
        "checks": [],
        "prerequisites": [],
    }
    view = evidence_report.read_execution_report(payload, raw_exit_code=file_exit)
    assert view.passed is expected_passed
    assert view.exit_code_consistent is expected_consistent
    assert view.authority_claim == "unverified_report_only"
    if type(report_exit) is not int:
        assert view.exit_code is None

    contradictory = {
        "kind": evidence_report.REPORT_KIND,
        "schema_version": 1,
        "status": "passed",
        "exit_code": 0,
        "tests": {"status": "not_executed"},
        "checks": [_valid_check("docs", "failed", exit_code=2)],
        "prerequisites": [],
    }
    contradict_view = evidence_report.read_execution_report(
        contradictory, raw_exit_code="0\n"
    )
    assert contradict_view.facts_contradict_passed is True
    assert len(contradict_view.facts.failed_checks) == 1


# ---------------------------------------------------------------------------
# Host M5-R06: target_test_gate blocks tests without dropping independent checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("selection_patch", "expected_reason"),
    [
        pytest.param(
            {
                "requires_tach_check": True,
                "tach_graph_validation": {"status": "not_executed"},
            },
            "tach_graph_unvalidated",
            id="tach-gate",
        ),
        pytest.param(
            {"coverage_required": True},
            "coverage_evidence_required",
            id="coverage-gate",
        ),
    ],
)
def test_b3_host_target_test_gate_preserves_independent_checks(
    tmp_path, selection_patch, expected_reason
):
    repo_path, base = init_selection_app(
        tmp_path,
        SELECTION_FIXTURE,
        email="stage03@example.invalid",
        name="Stage03 Test",
    )
    (repo_path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    plan = {
        "kind": plan_contract.PLAN_KIND,
        "schema_version": 1,
        "generator": {"config_sha256": "a" * 64},
        "git": {
            "base_ref": base,
            "head_ref": "HEAD",
            "base_commit": base,
            "head_commit": base,
            "snapshot": "worktree",
            "execution_tree": None,
            "changed_paths": ["src/pkg/sub.py"],
        },
        "selection": {
            "tests": ["tests.test_pkg"],
            "framework": "unittest",
            "prerequisites": [],
            **selection_patch,
        },
        "check_scope": [
            {"name": "whitespace", "status": "selected", "inputs": ["src/pkg/sub.py"]}
        ],
    }
    report = execution.execute(
        plan,
        root=repo_path,
        hygiene_config=repo_path / "ci-hygiene.toml",
    )
    assert report["status"] == "blocked"
    assert report["exit_code"] == 5
    assert report["reason"] == expected_reason
    assert report["tests"]["status"] == "not_executed"
    assert report["tests"]["reason"] == expected_reason
    assert [(c["name"], c["status"]) for c in report["checks"]] == [
        ("whitespace", "passed")
    ]


# ---------------------------------------------------------------------------
# Review follow-up regressions (B1-git-launch, B1-runner-arity,
# B1-stdin-bytes, B3-strict-wire, B3-first-failure)
# ---------------------------------------------------------------------------


def test_b1_git_launch_distinguishes_missing_refused_and_real_nonzero(
    tmp_path, monkeypatch
):
    from engineering_ci import selection

    repo_path, base = init_selection_app(
        tmp_path,
        SELECTION_FIXTURE,
        email="stage03@example.invalid",
        name="Stage03 Test",
    )
    (repo_path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    changes = selection.ChangeSet(
        root=repo_path,
        base_ref="origin/main",
        head_ref="HEAD",
        base_commit=base,
        head_commit=base,
        tree="0" * 40,
        paths=("src/pkg/sub.py",),
        worktree_dirty=True,
        complete=True,
        snapshot="worktree",
    )
    cfg = hygiene._parse_config_bytes(
        b'schema_version = 1\nchecks = ["whitespace", "forwarding"]\n'
    )

    # 1. Missing executable (FileNotFoundError -> spawn_failed, exit_code=None)
    monkeypatch.setenv("PATH", "")
    missing_report = hygiene.run(changes, cfg, root=repo_path)
    assert missing_report["inventory"]["exit_code"] is None
    assert missing_report["inventory"]["execution_started"] is False
    assert missing_report["inventory"]["spawn_error"] == "executable_missing"
    by_name = {item["name"]: item for item in missing_report["checks"]}
    assert by_name["whitespace"]["status"] == "not_executed"
    assert by_name["whitespace"]["exit_code"] is None
    assert by_name["whitespace"]["execution_started"] is False
    assert by_name["whitespace"]["reason"] == "executable_missing"
    assert by_name["forwarding"]["status"] == "not_executed"
    assert by_name["forwarding"]["execution_started"] is False
    assert by_name["forwarding"]["reason"] == "executable_missing"
    assert by_name["forwarding"]["observation"]["probes"][0]["exit_code"] is None
    assert (
        by_name["forwarding"]["observation"]["probes"][0]["spawn_error"]
        == "executable_missing"
    )

    # 2. Spawn refusal (PermissionError -> spawn_failed, exit_code=None)
    def refused_run(argv, root, data=None):
        def _deny(*_a, **_kw):
            raise PermissionError("access denied")

        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "run", _deny)
            return hygiene._run(argv, root, data)

    refused_report = hygiene.run(changes, cfg, root=repo_path, runner=refused_run)
    assert refused_report["inventory"]["exit_code"] is None
    assert refused_report["inventory"]["spawn_error"] == "command_spawn_failed"
    by_refused = {item["name"]: item for item in refused_report["checks"]}
    assert by_refused["whitespace"]["status"] == "not_executed"
    assert by_refused["whitespace"]["exit_code"] is None
    assert by_refused["whitespace"]["reason"] == "command_spawn_failed"
    assert by_refused["forwarding"]["status"] == "not_executed"
    assert by_refused["forwarding"]["reason"] == "command_spawn_failed"
    assert by_refused["forwarding"]["observation"]["probes"][0]["exit_code"] is None

    # 3. Actual started process returning exit 127 stays a real native exit 127.
    def real_exit_127_runner(argv, root, data=None):
        return subprocess.CompletedProcess(list(argv), 127, "", "real native 127")

    real_report = hygiene.run(changes, cfg, root=repo_path, runner=real_exit_127_runner)
    assert real_report["inventory"]["exit_code"] == 127
    by_real = {item["name"]: item for item in real_report["checks"]}
    assert by_real["whitespace"]["status"] == "failed"
    assert by_real["whitespace"]["exit_code"] == 127
    assert by_real["whitespace"]["reason"] == "git_diff_failed"
    assert by_real["forwarding"]["observation"]["probes"][0]["exit_code"] == 127


def test_b1_forwarding_single_subcommand_spawn_failure_never_misclassifies_valid_base(
    tmp_path, monkeypatch
):
    from engineering_ci import selection

    repo_path, base = init_selection_app(
        tmp_path,
        SELECTION_FIXTURE,
        email="stage03@example.invalid",
        name="Stage03 Test",
    )
    (repo_path / "src/pkg/sub.py").write_text("VALUE = 2\n", encoding="utf-8")
    tree_oid = subprocess.run(
        ["git", "rev-parse", f"{base}^{{tree}}"],
        cwd=repo_path,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()
    changes = selection.ChangeSet(
        root=repo_path,
        base_ref="origin/main",
        head_ref="HEAD",
        base_commit=base,
        head_commit=base,
        tree=tree_oid,
        paths=("src/pkg/sub.py",),
        worktree_dirty=True,
        complete=True,
        snapshot="worktree",
    )
    cfg = hygiene._parse_config_bytes(b'schema_version = 1\nchecks = ["forwarding"]\n')

    # 1. Control: valid commit baseline with all Git commands available passes.
    ok_report = hygiene.run(changes, cfg, root=repo_path)
    assert ok_report["checks"][0]["status"] == "passed"

    # 2. Real non-commit object (tree OID) when Git executes normally fails with base_not_commit.
    non_commit_changes = selection.ChangeSet(
        root=repo_path,
        base_ref="origin/main",
        head_ref="HEAD",
        base_commit=tree_oid,
        head_commit=base,
        tree=tree_oid,
        paths=("src/pkg/sub.py",),
        worktree_dirty=True,
        complete=True,
        snapshot="worktree",
    )
    non_commit_report = hygiene.run(non_commit_changes, cfg, root=repo_path)
    assert non_commit_report["checks"][0]["status"] == "failed"
    assert non_commit_report["checks"][0]["reason"] == "base_not_commit"

    # 3. Any single subsequent Git subcommand failing to spawn returns not_executed/executable_missing
    #    and never falls through into fallback probes or misclassifies the baseline.
    subcommand_matchers = [
        (
            "is-inside-work-tree",
            lambda argv: "rev-parse" in argv and "--is-inside-work-tree" in argv,
        ),
        (
            "peel-commit",
            lambda argv: (
                "rev-parse" in argv and any(arg.endswith("^{commit}") for arg in argv)
            ),
        ),
        (
            "peel-tree",
            lambda argv: (
                "rev-parse" in argv and any(arg.endswith("^{tree}") for arg in argv)
            ),
        ),
        (
            "ls-tree",
            lambda argv: "ls-tree" in argv,
        ),
        (
            "ls-files-stage",
            lambda argv: "ls-files" in argv and "--stage" in argv,
        ),
        (
            "cat-file-e",
            lambda argv: "cat-file" in argv and "-e" in argv,
        ),
        (
            "cat-file-p",
            lambda argv: "cat-file" in argv and "-p" in argv,
        ),
    ]
    for label, matcher in subcommand_matchers:

        def _single_missing_runner(argv, root, data=None, _matcher=matcher):
            if _matcher(list(argv)):

                def _raise_missing(*_a, **_kw):
                    raise FileNotFoundError("git not found")

                with monkeypatch.context() as patch:
                    patch.setattr(subprocess, "run", _raise_missing)
                    return hygiene._run(argv, root, data)
            return hygiene._run(argv, root, data)

        rep = hygiene.run(changes, cfg, root=repo_path, runner=_single_missing_runner)
        chk = rep["checks"][0]
        assert chk["status"] == "not_executed", label
        assert chk["exit_code"] is None, label
        assert chk["execution_started"] is False, label
        assert chk["reason"] == "executable_missing", label
        assert chk["launch_status"] == "spawn_failed", label
        last_probe = chk["observation"]["probes"][-1]
        assert last_probe["exit_code"] is None, label
        assert last_probe["launch_status"] == "spawn_failed", label
        assert last_probe["spawn_error"] == "executable_missing", label
        if label == "peel-commit":
            # Must not fall through to fallback `cat-file -e` after spawn refusal.
            assert not any(
                "cat-file" in p["argv"] for p in chk["observation"]["probes"]
            )

    # 4. Real started Git subcommand returning exit 127 stays failed (never not_executed).
    for label, matcher, expected_reason in (
        (
            "peel-commit-127",
            lambda argv: (
                "rev-parse" in argv and any(arg.endswith("^{commit}") for arg in argv)
            ),
            "base_not_commit",
        ),
        (
            "ls-files-stage-127",
            lambda argv: "ls-files" in argv and "--stage" in argv,
            "forwarding_index_listing_unavailable",
        ),
        (
            "cat-file-p-127",
            lambda argv: "cat-file" in argv and "-p" in argv,
            "base_content_unavailable",
        ),
    ):

        def _single_exit127_runner(argv, root, data=None, _matcher=matcher):
            if _matcher(list(argv)):
                return subprocess.CompletedProcess(
                    list(argv), 127, "", "real native exit 127"
                )
            return hygiene._run(argv, root, data)

        rep127 = hygiene.run(
            changes, cfg, root=repo_path, runner=_single_exit127_runner
        )
        chk127 = rep127["checks"][0]
        assert chk127["status"] == "failed", label
        assert chk127["reason"] == expected_reason, label
        assert any(p["exit_code"] == 127 for p in chk127["observation"]["probes"]), (
            label
        )


def test_b1_runner_arity_binds_required_three_arg_varargs_without_retry(tmp_path):
    calls: list[tuple] = []

    def varargs_three_runner(argv, root, data, *extra):
        calls.append((tuple(argv), root, data, extra))
        return subprocess.CompletedProcess(list(argv), 0, "ok", "")

    assert evidence_process.resolve_runner_arity(varargs_three_runner) == 3
    res = workflow_analysis._invoke(varargs_three_runner, ["tool", "--flag"], tmp_path)
    assert res.returncode == 0
    assert calls == [(("tool", "--flag"), tmp_path, None, ())]

    boom_calls: list[int] = []

    def boom_varargs_three(argv, root, data, *extra):
        boom_calls.append(1)
        raise TypeError("internal failure in 3-arg varargs runner")

    with pytest.raises(TypeError, match="internal failure in 3-arg varargs runner"):
        workflow_analysis._invoke(boom_varargs_three, ["tool"], tmp_path)
    assert boom_calls == [1]


def test_b1_stdin_bytes_and_text_combinations(tmp_path):
    reader_script = (
        "import sys; raw = sys.stdin.buffer.read(); "
        "sys.stdout.write(f'len={len(raw)}:{raw.decode(\"utf-8\")}\\n')"
    )
    cmd = [sys.executable, "-c", reader_script]

    # 1. bytes stdin + default text output (binary_output=False) completes without hang/TypeError.
    bytes_text = evidence_process.invoke_native_process(
        cmd, tmp_path, data=b"hello", binary_output=False
    )
    assert bytes_text.started is True
    assert bytes_text.process_exit == 0
    assert bytes_text.stdout == "len=5:hello\n"
    assert bytes_text.raw_stdout is None

    # 2. str stdin + text output.
    str_text = evidence_process.invoke_native_process(
        cmd, tmp_path, data="hello", binary_output=False
    )
    assert str_text.started is True
    assert str_text.process_exit == 0
    assert str_text.stdout == "len=5:hello\n"

    # 3. bytes stdin + binary output.
    bytes_bin = evidence_process.invoke_native_process(
        cmd, tmp_path, data=b"hello", binary_output=True
    )
    assert bytes_bin.started is True
    assert bytes_bin.process_exit == 0
    assert bytes_bin.raw_stdout is not None
    assert b"len=5:hello" in bytes_bin.raw_stdout

    # 4. Unsupported stdin payload type fails before process launch.
    with pytest.raises(TypeError, match="stdin data must be str, bytes, or None"):
        evidence_process.invoke_native_process(
            cmd,
            tmp_path,
            data=12345,  # type: ignore[arg-type]
        )


def test_b3_strict_wire_rejects_duplicate_keys_and_contradictory_passed_in_enforce(
    monkeypatch, tmp_path
):
    from test_plan_result import MemoryDirectory, MemoryFile

    monkeypatch.chdir(tmp_path)
    stub = types.ModuleType("dagger")
    stub.Directory = MemoryDirectory
    stub.File = MemoryFile
    stub.Container = object
    stub.Platform = str
    stub.field = dataclasses.field
    stub.function = lambda fn: fn
    stub.object_type = dataclasses.dataclass
    stub.dag = types.SimpleNamespace(directory=MemoryDirectory)
    monkeypatch.setitem(sys.modules, "dagger", stub)
    plan_result_mod = _load_dagger_module(
        monkeypatch, "plan_result", package_name="stage03_b3_strict_wire"
    )

    # 1. Duplicate JSON key on root exit_code is rejected by both reader and enforce().
    dup_json = (
        '{"kind": "engineering-ci-execution-report", "schema_version": 1, '
        '"status": "passed", "exit_code": 23, "exit_code": 0, '
        '"tests": {"status": "not_executed"}, "checks": [], "prerequisites": []}'
    )
    with pytest.raises(
        evidence_report.ReportValidationError, match="plan_result_invalid"
    ):
        evidence_report.read_execution_report(dup_json, raw_exit_code="0\n")

    dup_exec = plan_result_mod.PlanExecution(
        MemoryDirectory({"report.json": dup_json, "exit-code.txt": "0\n"})
    )
    with pytest.raises(RuntimeError, match="plan_result_invalid"):
        asyncio.run(dup_exec.enforce())

    # 2. Valid clean passed report passes both reader and enforce().
    clean_payload = {
        "kind": evidence_report.REPORT_KIND,
        "schema_version": 1,
        "status": "passed",
        "exit_code": 0,
        "tests": {"status": "not_executed"},
        "checks": [_valid_check("docs", "passed", exit_code=0)],
        "prerequisites": [],
    }
    clean_view = evidence_report.read_execution_report(
        json.dumps(clean_payload), raw_exit_code="0\n"
    )
    assert clean_view.passed is True
    assert clean_view.facts_contradict_passed is False
    clean_exec = plan_result_mod.PlanExecution(
        MemoryDirectory(
            {"report.json": json.dumps(clean_payload), "exit-code.txt": "0\n"}
        )
    )
    asyncio.run(clean_exec.enforce())

    # 3. Exit-file conflict fails closed.
    conflict_view = evidence_report.read_execution_report(
        json.dumps(clean_payload), raw_exit_code="1\n"
    )
    assert conflict_view.passed is False
    assert conflict_view.exit_code_consistent is False

    # 4. Contradictory child failure or sync delivery failure fails both reader.passed and enforce().
    for label, contradictory_payload in (
        (
            "child-check-failed",
            {
                **clean_payload,
                "checks": [_valid_check("docs", "failed", exit_code=2)],
            },
        ),
        (
            "prereq-sync-failed",
            {
                **clean_payload,
                "prerequisites": [
                    {
                        "name": "gen",
                        "status": "passed",
                        "exit_code": 0,
                        "artifact_delivery": {
                            "status": "failed",
                            "stage": "sync",
                            "reason": "prerequisite_artifact_sync_failed",
                        },
                    }
                ],
            },
        ),
    ):
        view = evidence_report.read_execution_report(
            json.dumps(contradictory_payload), raw_exit_code="0\n"
        )
        assert view.facts_contradict_passed is True, label
        assert view.passed is False, label
        bad_exec = plan_result_mod.PlanExecution(
            MemoryDirectory(
                {
                    "report.json": json.dumps(contradictory_payload),
                    "exit-code.txt": "0\n",
                }
            )
        )
        with pytest.raises(RuntimeError, match="report_facts_contradict_passed"):
            asyncio.run(bad_exec.enforce())


def test_b3_first_failure_position_determines_dagger_exit_projection():
    # First failed check has exit_code=None, second has 23 -> must project 1 (not 23).
    checks_none_then_23 = {
        "targets": [],
        "tests": {"status": "not_executed"},
        "checks": [
            _valid_check("docs", "failed", exit_code=None),
            _valid_check("vulture", "failed", exit_code=23),
        ],
        "prerequisites": [],
    }
    evidence_report.apply_report_projection(checks_none_then_23, projection="dagger")
    assert checks_none_then_23["status"] == "failed"
    assert checks_none_then_23["exit_code"] == 1

    # First failed check has exit_code=7, second has 23 -> projects 7.
    checks_7_then_23 = {
        "targets": [],
        "tests": {"status": "not_executed"},
        "checks": [
            _valid_check("docs", "failed", exit_code=7),
            _valid_check("vulture", "failed", exit_code=23),
        ],
        "prerequisites": [],
    }
    evidence_report.apply_report_projection(checks_7_then_23, projection="dagger")
    assert checks_7_then_23["exit_code"] == 7

    # Same first-failure rule for prerequisites.
    prereqs_none_then_23 = {
        "targets": [],
        "tests": {"status": "not_executed"},
        "checks": [],
        "prerequisites": [
            {"name": "gen1", "status": "failed", "exit_code": None},
            {"name": "gen2", "status": "failed", "exit_code": 23},
        ],
    }
    evidence_report.apply_report_projection(prereqs_none_then_23, projection="dagger")
    assert prereqs_none_then_23["status"] == "failed"
    assert prereqs_none_then_23["exit_code"] == 1

    prereqs_7_then_23 = {
        "targets": [],
        "tests": {"status": "not_executed"},
        "checks": [],
        "prerequisites": [
            {"name": "gen1", "status": "failed", "exit_code": 7},
            {"name": "gen2", "status": "failed", "exit_code": 23},
        ],
    }
    evidence_report.apply_report_projection(prereqs_7_then_23, projection="dagger")
    assert prereqs_7_then_23["exit_code"] == 7


def test_b6_read_execution_report_rejects_malformed_section_and_status_shapes():
    base = {
        "kind": evidence_report.REPORT_KIND,
        "schema_version": 1,
        "status": "passed",
        "exit_code": 0,
        "tests": {"status": "not_executed"},
        "checks": [_valid_check("docs", "passed", exit_code=0)],
        "prerequisites": [{"name": "gen", "status": "passed", "exit_code": 0}],
    }
    valid_view = evidence_report.read_execution_report(
        json.dumps(base), raw_exit_code="0\n"
    )
    assert valid_view.passed is True
    assert valid_view.facts_contradict_passed is False

    # Ordinary failure & nonzero exit controls still flag contradiction cleanly.
    failed_doc = copy.deepcopy(base)
    failed_doc["checks"][0]["status"] = "failed"
    failed_view = evidence_report.read_execution_report(
        json.dumps(failed_doc), raw_exit_code="0\n"
    )
    assert failed_view.passed is False
    assert failed_view.facts_contradict_passed is True

    nonzero_doc = copy.deepcopy(base)
    nonzero_doc["checks"][0]["exit_code"] = 2
    nonzero_view = evidence_report.read_execution_report(
        json.dumps(nonzero_doc), raw_exit_code="0\n"
    )
    assert nonzero_view.passed is False
    assert nonzero_view.facts_contradict_passed is True

    # Malformed statuses (list/dict) and non-list checks/prerequisites/tests raise
    # ReportValidationError("plan_result_invalid"), never TypeError.
    malformed_cases = [
        {
            **copy.deepcopy(base),
            "checks": [{**_valid_check("docs", "passed"), "status": ["passed"]}],
        },
        {**copy.deepcopy(base), "tests": {"status": {"bad": 1}}},
        {
            **copy.deepcopy(base),
            "prerequisites": [{"name": "gen", "status": ["passed"]}],
        },
        {**copy.deepcopy(base), "checks": 123},
        {**copy.deepcopy(base), "prerequisites": 123},
        {**copy.deepcopy(base), "tests": 123},
        {**copy.deepcopy(base), "artifact_closure": 123},
        {**copy.deepcopy(base), "artifact_closure": [{"verified": "false"}]},
        {**copy.deepcopy(base), "artifact_closure": [{"verified": 1}]},
        {**copy.deepcopy(base), "artifact_closure": [{}]},
        {**copy.deepcopy(base), "artifact_closure": [None]},
        {**copy.deepcopy(base), "artifact_closure": ["bad"]},
    ]
    for bad_doc in malformed_cases:
        with pytest.raises(
            evidence_report.ReportValidationError, match="plan_result_invalid"
        ):
            evidence_report.read_execution_report(
                json.dumps(bad_doc), raw_exit_code="0\n"
            )

    # Direct reduce_report_facts also fails closed on non-bool verified and bad members.
    for bad_closure in (
        [{"verified": "false"}],
        [{"verified": 1}],
        [{}],
        [None],
        ["bad"],
        123,
    ):
        facts = evidence_report.reduce_report_facts(
            {**copy.deepcopy(base), "artifact_closure": bad_closure}
        )
        assert len(facts.artifact_blocked) == 1
        assert facts.has_blocking_or_failure is True
    for ok_closure in (None, [], [{"verified": True}]):
        facts = evidence_report.reduce_report_facts(
            {**copy.deepcopy(base), "artifact_closure": ok_closure}
        )
        assert facts.artifact_blocked == ()
        assert facts.has_blocking_or_failure is False
