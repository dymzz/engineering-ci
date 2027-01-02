"""Plan result contract tests use explicit Dagger doubles, never tool evidence."""

import asyncio
import dataclasses
import hashlib
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

from engineering_ci import _paths, admission, check_contract, plan_contract, weaver_tool
from engineering_ci import execution as host_execution

MODULE = Path(__file__).resolve().parents[1] / ".dagger/src/engineering_ci_module"


class MemoryFile:
    def __init__(self, contents=b"", *, _loader=None):
        self._loader = _loader
        if isinstance(contents, bytes):
            self._data = contents
        else:
            self._data = contents.encode("utf-8")

    @property
    def data(self):
        if self._loader is not None:
            loaded = self._loader()
            return loaded if isinstance(loaded, bytes) else loaded.encode("utf-8")
        return self._data

    @property
    def text(self):
        return self.data.decode("utf-8")

    async def sync(self):
        return MemoryFile(self.data)

    async def contents(self):
        return self.text


class MemoryDirectory:
    def __init__(self, files=None, *, dirs=None, _loader=None):
        self._loader = _loader
        raw_files = dict(files or {})
        self.files = dict(raw_files)
        inferred_dirs = set(dirs or ())
        for rel in raw_files:
            parent = Path(rel).parent
            while parent != Path("."):
                inferred_dirs.add(parent.as_posix())
                parent = parent.parent
        self.dirs = frozenset(inferred_dirs)

    def _materialize(self):
        if self._loader is not None:
            loaded_files, loaded_dirs = self._loader()
            return dict(loaded_files), frozenset(loaded_dirs)
        return dict(self.files), frozenset(self.dirs)

    async def sync(self):
        loaded_files, loaded_dirs = self._materialize()
        return MemoryDirectory(loaded_files, dirs=loaded_dirs)

    def with_new_file(self, path, contents):
        cur_files, cur_dirs = self._materialize()
        return MemoryDirectory({**cur_files, path: contents}, dirs=cur_dirs)

    def with_file(self, path, file):
        cur_files, cur_dirs = self._materialize()
        return MemoryDirectory({**cur_files, path: file.data}, dirs=cur_dirs)

    def with_directory(self, prefix, directory, *, exclude=()):
        cur_files, cur_dirs = self._materialize()
        if exclude:
            directory = _filter_source_with_patterns(directory, exclude)
        add_files, add_dirs = directory._materialize()
        clean_prefix = prefix.strip("/")
        merged_files = {
            **cur_files,
            **{
                f"{clean_prefix}/{k}" if clean_prefix else k: v
                for k, v in add_files.items()
            },
        }
        merged_dirs = set(cur_dirs)
        if clean_prefix:
            merged_dirs.add(clean_prefix)
        for item in add_dirs:
            merged_dirs.add(f"{clean_prefix}/{item}" if clean_prefix else item)
        return MemoryDirectory(merged_files, dirs=merged_dirs)

    def file(self, path):
        cur_files, _ = self._materialize()
        return MemoryFile(cur_files[path])

    async def id(self):
        cur_files, cur_dirs = self._materialize()
        return json.dumps(
            {
                "files": sorted((k, repr(v)) for k, v in cur_files.items()),
                "dirs": sorted(cur_dirs),
            },
            sort_keys=True,
        )

    async def digest(self):
        return hashlib.sha256((await self.id()).encode()).hexdigest()

    async def export(self, directory):
        cur_files, cur_dirs = self._materialize()
        dest = Path(directory)
        for rel_dir in sorted(cur_dirs):
            (dest / rel_dir).mkdir(parents=True, exist_ok=True)
        for name, value in cur_files.items():
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(value, bytes):
                target.write_bytes(value)
            else:
                target.write_text(value, encoding="utf-8")


@pytest.fixture
def modules(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    def _resolve_workdir(path):
        raw = str(path)
        if not raw or Path(raw).is_absolute():
            raise RuntimeError(f'workdir path "{raw}" escapes workdir')
        root = Path.cwd().resolve()
        candidate = (root / raw).resolve()
        if not candidate.is_relative_to(root):
            raise RuntimeError(f'workdir path "{raw}" escapes workdir')
        return candidate

    def workdir_file(path):
        target = _resolve_workdir(path)

        def load():
            if not target.is_file():
                raise FileNotFoundError(target)
            return target.read_bytes()

        return MemoryFile(_loader=load)

    def workdir(path):
        target = _resolve_workdir(path)

        def load():
            if not target.is_dir():
                raise FileNotFoundError(target)
            loaded_files = {}
            loaded_dirs = set()
            for entry in sorted(target.rglob("*")):
                rel = entry.relative_to(target).as_posix()
                if entry.is_dir():
                    loaded_dirs.add(rel)
                elif entry.is_file():
                    loaded_files[rel] = entry.read_bytes()
            return loaded_files, loaded_dirs

        return MemoryDirectory(_loader=load)

    stub = types.ModuleType("dagger")
    stub.Directory = MemoryDirectory
    stub.File = MemoryFile
    stub.Container = object
    stub.field = dataclasses.field
    stub.function = lambda function: function
    stub.object_type = dataclasses.dataclass
    stub.dag = types.SimpleNamespace(
        directory=MemoryDirectory,
        current_module=lambda: types.SimpleNamespace(
            workdir=workdir,
            workdir_file=workdir_file,
        ),
    )
    stub.ReturnType = types.SimpleNamespace(ANY=object())
    monkeypatch.setitem(sys.modules, "dagger", stub)
    package = types.ModuleType("plan_result_unit")
    package.__path__ = [str(MODULE)]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    loaded = []
    for name in ("plan_result", "plan_execution"):
        spec = importlib.util.spec_from_file_location(
            package.__name__ + "." + name, MODULE / (name + ".py")
        )
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        loaded.append(module)
    return loaded


@pytest.mark.parametrize(
    "status,code", [("failed", 1), ("not_executed", 2), ("blocked", 5)]
)
def test_strict_failure_keeps_the_same_report_and_native_artifacts(
    modules, status, code
):
    result, _ = modules
    original = MemoryDirectory(
        {"tests/junit.xml": "<native/>", "tests/stdout.txt": "witness"}
    )
    execution = result.result(
        {"status": status, "exit_code": code, "reason": "native"}, original
    )

    async def consume():
        before = await execution.report()
        with pytest.raises(RuntimeError, match="Plan " + status):
            await execution.enforce()
        assert await execution.report() == before
        assert (
            await execution.artifacts.file("tests/junit.xml").contents() == "<native/>"
        )
        assert (
            await execution.artifacts.file("tests/stdout.txt").contents() == "witness"
        )

    asyncio.run(consume())
    assert "report.json" not in original.files


@pytest.mark.parametrize("code", [True, False, "0", None])
def test_strict_reader_does_not_accept_non_integer_report_exit(modules, code):
    result, _ = modules
    execution = result.PlanExecution(
        MemoryDirectory(
            {
                "report.json": json.dumps(
                    {
                        "kind": host_execution.REPORT_KIND,
                        "schema_version": 1,
                        "status": "passed",
                        "exit_code": code,
                    }
                ),
                "exit-code.txt": "0\n",
            }
        )
    )
    with pytest.raises(RuntimeError):
        asyncio.run(execution.enforce())


def test_strict_reader_accepts_one_passed_consistent_result(modules):
    result, _ = modules
    execution = result.result({"status": "passed", "exit_code": 0}, MemoryDirectory())
    asyncio.run(execution.enforce())


@pytest.mark.parametrize(
    "report",
    [
        [],
        {
            "kind": host_execution.REPORT_KIND,
            "schema_version": 2,
            "status": "passed",
            "exit_code": 0,
        },
        {
            "kind": host_execution.REPORT_KIND,
            "schema_version": True,
            "status": "passed",
            "exit_code": 0,
        },
    ],
)
def test_strict_reader_refuses_unknown_or_malformed_report_schema(modules, report):
    result, _ = modules
    saved = result.PlanExecution(
        MemoryDirectory(
            {
                "report.json": json.dumps(report),
                "exit-code.txt": "0\n",
            }
        )
    )
    with pytest.raises(RuntimeError, match="plan_result_invalid"):
        asyncio.run(saved.enforce())


class NativeDouble:
    """A barrier proves requests overlap; outputs are explicitly test doubles."""

    def __init__(self, test_code=0, weaver_status="passed", infrastructure_error=False):
        self.test_code = test_code
        self.weaver_status = weaver_status
        self.infrastructure_error = infrastructure_error
        self.calls = []
        self.started = set()
        self.ready = asyncio.Event()

    async def start(self, name):
        self.started.add(name)
        if self.started == {"tests", "weaver"}:
            self.ready.set()
        await asyncio.wait_for(self.ready.wait(), timeout=1)

    def _uv_container(self, source, version):
        self.calls.append("prepare tests")
        return self

    def with_exec(self, command, **kwargs):
        self.calls.append(tuple(command))
        return self

    async def exit_code(self):
        await self.start("tests")
        return self.test_code

    async def stdout(self):
        return "test witness"

    async def stderr(self):
        return "test stderr"

    async def weaver_artifacts(self, source, kind, config):
        self.calls.append("weaver artifacts")
        await self.start("weaver")
        if self.infrastructure_error:
            raise RuntimeError("controlled Engine failure")
        return MemoryDirectory(
            {
                "report.json": json.dumps(
                    {
                        "name": "weaver_registry",
                        "status": self.weaver_status,
                        "exit_code": 17 if self.weaver_status == "failed" else 0,
                    }
                ),
                "native.log": "weaver witness",
            }
        )


@pytest.mark.parametrize(
    "test_code,weaver_status", [(0, "passed"), (1, "passed"), (0, "failed")]
)
def test_independent_native_branches_and_all_readers_share_saved_results(
    modules, test_code, weaver_status
):
    result, collector = modules

    async def run():
        native = NativeDouble(test_code, weaver_status)
        report = {
            "status": "passed",
            "exit_code": 0,
            "framework": "unittest",
            "source_tree_verified": "not_requested",
            "checks": [],
        }
        files = await collector._native_results(
            native,
            MemoryDirectory(),
            {"selection": {"tests": ["tests.controlled"]}},
            ".",
            [{"name": "weaver_registry", "status": "selected"}],
            report,
            MemoryDirectory(),
            "3.14",
            "ci-weaver.toml",
        )
        collector._aggregate(report)
        assert native.started == {"tests", "weaver"}
        assert report["result_sharing"]["origin_execution_attributed"] is False
        assert report["tests"]["exit_code"] == test_code
        assert report["checks"][0]["exit_code"] == (
            17 if weaver_status == "failed" else 0
        )
        saved = result.result(report, files)
        calls = list(native.calls)
        assert json.loads(await saved.report()) == report
        assert (
            await saved.artifacts.file("tests/stdout.txt").contents() == "test witness"
        )
        assert (
            await saved.artifacts.file("checks/weaver_registry/native.log").contents()
            == "weaver witness"
        )
        if test_code or weaver_status != "passed":
            with pytest.raises(RuntimeError):
                await saved.enforce()
        else:
            await saved.enforce()
        assert native.calls == calls
        assert native.calls.count("prepare tests") == 1
        assert native.calls.count("weaver artifacts") == 1

    asyncio.run(run())


def test_infrastructure_error_preserves_the_independent_native_result(modules):
    _, collector = modules

    async def run():
        native = NativeDouble(infrastructure_error=True)
        report = {
            "status": "passed",
            "exit_code": 0,
            "framework": "unittest",
            "source_tree_verified": "not_requested",
            "checks": [],
        }
        await collector._native_results(
            native,
            MemoryDirectory(),
            {"selection": {"tests": ["tests.controlled"]}},
            ".",
            [{"name": "weaver_registry", "status": "selected"}],
            report,
            MemoryDirectory(),
            "3.14",
            "ci-weaver.toml",
        )
        collector._aggregate(report)
        assert report["status"] == "blocked" and report["exit_code"] == 5
        assert report["tests"]["status"] == "passed"
        assert report["checks"][0]["exit_code"] is None
        assert report["checks"][0]["reason"] == "native_execution_error"

    asyncio.run(run())


@pytest.mark.parametrize(
    "fields,reason",
    [
        (
            {
                "requires_tach_check": True,
                "tach_graph_validation": {"status": "failed"},
            },
            "tach_graph_unvalidated",
        ),
        ({"coverage_required": True}, "coverage_evidence_required"),
    ],
)
@pytest.mark.parametrize("weaver_status", ["passed", "failed"])
def test_existing_test_precondition_blocks_only_its_native_consumer(
    modules, fields, reason, weaver_status
):
    result, collector = modules

    class Independent(NativeDouble):
        async def weaver_artifacts(self, source, kind, config):
            self.calls.append("independent native check")
            return MemoryDirectory(
                {
                    "report.json": json.dumps(
                        {
                            "name": "weaver_registry",
                            "status": weaver_status,
                            "exit_code": 17 if weaver_status == "failed" else 0,
                            "gate_exit_code": 9 if weaver_status == "failed" else 0,
                            "reason": "controlled native failure"
                            if weaver_status == "failed"
                            else None,
                        }
                    ),
                    "native.log": "independent native witness",
                }
            )

        def _uv_container(self, *args):
            pytest.fail("dependent test started before its prerequisite passed")

    async def run():
        native = Independent()
        report = {
            "status": "passed",
            "exit_code": 0,
            "framework": "unittest",
            "source_tree_verified": "not_requested",
            "checks": [],
        }
        files = await collector._native_results(
            native,
            MemoryDirectory(),
            {"selection": {"tests": ["tests.controlled"], **fields}},
            ".",
            [{"name": "weaver_registry", "status": "selected"}],
            report,
            MemoryDirectory(),
            "3.14",
            "ci-weaver.toml",
        )
        collector._aggregate(report)
        if weaver_status == "failed":
            assert (report["status"], report["exit_code"], report["reason"]) == (
                "failed",
                9,
                "checks_failed",
            )
            assert report["checks"][0]["exit_code"] == 17
            assert report["checks"][0]["gate_exit_code"] == 9
        else:
            assert (report["status"], report["exit_code"], report["reason"]) == (
                "blocked",
                5,
                reason,
            )
        assert report["tests"]["status"] == "not_executed"
        assert report["tests"]["reason"] == reason
        assert report["tests"]["exit_code"] is None
        assert report["checks"][0]["status"] == weaver_status
        assert "checks/weaver_registry/report.json" in files.files
        saved = result.result(report, files)
        with pytest.raises(RuntimeError):
            await saved.enforce()
        assert (
            await saved.artifacts.file("checks/weaver_registry/native.log").contents()
            == "independent native witness"
        )
        assert native.calls == ["independent native check"]

    asyncio.run(run())


def test_invalid_plan_refuses_before_source_export(modules):
    _, collector = modules
    plan = MemoryFile(
        json.dumps({"kind": plan_contract.PLAN_KIND, "schema_version": 99})
    )

    class Source:
        async def export(self, path):
            pytest.fail("invalid Plan exported Source")

    saved = asyncio.run(
        collector.execute(object(), plan, Source(), "3.14", "ci-weaver.toml")
    )
    assert (
        json.loads(asyncio.run(saved.report()))["reason"] == "plan_schema_unsupported"
    )
    with pytest.raises(RuntimeError):
        asyncio.run(saved.enforce())


def test_preparation_operation_exit_is_preserved_without_becoming_a_test_exit(modules):
    _, collector = modules

    class PreparationFailure(RuntimeError):
        exit_code = 2
        stdout = "original preparation stdout"
        stderr = "lockfile missing"

        def __init__(self, message):
            super().__init__(message)
            self.command = ["uv", "sync", "--locked"]

    item = collector._native_failure("tests", PreparationFailure("operation failed"))
    assert item["status"] == "not_executed" and item["exit_code"] is None
    assert item["failed_operation"]["exit_code"] == 2
    assert item["failed_operation"]["stderr"] == "lockfile missing"
    assert "native_result" not in item


def test_artifact_identity_query_failure_keeps_completed_native_test_exit(modules):
    _, collector = modules
    adapter = __import__(
        collector.__package__ + ".native_results", fromlist=["test_result"]
    )

    class Probe:
        def with_exec(self, command):
            return self

        async def stdout(self):
            return json.dumps({"executable": "python", "tool_version": "3.14"})

    class UnavailableIdentity(MemoryDirectory):
        async def digest(self):
            raise RuntimeError("controlled metadata transport failure")

    item = asyncio.run(
        adapter.test_result(
            {"status": "failed", "exit_code": 1},
            Probe(),
            MemoryDirectory(),
            "unittest",
            ["tests.test_native"],
            artifacts=UnavailableIdentity(),
            implementation_before=adapter.implementation("tests"),
        )
    )
    assert item["status"] == "failed" and item["exit_code"] == 1
    assert item["native_result"]["native_exit_code"] == 1
    assert (
        item["native_result"]["evidence"]["observation"]["artifact_identity"]["status"]
        == "unavailable"
    )


def test_export_handoff_links_directory_bytes_parent_and_original_host_report(
    modules, monkeypatch
):
    from engineering_ci import check_contract, selection

    _, collector = modules
    source = MemoryDirectory({"input.txt": "original source bytes"})
    plan = {
        "kind": plan_contract.PLAN_KIND,
        "schema_version": 1,
        "generator": {"name": "engineering-ci", "version": "0.7.0"},
        "git": {"snapshot": "worktree"},
        "selection": {"tests": []},
        "check_scope": [{"name": "source", "status": "selected"}],
    }
    observed = {}

    def host(plan, *, root, run_instance, **kwargs):
        observed["content_id"] = selection.directory_content_id(root)
        observed["instance"] = run_instance
        native = check_contract.native_result(
            check_contract.definition_for("source"),
            source=check_contract.source_ref("worktree"),
            status="passed",
            result_origin="host",
            result_instance=run_instance + ":host:source",
            evidence={"unit_double": True},
            runner_ref="execution:dagger_export",
        )
        return {
            "kind": host_execution.REPORT_KIND,
            "schema_version": 1,
            "status": "passed",
            "exit_code": 0,
            "checks": [
                {
                    "name": "source",
                    "status": "passed",
                    "native_results": [native],
                    "check_contract": {"status": "valid"},
                }
            ],
            "prerequisites": [],
        }

    monkeypatch.setattr(host_execution, "execute", host)

    async def run():
        saved = await collector.execute(
            object(),
            MemoryFile(json.dumps(plan)),
            source,
            "3.14",
            "ci-weaver.toml",
            run_ref="run/123",
            attempt_ref="attempt/2",
        )
        report = json.loads(await saved.report())
        handoff = report["source_handoff"]
        assert (
            handoff["before_host_content_id"]
            == observed["content_id"]
            == handoff["exported_content_id"]
        )
        assert handoff["after_host_content_id"] == handoff["exported_content_id"]
        assert handoff["directory"]["digest"] == await source.digest()
        assert handoff["parent_execution_ref"] == observed["instance"]
        assert handoff["run_ref"] == "run/123" and handoff["attempt_ref"] == "attempt/2"
        raw = await saved.artifacts.file("host/report.json").contents()
        assert hashlib.sha256(raw.encode()).hexdigest() == handoff["host_report_sha256"]
        result = json.loads(raw)["checks"][0]["native_results"][0]
        assert handoff["host_result_ids"] == [result["result_id"]]
        assert result["result_origin"] == "host"
        assert report["source_binding_verified"] == "unknown"
        assert report["execution_identity"]["run_attempt_verification"] == "unverified"

    asyncio.run(run())


@pytest.mark.parametrize("weaver_failed", [False, True])
def test_host_write_invalidates_binding_and_retains_original_result(
    modules, weaver_failed
):
    _, collector = modules
    actions = {
        "write": {
            "type": "command",
            "argv": [
                sys.executable,
                "-c",
                "from pathlib import Path;Path('generated.txt').write_text('new')",
            ],
        }
    }
    plan = {
        "kind": plan_contract.PLAN_KIND,
        "schema_version": 2,
        "generator": {"config_sha256": "a" * 64},
        "git": {"snapshot": "worktree"},
        "selection": {"tests": [], "prerequisites": ["write"]},
        "prerequisite_actions": actions,
        "dependency_contract": plan_contract.prerequisite_contract(
            ["write"],
            actions,
            declaration={"path": "ci-selection.toml", "sha256": "a" * 64},
            selected_by="targeted",
        ),
    }

    class Native:
        async def weaver_artifacts(self, *args):
            return MemoryDirectory(
                {
                    "report.json": json.dumps(
                        {
                            "name": "weaver_registry",
                            "status": "failed",
                            "exit_code": 17,
                        }
                    )
                }
            )

    if weaver_failed:
        plan["check_scope"] = [{"name": "weaver_registry", "status": "selected"}]
    saved = asyncio.run(
        collector.execute(
            Native(),
            MemoryFile(json.dumps(plan)),
            MemoryDirectory({"ci-selection.toml": "# original\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["reason"] == "exported_source_changed" and report["exit_code"] == 4
    assert report["prerequisites"][0]["exit_code"] == 0
    assert report["source_handoff"]["generated_outputs_delivered"] is False
    if weaver_failed:
        assert report["checks"][0]["status"] == "failed"
        assert report["checks"][0]["exit_code"] == 17
    with pytest.raises(RuntimeError):
        asyncio.run(saved.enforce())


@pytest.mark.parametrize("old_status", ["passed", "blocked", "failed"])
@pytest.mark.parametrize(
    "group,reason",
    [
        ("checks", "checks_failed"),
        ("prerequisites", "prerequisites_failed"),
    ],
)
def test_aggregate_uses_children_instead_of_the_previous_top_status(
    modules, old_status, group, reason
):
    _, collector = modules
    report = {
        "status": old_status,
        "exit_code": 5,
        "reason": "old summary",
        "targets": ["tests.controlled"],
        "tests": {
            "status": "not_executed",
            "exit_code": None,
            "reason": "tach_graph_unvalidated",
        },
        "checks": [],
        "prerequisites": [],
    }
    report[group] = [
        {
            "name": "actual failure",
            "status": "failed",
            "exit_code": 17,
            "gate_exit_code": 9,
        }
    ]
    before = json.dumps([report["tests"], report["checks"], report["prerequisites"]])
    collector._aggregate(report)
    assert (report["status"], report["exit_code"], report["reason"]) == (
        "failed",
        9,
        reason,
    )
    assert (
        json.dumps([report["tests"], report["checks"], report["prerequisites"]])
        == before
    )


def test_nonexecuted_probe_exit_and_advisory_findings_do_not_become_tool_failures(
    modules,
):
    _, collector = modules
    report = {
        "status": "passed",
        "targets": [],
        "tests": {"status": "not_executed", "exit_code": 3},
        "checks": [{"name": "vulture", "status": "advisory", "exit_code": 3}],
        "prerequisites": [
            {
                "name": "commit",
                "status": "not_executed",
                "exit_code": 128,
                "reason": "git_odb_unavailable_or_unbound",
            }
        ],
    }
    collector._aggregate(report)
    assert report["status"] == "blocked" and report["exit_code"] == 5
    assert report["reason"] == "git_odb_unavailable_or_unbound"


@pytest.mark.parametrize(
    "group,reason",
    [("checks", "checks_failed"), ("prerequisites", "prerequisites_failed")],
)
def test_final_aggregate_includes_host_failures_after_native_collection(
    modules, monkeypatch, group, reason
):
    _, collector = modules

    class Independent:
        async def weaver_artifacts(self, *args):
            return MemoryDirectory(
                {
                    "report.json": json.dumps(
                        {"name": "weaver_registry", "status": "passed", "exit_code": 0}
                    )
                }
            )

        def _uv_container(self, *args):
            pytest.fail("blocked tests started")

    actions = {"policy": {"type": "command", "argv": [sys.executable, "-c", "pass"]}}
    plan = {
        "kind": plan_contract.PLAN_KIND,
        "schema_version": 2,
        "generator": {"config_sha256": "a" * 64},
        "git": {"snapshot": "worktree"},
        "selection": {
            "tests": ["tests.controlled"],
            "requires_tach_check": True,
            "prerequisites": ["policy"],
        },
        "check_scope": [
            {"name": "weaver_registry", "status": "selected"},
            {"name": "source", "status": "selected"},
        ],
        "prerequisite_actions": actions,
        "dependency_contract": plan_contract.prerequisite_contract(
            ["policy"],
            actions,
            declaration={"path": "ci-selection.toml", "sha256": "a" * 64},
            selected_by="targeted",
        ),
    }
    host = {"status": "blocked", "exit_code": 5, "checks": [], "prerequisites": []}
    host[group] = [{"name": "host failure", "status": "failed", "exit_code": 23}]
    monkeypatch.setattr(host_execution, "execute", lambda *a, **k: host)
    saved = asyncio.run(
        collector.execute(
            Independent(),
            MemoryFile(json.dumps(plan)),
            MemoryDirectory({"ci-selection.toml": "# controlled\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert (report["status"], report["exit_code"], report["reason"]) == (
        "failed",
        23,
        reason,
    )
    assert report["tests"]["status"] == "not_executed"
    assert report["checks"][0]["status"] == "passed"
    assert report[group][-1]["exit_code"] == 23
    with pytest.raises(RuntimeError):
        asyncio.run(saved.enforce())


def _v2_dagger_plan(
    *,
    edges,
    prerequisites,
    actions,
    tests=("tests.controlled",),
    checks=("weaver_registry",),
):
    scope = [{"name": name, "status": "selected"} for name in checks]
    return {
        "kind": plan_contract.PLAN_KIND,
        "schema_version": 2,
        "generator": {"config_sha256": "a" * 64},
        "git": {
            "snapshot": "worktree",
            "comparison_status": "complete",
            "base_commit": "0" * 40,
            "changed_paths": [],
        },
        "selection": {
            "tests": list(tests),
            "checks": list(checks),
            "check_scope": scope,
            "prerequisites": list(prerequisites),
        },
        "check_scope": scope,
        "prerequisite_actions": actions,
        "dependency_contract": plan_contract.graph_contract(edges),
    }


def _v2_decl(name):
    return {
        "path": "ci-selection.toml",
        "sha256": "a" * 64,
        "section": f"prerequisite_actions.{name}",
    }


def test_v2_invalid_dependency_contract_refuses_before_source_export(modules):
    _, collector = modules
    plan = _v2_dagger_plan(
        edges=[
            {
                "producer_ref": {"kind": "check", "name": "weaver_registry"},
                "consumer_ref": {"kind": "check", "name": "weaver_registry"},
                "dependency_kind": "pre_execution_pass",
                "requires_pass": True,
                "output_ref": None,
                "source_binding_ref": "git",
                "declaration_ref": {
                    "path": "ci-selection.toml",
                    "sha256": "a" * 64,
                    "section": "checks.weaver_registry",
                },
                "execution_phase": "pre_execution",
                "resolution": "resolved",
                "unresolved_reason": None,
            }
        ],
        prerequisites=[],
        actions={},
        tests=[],
        checks=["weaver_registry"],
    )

    class Source:
        async def export(self, path):
            pytest.fail("cyclic v2 plan exported Source")

    saved = asyncio.run(
        collector.execute(
            object(), MemoryFile(json.dumps(plan)), Source(), "3.14", "ci-weaver.toml"
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["reason"] == "dependency_cycle_detected"
    assert report["plan_declaration_consistent"] is False
    with pytest.raises(RuntimeError):
        asyncio.run(saved.enforce())


@pytest.mark.parametrize("prep_exit,weaver_status", [(2, "passed"), (0, "passed")])
def test_v2_pre_execution_pass_gates_only_dependent_dagger_consumer(
    modules, prep_exit, weaver_status
):
    _, collector = modules
    actions = {
        "prep": {
            "type": "command",
            "argv": [sys.executable, "-c", f"raise SystemExit({prep_exit})"],
        }
    }
    edges = [
        {
            "producer_ref": {"kind": "prerequisite_action", "name": "prep"},
            "consumer_ref": {"kind": "tests"},
            "dependency_kind": "pre_execution_pass",
            "requires_pass": True,
            "output_ref": None,
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("prep"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        }
    ]
    plan = _v2_dagger_plan(edges=edges, prerequisites=["prep"], actions=actions)

    class Native(NativeDouble):
        def _uv_container(self, source, version):
            if prep_exit != 0:
                pytest.fail(
                    "dependent _uv_container started after failed pre_execution_pass"
                )
            self.calls.append("tests")
            return self

        async def exit_code(self):
            return 0

        async def weaver_artifacts(self, source, kind, config):
            self.calls.append("weaver")
            return MemoryDirectory(
                {
                    "report.json": json.dumps(
                        {
                            "name": "weaver_registry",
                            "status": weaver_status,
                            "exit_code": 0,
                        }
                    ),
                    "native.log": "independent witness",
                }
            )

    native = Native()
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(plan)),
            MemoryDirectory({"ci-selection.toml": "# clean\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert "weaver" in native.calls
    assert report["checks"][0]["status"] == "passed"
    assert (
        asyncio.run(
            saved.artifacts.file("checks/weaver_registry/native.log").contents()
        )
        == "independent witness"
    )
    if prep_exit != 0:
        assert "tests" not in native.calls
        assert report["tests"]["status"] == "not_executed"
        assert report["tests"]["reason"] == "pre_execution_prerequisite_failed"
        assert (
            report["status"] == "failed" and report["reason"] == "prerequisites_failed"
        )
        with pytest.raises(RuntimeError):
            asyncio.run(saved.enforce())
    else:
        assert "tests" in native.calls
        assert report["tests"]["status"] == "passed"
        assert report["status"] == "passed" and report["exit_code"] == 0
        asyncio.run(saved.enforce())


@pytest.mark.parametrize("command", ["check", "check-external"])
def test_dagger_hygiene_routes_default_tach_with_its_original_result(
    modules, tmp_path, command
):
    _, collector = modules
    source = MemoryDirectory({"tach.toml": 'source_roots = ["src"]\n'})
    bound = MemoryDirectory(
        {"tach.toml": 'source_roots = ["src"]\n', "addition.py": ""}
    )
    observation = {"execution_location": "dagger_container", "tool_version": "0.35.3"}

    class Native(NativeDouble):
        async def _run_tach(self, actual_source, actual_command, *, _bound_source):
            assert actual_source is source
            assert actual_command == command
            assert _bound_source is bound
            return {
                "exit_code": 1,
                "stdout": "",
                "stderr": "native Tach rejection",
                "observation": observation,
            }

    async def invoke():
        runner = collector._make_hygiene_runner(
            Native(), source, asyncio.get_running_loop(), consumed_source=bound
        )
        return await asyncio.to_thread(runner, ["tach", command], tmp_path)

    result = asyncio.run(invoke())
    assert (result.returncode, result.stderr) == (1, "native Tach rejection")
    assert result.observation == observation


def test_artifact_directory_id_has_unambiguous_boundaries(tmp_path):
    first = tmp_path / "first"
    first.mkdir()
    (first / "a").write_bytes(b"XF\0b\0Y")
    second = tmp_path / "second"
    second.mkdir()
    (second / "a").write_bytes(b"X")
    (second / "b").write_bytes(b"Y")
    assert host_execution.artifact_directory_id(
        first
    ) != host_execution.artifact_directory_id(second)


def test_dagger_aggregate_rejects_unsatisfied_native_check(modules):
    _, collector = modules
    report = {
        "tests": {"status": "not_executed"},
        "checks": [
            {
                "status": "passed",
                "check_contract": {"status": "valid"},
                "native_satisfaction": {"status": "unsatisfied"},
                "native_results": [{"status": "failed"}],
            }
        ],
        "prerequisites": [],
        "artifact_closure": [],
    }
    result = collector._aggregate(report)
    assert result["status"] == "blocked"
    assert result["reason"] == "native_satisfaction_incomplete"


@pytest.mark.parametrize("output_kind", ["file", "directory"])
def test_v2_data_dependency_delivers_isolated_derived_outputs_to_consumer(
    modules, output_kind
):
    _, collector = modules
    import hashlib

    manifest = '{"derived": true}\n'
    writer = (
        "import os; from pathlib import Path; "
        "d = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']) / 'generated'; "
        "d.mkdir(parents=True, exist_ok=True); "
        f"(d / 'manifest.json').write_bytes({manifest!r}.encode('utf-8'))"
    )
    output_ref = (
        {
            "kind": "file",
            "path": "generated/manifest.json",
            "sha256": hashlib.sha256(manifest.encode("utf-8")).hexdigest(),
        }
        if output_kind == "file"
        else {"kind": "directory", "path": "generated"}
    )
    actions = {"gen": {"type": "command", "argv": [sys.executable, "-c", writer]}}
    edges = [
        {
            "producer_ref": {"kind": "prerequisite_action", "name": "gen"},
            "consumer_ref": {"kind": "tests"},
            "dependency_kind": "data",
            "requires_pass": True,
            "output_ref": output_ref,
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("gen"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        }
    ]
    plan = _v2_dagger_plan(edges=edges, prerequisites=["gen"], actions=actions)

    class Native(NativeDouble):
        def __init__(self):
            super().__init__()
            self.test_source = None
            self.weaver_source = None

        def _uv_container(self, source, version):
            self.test_source = source
            return self

        async def exit_code(self):
            return 0

        async def weaver_artifacts(self, source, kind, config):
            self.weaver_source = source
            return MemoryDirectory(
                {
                    "report.json": json.dumps(
                        {"name": "weaver_registry", "status": "passed", "exit_code": 0}
                    )
                }
            )

    native = Native()
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(plan)),
            MemoryDirectory({"ci-selection.toml": "# clean\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["status"] == "passed", json.dumps(report, indent=2)
    assert report["exit_code"] == 0, json.dumps(report, indent=2)
    assert report["source_handoff"]["generated_outputs_delivered"] is True
    assert report["artifact_closure"][0]["verified"] is True
    assert "generated/manifest.json" in native.test_source.files
    assert "generated/manifest.json" not in native.weaver_source.files
    assert (
        asyncio.run(
            saved.artifacts.file(
                "produced/prerequisite_action/gen/generated/manifest.json"
            ).contents()
        )
        == manifest
    )
    asyncio.run(saved.enforce())


@pytest.mark.parametrize(
    ("closure_mutation", "expect_outcome"),
    [
        pytest.param("true", "pass", id="bool-true"),
        pytest.param("false", "contradict", id="bool-false"),
        pytest.param("empty", "pass", id="empty-closure"),
        pytest.param("omitted", "pass", id="omitted-closure"),
        pytest.param("text_false", "invalid", id="str-false"),
        pytest.param("int_one", "invalid", id="int-one"),
        pytest.param("int_zero", "invalid", id="int-zero"),
        pytest.param("missing_verified", "invalid", id="missing-verified"),
        pytest.param("null_member", "invalid", id="null-member"),
        pytest.param("nonmapping_member", "invalid", id="str-member"),
    ],
)
def test_b6_closure_verification_enforces_strict_bool_across_reader_and_enforce(
    modules, closure_mutation, expect_outcome
):
    from engineering_ci.evidence import report as evidence_report

    plan_result_mod, collector = modules
    manifest = '{"derived": true}\n'
    writer = (
        "import os; from pathlib import Path; "
        "d = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']) / 'generated'; "
        "d.mkdir(parents=True, exist_ok=True); "
        f"(d / 'manifest.json').write_bytes({manifest!r}.encode('utf-8'))"
    )
    output_ref = {
        "kind": "file",
        "path": "generated/manifest.json",
        "sha256": hashlib.sha256(manifest.encode("utf-8")).hexdigest(),
    }
    actions = {"gen": {"type": "command", "argv": [sys.executable, "-c", writer]}}
    edges = [
        {
            "producer_ref": {"kind": "prerequisite_action", "name": "gen"},
            "consumer_ref": {"kind": "tests"},
            "dependency_kind": "data",
            "requires_pass": True,
            "output_ref": output_ref,
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("gen"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        }
    ]
    plan = _v2_dagger_plan(edges=edges, prerequisites=["gen"], actions=actions)

    class Native(NativeDouble):
        def _uv_container(self, source, version):
            return self

        async def exit_code(self):
            return 0

        async def weaver_artifacts(self, source, kind, config):
            return MemoryDirectory(
                {
                    "report.json": json.dumps(
                        {"name": "weaver_registry", "status": "passed", "exit_code": 0}
                    )
                }
            )

    saved = asyncio.run(
        collector.execute(
            Native(),
            MemoryFile(json.dumps(plan)),
            MemoryDirectory({"ci-selection.toml": "# clean\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    mutated = json.loads(asyncio.run(saved.report()))
    assert mutated["status"] == "passed"
    assert mutated["exit_code"] == 0
    assert mutated["artifact_closure"][0]["verified"] is True

    if closure_mutation == "true":
        pass
    elif closure_mutation == "false":
        mutated["artifact_closure"][0]["verified"] = False
    elif closure_mutation == "empty":
        mutated["artifact_closure"] = []
    elif closure_mutation == "omitted":
        mutated.pop("artifact_closure", None)
    elif closure_mutation == "text_false":
        mutated["artifact_closure"][0]["verified"] = "false"
    elif closure_mutation == "int_one":
        mutated["artifact_closure"][0]["verified"] = 1
    elif closure_mutation == "int_zero":
        mutated["artifact_closure"][0]["verified"] = 0
    elif closure_mutation == "missing_verified":
        mutated["artifact_closure"][0].pop("verified", None)
    elif closure_mutation == "null_member":
        mutated["artifact_closure"] = [None]
    elif closure_mutation == "nonmapping_member":
        mutated["artifact_closure"] = ["bad-entry"]

    serialized = json.dumps(mutated)
    execution_view = plan_result_mod.PlanExecution(
        artifacts=MemoryDirectory({"report.json": serialized, "exit-code.txt": "0\n"})
    )

    if expect_outcome == "pass":
        view = evidence_report.read_execution_report(serialized, raw_exit_code="0\n")
        assert view.passed is True
        assert view.facts_contradict_passed is False
        asyncio.run(execution_view.enforce())
    elif expect_outcome == "contradict":
        view = evidence_report.read_execution_report(serialized, raw_exit_code="0\n")
        assert view.passed is False
        assert view.facts_contradict_passed is True
        with pytest.raises(RuntimeError, match="report_facts_contradict_passed"):
            asyncio.run(execution_view.enforce())
    else:
        with pytest.raises(
            evidence_report.ReportValidationError, match="plan_result_invalid"
        ):
            evidence_report.read_execution_report(serialized, raw_exit_code="0\n")
        with pytest.raises(RuntimeError, match="plan_result_invalid"):
            asyncio.run(execution_view.enforce())


@pytest.mark.parametrize("native_exit", [0, 23])
def test_native_prerequisite_uses_existing_v2_closure_and_preserves_failure(
    modules, monkeypatch, native_exit
):
    _, collector = modules
    payload = b"native-derived\x00\xff"
    action = {
        "type": "dagger_command",
        "argv": ["python", "build.py"],
        "image": "example.invalid/python@sha256:" + "a" * 64,
        "platform": "linux/amd64",
        "cache": "source",
    }
    edge = {
        "producer_ref": {"kind": "prerequisite_action", "name": "gen"},
        "consumer_ref": {"kind": "execution_report", "name": "artifacts"},
        "dependency_kind": "data",
        "requires_pass": True,
        "output_ref": {
            "kind": "file",
            "path": "generated/data.bin",
            "sha256": hashlib.sha256(payload).hexdigest(),
        },
        "source_binding_ref": "git",
        "declaration_ref": _v2_decl("gen"),
        "execution_phase": "pre_execution",
        "resolution": "resolved",
        "unresolved_reason": None,
    }
    plan = _v2_dagger_plan(
        edges=[edge],
        prerequisites=["gen"],
        actions={"gen": action},
        tests=[],
        checks=[],
    )
    # An unselected declaration must not become a producer or path operation.
    plan["prerequisite_actions"]["unselected/action"] = {
        "type": "command",
        "argv": ["never-executed"],
    }

    class Native:
        calls = 0

        async def _run_dagger_prerequisite(self, source, name, spec):
            self.calls += 1
            assert spec == action
            return (
                {
                    "name": name,
                    "type": "dagger_command",
                    "status": "passed" if native_exit == 0 else "failed",
                    "exit_code": native_exit,
                    "stdout": "original out",
                    "stderr": "original diagnostic",
                    "execution_location": "dagger_container",
                    "result_origin": "dagger",
                },
                MemoryDirectory({"generated/data.bin": payload}),
            )

    def no_scratch_import():
        pytest.fail("native output was replaced with a Module scratch import")

    monkeypatch.setattr(collector.dag, "current_module", no_scratch_import)
    native = Native()
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(plan)),
            MemoryDirectory({"ci-selection.toml": "# stable\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["prerequisites"][0]["exit_code"] == native_exit
    assert report["prerequisites"][0]["stderr"] == "original diagnostic"
    assert saved.artifacts.file("prerequisites/gen/generated/data.bin").data == payload
    if native_exit == 0:
        assert report["status"] == "passed", report
        assert report["artifact_closure"][0]["verified"]
        assert (
            saved.artifacts.file(
                "produced/prerequisite_action/gen/generated/data.bin"
            ).data
            == payload
        )
        asyncio.run(saved.enforce())
    else:
        assert report["status"] != "passed"
        assert not any(item["verified"] for item in report.get("artifact_closure", ()))
        with pytest.raises(RuntimeError):
            asyncio.run(saved.enforce())
    assert native.calls == 1


def test_v2_data_dependency_passed_verdict_without_materialized_file_blocks(modules):
    _, collector = modules
    actions = {"gen": {"type": "command", "argv": [sys.executable, "-c", "pass"]}}
    edges = [
        {
            "producer_ref": {"kind": "prerequisite_action", "name": "gen"},
            "consumer_ref": {"kind": "tests"},
            "dependency_kind": "data",
            "requires_pass": True,
            "output_ref": {"kind": "file", "path": "generated/manifest.json"},
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("gen"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        }
    ]
    plan = _v2_dagger_plan(edges=edges, prerequisites=["gen"], actions=actions)

    class Native(NativeDouble):
        def _uv_container(self, *args):
            pytest.fail("Verdict passed without File/Directory started consumer")

        async def weaver_artifacts(self, *args):
            return MemoryDirectory(
                {
                    "report.json": json.dumps(
                        {"name": "weaver_registry", "status": "passed", "exit_code": 0}
                    )
                }
            )

    saved = asyncio.run(
        collector.execute(
            Native(),
            MemoryFile(json.dumps(plan)),
            MemoryDirectory({"ci-selection.toml": "# clean\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["status"] == "blocked" and report["exit_code"] == 5
    assert report["reason"] == "data_artifact_missing"
    assert report["tests"]["status"] == "not_executed"
    assert report["artifact_closure"][0]["verified"] is False
    assert report["source_handoff"]["generated_outputs_delivered"] is False
    assert report["checks"][0]["status"] == "passed"
    with pytest.raises(RuntimeError):
        asyncio.run(saved.enforce())


def test_v2_host_direct_mutation_of_exported_source_still_fails(modules):
    _, collector = modules
    actions = {
        "mutate": {
            "type": "command",
            "argv": [
                sys.executable,
                "-c",
                "from pathlib import Path; Path('mutated.txt').write_text('bad')",
            ],
        }
    }
    edges = [
        {
            "producer_ref": {"kind": "prerequisite_action", "name": "mutate"},
            "consumer_ref": {"kind": "tests"},
            "dependency_kind": "pre_execution_pass",
            "requires_pass": True,
            "output_ref": None,
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("mutate"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        }
    ]
    plan = _v2_dagger_plan(
        edges=edges, prerequisites=["mutate"], actions=actions, checks=[]
    )

    class Native(NativeDouble):
        def _uv_container(self, *args):
            return self

        async def exit_code(self):
            return 0

    saved = asyncio.run(
        collector.execute(
            Native(),
            MemoryFile(json.dumps(plan)),
            MemoryDirectory({"ci-selection.toml": "# clean\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["reason"] == "exported_source_changed" and report["exit_code"] == 4
    assert report["source_handoff"]["generated_outputs_delivered"] is False
    with pytest.raises(RuntimeError):
        asyncio.run(saved.enforce())


def test_dagger_double_exposes_no_host_and_enforces_workdir_boundaries(modules):
    import sys as _sys

    dagger_stub = _sys.modules["dagger"]
    assert not hasattr(dagger_stub.dag, "host")
    with pytest.raises(RuntimeError, match="escapes workdir"):
        dagger_stub.dag.current_module().workdir("/tmp/outside")
    with pytest.raises(RuntimeError, match="escapes workdir"):
        dagger_stub.dag.current_module().workdir_file("../outside.txt")


def test_v2_data_dependency_preserves_binary_bytes_and_empty_nested_dirs(
    modules, tmp_path
):
    _, collector = modules
    import hashlib

    raw_bytes = b"\x00\xff\x80\x01\xfe\xed\x10binary"
    nested_bytes = b"\x89PNG\r\n\x1a\n"
    writer = (
        "import os; from pathlib import Path; "
        "root = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']) / 'generated'; "
        "(root / 'bundle' / 'empty_direct').mkdir(parents=True, exist_ok=True); "
        "(root / 'bundle' / 'nested' / 'empty_child' / 'deep_empty').mkdir(parents=True, exist_ok=True); "
        "mixed = root / 'bundle' / 'mixed'; "
        "(mixed / 'empty_sub').mkdir(parents=True, exist_ok=True); "
        f"(root / 'payload.bin').write_bytes({raw_bytes!r}); "
        f"(mixed / 'data.bin').write_bytes({nested_bytes!r})"
    )
    actions = {"gen": {"type": "command", "argv": [sys.executable, "-c", writer]}}
    edges = [
        {
            "producer_ref": {"kind": "prerequisite_action", "name": "gen"},
            "consumer_ref": {"kind": "tests"},
            "dependency_kind": "data",
            "requires_pass": True,
            "output_ref": {
                "kind": "file",
                "path": "generated/payload.bin",
                "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            },
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("gen"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        },
        {
            "producer_ref": {"kind": "prerequisite_action", "name": "gen"},
            "consumer_ref": {"kind": "check", "name": "weaver_registry"},
            "dependency_kind": "data",
            "requires_pass": True,
            "output_ref": {"kind": "directory", "path": "generated/bundle"},
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("gen"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        },
    ]
    plan = _v2_dagger_plan(edges=edges, prerequisites=["gen"], actions=actions)

    class Native(NativeDouble):
        def __init__(self):
            super().__init__()
            self.test_source = None
            self.weaver_source = None

        def _uv_container(self, source, version):
            self.test_source = source
            return self

        async def exit_code(self):
            return 0

        async def weaver_artifacts(self, source, kind, config):
            self.weaver_source = source
            return MemoryDirectory(
                {
                    "report.json": json.dumps(
                        {"name": "weaver_registry", "status": "passed", "exit_code": 0}
                    )
                }
            )

    native = Native()
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(plan)),
            MemoryDirectory({"ci-selection.toml": "# clean\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["status"] == "passed", json.dumps(report, indent=2)
    assert report["exit_code"] == 0, json.dumps(report, indent=2)
    assert report["source_handoff"]["generated_outputs_delivered"] is True
    assert report["prerequisites"][0]["execution_location"] == "dagger_module_scratch"
    assert report["prerequisites"][0]["result_origin"] == "module_local_subprocess"
    assert report["prerequisites"][0]["engine_cached"] is False
    assert report["tests"]["generated_input_refs"][0]["path"] == "generated/payload.bin"
    assert report["checks"][0]["generated_input_refs"][0]["path"] == "generated/bundle"
    assert native.test_source.files["generated/payload.bin"] == raw_bytes
    assert "generated/bundle/nested/empty_child/deep_empty" in native.weaver_source.dirs
    exported = tmp_path / "post-cleanup-export"
    asyncio.run(saved.artifacts.export(exported))
    produced_root = exported / "produced" / "prerequisite_action" / "gen" / "generated"
    assert (produced_root / "payload.bin").read_bytes() == raw_bytes
    assert (produced_root / "bundle" / "empty_direct").is_dir()
    assert (produced_root / "bundle" / "mixed" / "empty_sub").is_dir()
    assert (produced_root / "bundle" / "nested" / "empty_child" / "deep_empty").is_dir()
    assert (
        produced_root / "bundle" / "mixed" / "data.bin"
    ).read_bytes() == nested_bytes
    asyncio.run(saved.enforce())


def test_v2_multi_consumer_different_failures_preserved_while_independent_check_runs(
    modules,
):
    _, collector = modules
    writer = (
        "import os; from pathlib import Path; "
        "d = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']) / 'generated'; "
        "d.mkdir(parents=True, exist_ok=True); "
        "(d / 'actual.txt').write_text('actual', encoding='utf-8')"
    )
    actions = {
        "missing_gen": {"type": "command", "argv": [sys.executable, "-c", "pass"]},
        "bad_digest": {"type": "command", "argv": [sys.executable, "-c", writer]},
    }
    edges = [
        {
            "producer_ref": {"kind": "prerequisite_action", "name": "missing_gen"},
            "consumer_ref": {"kind": "tests"},
            "dependency_kind": "data",
            "requires_pass": True,
            "output_ref": {"kind": "file", "path": "generated/missing.txt"},
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("missing_gen"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        },
        {
            "producer_ref": {"kind": "prerequisite_action", "name": "bad_digest"},
            "consumer_ref": {"kind": "execution_report", "name": "artifacts"},
            "dependency_kind": "data",
            "requires_pass": True,
            "output_ref": {
                "kind": "file",
                "path": "generated/actual.txt",
                "sha256": "0" * 64,
            },
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("bad_digest"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        },
    ]
    plan = _v2_dagger_plan(
        edges=edges,
        prerequisites=["missing_gen", "bad_digest"],
        actions=actions,
        checks=["weaver_registry"],
    )

    class Native(NativeDouble):
        async def weaver_artifacts(self, source, kind, config):
            return MemoryDirectory(
                {
                    "report.json": json.dumps(
                        {"name": "weaver_registry", "status": "passed", "exit_code": 0}
                    )
                }
            )

    saved = asyncio.run(
        collector.execute(
            Native(),
            MemoryFile(json.dumps(plan)),
            MemoryDirectory({"ci-selection.toml": "# clean\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["status"] == "blocked" and report["exit_code"] == 5
    assert report["checks"][0]["name"] == "weaver_registry"
    assert report["checks"][0]["status"] == "passed"
    assert report["source_handoff"]["generated_outputs_delivered"] is False
    consumers = {
        (c["consumer_ref"]["kind"], c["consumer_ref"].get("name")): [
            f["reason"] for f in c["failures"]
        ]
        for c in report["artifact_delivery"]["consumers"]
    }
    assert consumers == {
        ("execution_report", "artifacts"): ["data_artifact_digest_mismatch"],
        ("tests", None): ["data_artifact_missing"],
    }


@pytest.mark.parametrize("has_git", [True, False])
def test_docs_check_bridges_lychee_and_git_containers_honestly(
    modules, monkeypatch, has_git
):
    _, collector = modules
    import hashlib
    import shutil

    content = "# Generated Doc\n\nSee [anchor](README.md).\n"
    writer = (
        "import os; from pathlib import Path; "
        "d = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']) / 'docs'; "
        "d.mkdir(parents=True, exist_ok=True); "
        f"(d / 'generated.md').write_bytes({content!r}.encode('utf-8'))"
    )
    actions = {"gen_docs": {"type": "command", "argv": [sys.executable, "-c", writer]}}
    edges = [
        {
            "producer_ref": {"kind": "prerequisite_action", "name": "gen_docs"},
            "consumer_ref": {"kind": "check", "name": "docs"},
            "dependency_kind": "data",
            "requires_pass": True,
            "output_ref": {
                "kind": "file",
                "path": "docs/generated.md",
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            },
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("gen_docs"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        }
    ]
    plan = _v2_dagger_plan(
        edges=edges,
        prerequisites=["gen_docs"],
        actions=actions,
        tests=[],
        checks=["docs"],
    )
    plan["git"] = {
        "snapshot": "worktree",
        "comparison_status": "complete",
        "base_commit": "0" * 40,
        "changed_paths": [],
    }
    hygiene_toml = (
        "schema_version = 1\n"
        'checks = ["docs"]\n'
        "[lychee]\n"
        'executable = "lychee"\n'
        'arguments = ["--offline", "--no-progress"]\n'
    )
    source_files = {
        "ci-selection.toml": "# clean\n",
        "ci-hygiene.toml": hygiene_toml,
        "README.md": "# Root\n",
    }
    if has_git:
        source_files[".git/HEAD"] = "ref: refs/heads/main\n"

    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda cmd, *a, **kw: (
            None if cmd in {"lychee", "git"} else real_which(cmd, *a, **kw)
        ),
    )

    class DocsNative(NativeDouble):
        def __init__(self):
            super().__init__()
            self.git_calls = []
            self.lychee_calls = []

        async def _run_git(self, source, argv_tail):
            self.git_calls.append(list(argv_tail))
            if ".git/HEAD" not in source.files:
                return {
                    "exit_code": 128,
                    "stdout": "",
                    "stderr": "fatal: not a git repository",
                }
            return {
                "exit_code": 0,
                "stdout": "README.md\0",
                "stderr": "",
                "observation": {"execution_location": "dagger_container"},
            }

        async def _run_lychee(self, source, argv_tail):
            self.lychee_calls.append((set(source.files), list(argv_tail)))
            assert "docs/generated.md" in source.files
            return {
                "exit_code": 0,
                "stdout": "1 OK\n",
                "stderr": "",
                "observation": {
                    "execution_location": "dagger_container",
                    "freshness_policy": "native_exec_cache",
                    "process_started_at": "controlled-process-time",
                    "origin_execution_attributed": False,
                },
            }

    native = DocsNative()
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(plan)),
            MemoryDirectory(source_files),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert native.git_calls == [["ls-files", "-z"]]
    docs_check = report["checks"][0]
    assert docs_check["name"] == "docs"
    if has_git:
        assert native.lychee_calls == [
            (
                set(source_files) | {"docs/generated.md"},
                ["--offline", "--no-progress", "docs/generated.md"],
            )
        ]
        assert report["status"] == "passed" and report["exit_code"] == 0
        assert docs_check["status"] == "passed"
        assert docs_check["result_origin"] == "dagger"
        assert all(
            item["result_origin"] == "dagger" for item in docs_check["native_results"]
        )
        assert all(
            item["runner_ref"] == "execution:dagger"
            for item in docs_check["native_results"]
        )
        assert (
            docs_check["observation"]["process_started_at"] == "controlled-process-time"
        )
        assert (
            docs_check["native_results"][1]["evidence"]["observation"]
            == docs_check["observation"]
        )
        assert any(
            ref.get("kind") == "generated_input"
            and ref.get("path") == "docs/generated.md"
            for ref in docs_check["native_results"][1]["input_refs"]
        )
        asyncio.run(saved.enforce())
    else:
        docs_native_ids = {
            r["tool"]["access_id"]: r for r in docs_check["native_results"]
        }
        assert docs_native_ids["git/ls-files"]["status"] == "failed"
        assert docs_check["native_satisfaction"]["status"] == "unsatisfied"
        assert report["status"] == "blocked"
        assert report["reason"] == "native_satisfaction_incomplete"
        with pytest.raises(RuntimeError):
            asyncio.run(saved.enforce())

        # When targets do not expand onto disk without Git inventory, Lychee never runs.
        no_target_plan = _v2_dagger_plan(
            edges=[],
            prerequisites=[],
            actions={},
            tests=[],
            checks=["docs"],
        )
        no_target_plan["git"] = {
            "snapshot": "worktree",
            "comparison_status": "complete",
            "base_commit": "0" * 40,
            "changed_paths": ["docs/deleted.md"],
        }
        native_empty = DocsNative()
        saved_empty = asyncio.run(
            collector.execute(
                native_empty,
                MemoryFile(json.dumps(no_target_plan)),
                MemoryDirectory(
                    {
                        "ci-selection.toml": "# clean\n",
                        "ci-hygiene.toml": hygiene_toml,
                    }
                ),
                "3.14",
                "ci-weaver.toml",
            )
        )
        empty_report = json.loads(asyncio.run(saved_empty.report()))
        assert native_empty.lychee_calls == []
        assert empty_report["status"] == "failed"
        assert empty_report["checks"][0]["reason"] == "git_inventory_failed"
        with pytest.raises(RuntimeError):
            asyncio.run(saved_empty.enforce())


def test_policy_only_selection_plan_runs_host_check_and_propagates_refusal(
    tmp_path, modules, monkeypatch
):
    import shutil

    from engineering_ci import execution as real_execution
    from engineering_ci import selection as real_selection

    _, collector = modules
    fixture = Path(__file__).resolve().parents[1] / "tests/fixtures/selection-app"
    hygiene_toml = (fixture / "ci-hygiene.toml").read_text(encoding="utf-8")
    assert "--files-from" not in hygiene_toml

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "ci-selection.toml").write_text(
        (fixture / "ci-selection.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (repo / "ci-hygiene.toml").write_text(hygiene_toml, encoding="utf-8")
    tach_toml = (fixture / "tach.toml").read_text(encoding="utf-8")
    (repo / "tach.toml").write_text(tach_toml, encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")

    changes = real_selection.ChangeSet(
        root=repo,
        base_ref="base",
        head_ref="head",
        base_commit="1" * 40,
        head_commit="2" * 40,
        tree="a" * 40,
        paths=("docs/guide.md",),
        worktree_dirty=False,
        complete=True,
    )
    cfg = real_selection.load_config(repo / "ci-selection.toml")
    sel = real_selection.select(changes, cfg, root=repo)
    plan = real_selection.plan(
        sel,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
    )
    assert "expected_checks" in plan
    assert plan["dependency_contract"]["schema_version"] == 1

    class DocsOnlyNative(NativeDouble):
        def __init__(self):
            super().__init__()
            self.lychee_argvs = []

        async def _run_git(self, source, argv_tail):
            return {"exit_code": 0, "stdout": "docs/guide.md\0", "stderr": ""}

        async def _run_lychee(self, source, argv_tail):
            self.lychee_argvs.append(list(argv_tail))
            return {"exit_code": 0, "stdout": "ok", "stderr": ""}

    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda cmd, *a, **kw: (
            None if cmd in {"lychee", "git"} else real_which(cmd, *a, **kw)
        ),
    )
    native = DocsOnlyNative()
    source_dir = MemoryDirectory(
        {
            "ci-selection.toml": (repo / "ci-selection.toml").read_text(
                encoding="utf-8"
            ),
            "ci-hygiene.toml": hygiene_toml,
            "tach.toml": tach_toml,
            "docs/guide.md": "# Guide\n",
        }
    )
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(plan)),
            source_dir,
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["status"] == "passed", json.dumps(report, indent=2)
    assert [c["name"] for c in report["checks"]] == ["whitespace", "docs"]
    docs_check = next(c for c in report["checks"] if c["name"] == "docs")
    assert docs_check["status"] == "passed"
    assert native.lychee_argvs == [["--offline", "--no-progress", "docs/guide.md"]]
    asyncio.run(saved.enforce())

    # If the Host adapter ever rejects or blocks with no child checks, never pass silently.
    monkeypatch.setattr(
        real_execution,
        "execute",
        lambda *_args, **_kwargs: {
            "status": "not_executed",
            "reason": "expected_scope_mismatch",
            "exit_code": 2,
            "checks": [],
            "prerequisites": [],
        },
    )
    blocked = asyncio.run(
        collector.execute(
            DocsOnlyNative(),
            MemoryFile(json.dumps(plan)),
            source_dir,
            "3.14",
            "ci-weaver.toml",
        )
    )
    blocked_report = json.loads(asyncio.run(blocked.report()))
    assert blocked_report["status"] == "blocked"
    assert blocked_report["reason"] == "expected_scope_mismatch"
    assert blocked_report["checks"][0]["status"] == "not_executed"
    assert blocked_report["checks"][0]["reason"] == "expected_scope_mismatch"
    with pytest.raises(RuntimeError):
        asyncio.run(blocked.enforce())


def test_external_hygiene_scope_drives_dag_producer_and_dagger_consumption(
    tmp_path, modules, monkeypatch
):
    import shutil

    from engineering_ci import hygiene as real_hygiene
    from engineering_ci import selection as real_selection

    _, collector = modules
    fixture = Path(__file__).resolve().parents[1] / "tests/fixtures/selection-app"
    tach_toml = (fixture / "tach.toml").read_text(encoding="utf-8")
    base_selection = (fixture / "ci-selection.toml").read_text(encoding="utf-8")

    marker_file = tmp_path / "gen_docs_launches.log"
    generated_payload = "# Generated Guide\n"
    gen_script = (
        "import os; from pathlib import Path; "
        f"m = Path({str(marker_file)!r}); "
        "m.write_text((m.read_text(encoding='utf-8') if m.exists() else '') + '1\\n', encoding='utf-8'); "
        "out = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']) / 'docs/generated.md'; "
        "out.parent.mkdir(parents=True, exist_ok=True); "
        f"out.write_text({generated_payload!r}, encoding='utf-8')"
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    selection_text = (
        base_selection
        + "\n[prerequisite_actions.gen_docs]\n"
        + 'type = "command"\n'
        + f"argv = {json.dumps([sys.executable, '-c', gen_script])}\n\n"
        + "[[dependency_edges]]\n"
        + 'producer_ref = { kind = "prerequisite_action", name = "gen_docs" }\n'
        + 'consumer_ref = { kind = "check", name = "docs" }\n'
        + 'dependency_kind = "data"\n'
        + "requires_pass = true\n"
        + 'output_ref = { kind = "file", path = "docs/generated.md" }\n\n'
        + "[[dependency_edges]]\n"
        + 'producer_ref = { kind = "prerequisite_action", name = "gen_docs" }\n'
        + 'consumer_ref = { kind = "execution_report", name = "artifacts" }\n'
        + 'dependency_kind = "data"\n'
        + "requires_pass = true\n"
        + 'output_ref = { kind = "file", path = "docs/generated.md" }\n'
    )
    (repo / "ci-selection.toml").write_text(selection_text, encoding="utf-8")
    (repo / "tach.toml").write_text(tach_toml, encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")

    # Scenario 1: repo default enables docs -> select() includes dependency-only gen_docs;
    # external policy disables docs -> Plan retracts gen_docs and Dagger never launches it.
    hygiene_on_text = (
        'schema_version = 1\nchecks = ["whitespace", "docs"]\n'
        '[lychee]\nexecutable = "lychee"\narguments = ["--offline", "--no-progress"]\n'
    )
    hygiene_off_text = (
        'schema_version = 1\nchecks = ["whitespace"]\n'
        '[lychee]\nexecutable = "lychee"\narguments = ["--offline", "--no-progress"]\n'
    )
    (repo / "ci-hygiene.toml").write_text(hygiene_on_text, encoding="utf-8")
    ext_off = tmp_path / "external-off.toml"
    ext_off.write_text(hygiene_off_text, encoding="utf-8")

    changes = real_selection.ChangeSet(
        root=repo,
        base_ref="base",
        head_ref="head",
        base_commit="1" * 40,
        head_commit="2" * 40,
        tree="a" * 40,
        paths=("docs/guide.md",),
        worktree_dirty=False,
        complete=True,
    )
    cfg = real_selection.load_config(repo / "ci-selection.toml")
    sel_default_on = real_selection.select(changes, cfg, root=repo)
    assert sel_default_on.prerequisites == frozenset({"gen_docs"})
    assert sel_default_on.base_prerequisites == frozenset()

    plan_off = real_selection.plan(
        sel_default_on,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        hygiene_config=real_hygiene.load_config(ext_off),
        hygiene_config_path=ext_off,
    )
    assert plan_off["selection"]["prerequisites"] == []
    assert plan_off["dependency_contract"]["edges"] == []

    class DocsNative(NativeDouble):
        def __init__(self):
            super().__init__()
            self.lychee_argvs = []

        async def _run_git(self, source, argv_tail):
            return {"exit_code": 0, "stdout": "docs/guide.md\0", "stderr": ""}

        async def _run_lychee(self, source, argv_tail):
            self.lychee_argvs.append(list(argv_tail))
            return {"exit_code": 0, "stdout": "ok", "stderr": ""}

    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda cmd, *a, **kw: (
            None if cmd in {"lychee", "git"} else real_which(cmd, *a, **kw)
        ),
    )

    source_off = MemoryDirectory(
        {
            "ci-selection.toml": selection_text,
            "ci-hygiene.toml": hygiene_on_text,
            "tach.toml": tach_toml,
            "docs/guide.md": "# Guide\n",
        }
    )
    native_off = DocsNative()
    saved_off = asyncio.run(
        collector.execute(
            native_off,
            MemoryFile(json.dumps(plan_off)),
            source_off,
            "3.14",
            "ci-weaver.toml",
        )
    )
    report_off = json.loads(asyncio.run(saved_off.report()))
    assert report_off["status"] == "passed", json.dumps(report_off, indent=2)
    assert report_off["prerequisites"] == []
    assert [c["name"] for c in report_off["checks"]] == ["whitespace"]
    assert not marker_file.exists()
    assert native_off.lychee_argvs == []
    asyncio.run(saved_off.enforce())

    # Scenario 2: repo default disables docs -> select() omits gen_docs;
    # external policy enables docs -> Plan activates gen_docs + data edges, and Dagger
    # launches gen_docs once before docs and delivers docs/generated.md.
    (repo / "ci-hygiene.toml").write_text(hygiene_off_text, encoding="utf-8")
    ext_on = tmp_path / "external-on.toml"
    ext_on.write_text(hygiene_on_text, encoding="utf-8")

    sel_default_off = real_selection.select(changes, cfg, root=repo)
    assert sel_default_off.prerequisites == frozenset()
    assert sel_default_off.base_prerequisites == frozenset()

    plan_on = real_selection.plan(
        sel_default_off,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        root=repo,
        hygiene_config=real_hygiene.load_config(ext_on),
        hygiene_config_path=ext_on,
    )
    assert plan_on["selection"]["prerequisites"] == ["gen_docs"]
    assert plan_on["dependency_contract"]["schema_version"] == 2
    assert {
        (e["producer_ref"]["name"], e["consumer_ref"]["kind"])
        for e in plan_on["dependency_contract"]["edges"]
    } == {("gen_docs", "check"), ("gen_docs", "execution_report")}

    source_on = MemoryDirectory(
        {
            "ci-selection.toml": selection_text,
            "ci-hygiene.toml": hygiene_off_text,
            "tach.toml": tach_toml,
            "docs/guide.md": "# Guide\n",
        }
    )
    native_on = DocsNative()
    saved_on = asyncio.run(
        collector.execute(
            native_on,
            MemoryFile(json.dumps(plan_on)),
            source_on,
            "3.14",
            "ci-weaver.toml",
        )
    )
    report_on = json.loads(asyncio.run(saved_on.report()))
    assert report_on["status"] == "passed", json.dumps(report_on, indent=2)
    assert marker_file.read_text(encoding="utf-8").splitlines() == ["1"]
    assert [p["name"] for p in report_on["prerequisites"]] == ["gen_docs"]
    assert report_on["prerequisites"][0]["status"] == "passed"
    assert report_on["source_handoff"]["generated_outputs_delivered"] is True
    docs_check = next(c for c in report_on["checks"] if c["name"] == "docs")
    assert docs_check["status"] == "passed"
    assert [ref["path"] for ref in docs_check["generated_input_refs"]] == [
        "docs/generated.md"
    ]
    assert native_on.lychee_argvs == [
        ["--offline", "--no-progress", "docs/generated.md", "docs/guide.md"]
    ]
    asyncio.run(saved_on.enforce())


def test_pr103_pr108_converged_dagger_profile_chain(modules, tmp_path):
    import shutil

    from _git_repo import FakeRunner
    from _git_repo import git_stdout as run
    from test_reconciliation import _attach_effective_profile_policy

    from engineering_ci import check_contract, execution, expected_checks, selection

    _result, collector = modules
    fixture = Path(__file__).resolve().parents[1] / "tests/fixtures/selection-app"
    repo = tmp_path / "repo"
    shutil.copytree(fixture, repo)
    run(repo, "init", "-q", "-b", "main")
    run(repo, "config", "user.email", "dagger@example.invalid")
    run(repo, "config", "user.name", "Dagger Test")
    run(repo, "config", "core.autocrlf", "false")
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", "init")
    base = run(repo, "rev-parse", "HEAD").strip()

    declared = ["whitespace", "forwarding"]
    prof_ref = check_contract.profile_ref("eci/default", "1.0.0")
    cfg_path = repo / "ci-selection.toml"
    rules = expected_checks.governed_domain_rules(repo, config_path=cfg_path)
    profile = expected_checks.build_effective_profile(
        profile_ref=prof_ref,
        profile_revision="rev-pr103-108",
        approval_source="governance-signed",
        effective_at="2026-11-16T00:00:00Z",
        evaluated_at="2026-11-16T00:00:00Z",
        context="commit",
        action="commit",
        target="HEAD",
        declared_checks=declared,
        required_obligations=[
            {"obligation_ref": f"req-{n}", "check_names": [n]} for n in declared
        ],
        governed_rules=rules,
        domain_complete=True,
        authority_verified=True,
    )
    cfg = _attach_effective_profile_policy(cfg_path, profile)
    (repo / "docs/guide.md").write_text("# updated\n", encoding="utf-8")
    (repo / "src/pkg/mod.py").write_text("VALUE = 77\n", encoding="utf-8")
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", "change")

    cs = selection.changeset(repo, base=base, head="HEAD", mode="commit")
    sel = selection.select(cs, cfg, root=repo)
    plan = selection.plan(
        sel,
        config=cfg,
        config_path=cfg_path,
        root=repo,
        effective_profile=profile,
    )
    # Simulate exporting the target tree into an isolated Dagger scratch directory
    # where the original absolute repo_root path is outside exported_dir:
    exported_dir = tmp_path / "dagger_export"
    shutil.copytree(repo, exported_dir, ignore=shutil.ignore_patterns(".git"))

    rel_plan = collector._plan_with_repo_relative_configs(plan)
    assert rel_plan["inputs"]["config"]["path"] == "ci-selection.toml"
    verified = execution._profile_reference(
        rel_plan, root=exported_dir, execution_context="dagger_export"
    )
    assert verified == prof_ref

    selected_checks = [
        c for c in plan["check_scope"] if c.get("status") in {"selected", "unknown"}
    ]
    assert selected_checks
    host_plan = collector._host_adapter_plan(plan, selected_checks)
    assert "expected_checks" not in host_plan
    assert (
        execution._profile_reference(
            host_plan, root=exported_dir, execution_context="dagger_export"
        )
        is None
    )
    entry = execution.run_host_check(
        host_plan,
        selected_checks[0],
        root=exported_dir,
        runner=FakeRunner(),
        execution_context="dagger_export",
        profile_ref=verified,
    )
    assert entry["native_result"]["check"]["profile_ref"] == prof_ref
    assert entry["plan_authorized"] is True

    # Tampering config on exported_dir or dropping source_tree_id fails closed:
    tampered_dir = tmp_path / "dagger_tampered"
    shutil.copytree(exported_dir, tampered_dir)
    (tampered_dir / "ci-selection.toml").write_text(
        (tampered_dir / "ci-selection.toml").read_text(encoding="utf-8")
        + "\n# tampered\n",
        encoding="utf-8",
    )
    assert (
        execution._profile_reference(
            rel_plan, root=tampered_dir, execution_context="dagger_export"
        )
        is None
    )
    no_tree_plan = json.loads(json.dumps(rel_plan))
    no_tree_plan["git"]["source_tree_id"] = None
    assert (
        execution._profile_reference(
            no_tree_plan, root=exported_dir, execution_context="dagger_export"
        )
        is None
    )


class _ContractTestContainer:
    """A labelled double; only the real adapter/contract runs in these tests."""

    def __init__(self, owner, *, metadata=False):
        self.owner = owner
        self.metadata = metadata

    def with_exec(self, command, **kwargs):
        if "unittest" in command:
            self.owner.test_invocations += 1
        return _ContractTestContainer(self.owner, metadata="-c" in command)

    async def exit_code(self):
        return 0

    async def stdout(self):
        if self.metadata:
            return json.dumps({"executable": "python", "tool_version": "3.14"})
        return "controlled test output"

    async def stderr(self):
        return ""


def _completed_pytest_observation(exit_code):
    return {
        "selection_invocation": {
            "launch": {
                "status": "completed",
                "outer_exit_code": exit_code,
                "native_exit_code": exit_code,
            }
        }
    }


class _ContractNativeDouble:
    def __init__(self, collector):
        self.adapter = __import__(
            collector.__package__ + ".native_results", fromlist=["weaver_result"]
        )
        self.test_invocations = 0
        self.weaver_invocations = 0
        self.consumer_sources = {}

    def _uv_container(self, source, version):
        self.consumer_sources["tests"] = source
        return _ContractTestContainer(self)

    async def _run_pytest(self, source, version, target, *, _targets):
        self.test_invocations += 1
        self.consumer_sources["tests"] = source
        return types.SimpleNamespace(
            exit_code=0,
            report=_completed_pytest_observation(0),
            output="controlled pytest output",
            stderr="",
            xml="<testsuite/>",
            container=_ContractTestContainer(self),
        )

    def _pytest_bundle(self, execution):
        return MemoryDirectory({"junit.xml": execution.xml, "exit-code.txt": "0\n"})

    async def _weaver_execution(self, source, kind, config, **kwargs):
        self.weaver_invocations += 1
        self.consumer_sources["weaver"] = source
        stages = ("registry-check", "registry-package", "registry-local-check")
        raw = {
            "name": "weaver_" + kind,
            "status": "passed",
            "exit_code": 0,
            "gate_exit_code": 0,
            "baseline_required": False,
            "version": weaver_tool.VERSION,
            "tool_asset_sha256": weaver_tool.LINUX_SHA256,
            "source_digest": await source.digest(),
            "inputs": {"config_sha256": "c" * 64},
            "commands": [
                {
                    "argv": ["weaver", "registry", "check"],
                    "exit_code": 0,
                    "stdout": stage + ".stdout",
                    "stderr": stage + ".stderr",
                }
                for stage in stages
            ],
        }
        files = MemoryDirectory(
            {
                "report.json": json.dumps(raw),
                **{
                    stage + suffix: "controlled native output"
                    for stage in stages
                    for suffix in (".stdout", ".stderr")
                },
            }
        )
        return await self.adapter.weaver_result(files, source, kind, **kwargs)


def _plan_git_identity(snapshot):
    return {
        "snapshot": snapshot,
        **(
            {
                "execution_tree": "a" * 40,
                "head_commit": "b" * 40,
                "index_tree": "a" * 40,
            }
            if snapshot != "worktree"
            else {}
        ),
    }


@pytest.mark.parametrize(
    "module_name",
    [
        "selection",
        "execution",
        "_io",
        "_paths",
        "git_source",
        "source_inventory",
        "ci_check_inputs",
    ],
)
def test_dagger_pytest_implementation_digest_tracks_shared_source_proof(
    modules, monkeypatch, tmp_path, module_name
):
    _, collector = modules
    adapter = _ContractNativeDouble(collector).adapter
    module = importlib.import_module("engineering_ci." + module_name)
    source = Path(module.__file__)
    original, original_sources = adapter.implementation("tests")
    name = f"engineering_ci/{module_name}.py"
    assert original_sources[name] == hashlib.sha256(source.read_bytes()).hexdigest()

    altered = tmp_path / source.name
    altered.write_bytes(source.read_bytes() + b"\n# proof implementation change\n")
    monkeypatch.setattr(module, "__file__", str(altered))
    changed, changed_sources = adapter.implementation("tests")
    assert changed["implementation_sha256"] != original["implementation_sha256"]
    assert changed_sources[name] == hashlib.sha256(altered.read_bytes()).hexdigest()
    assert {
        key for key in original_sources if original_sources[key] != changed_sources[key]
    } == {name}
    definition = check_contract.definition_for("pytest")
    check = {
        "check_id": definition.check_id,
        "definition_version": definition.definition_version,
    }
    approved = {**check, **original}
    policy = {"approved_implementations": [approved]}
    assert admission._approved_implementation(policy, check, original) == approved
    assert admission._approved_implementation(policy, check, changed) is None


def test_dagger_retains_native_exit_if_implementation_changes(
    modules, monkeypatch, tmp_path
):
    _, collector = modules
    helper = tmp_path / "_paths.py"
    helper.write_bytes(Path(_paths.__file__).read_bytes())
    monkeypatch.setattr(_paths, "__file__", str(helper))

    class ChangedImplementation(_ContractNativeDouble):
        async def _run_pytest(self, source, version, target, *, _targets):
            result = await super()._run_pytest(
                source, version, target, _targets=_targets
            )
            with helper.open("ab") as stream:
                stream.write(b"\n# source changed during native pytest\n")
            return result

    native = ChangedImplementation(collector)
    result, _ = asyncio.run(
        collector._tests(
            native, MemoryDirectory(), ["tests.test_native"], "pytest", "3.14"
        )
    )
    item = result["tests"]
    assert native.test_invocations == 1
    assert item["native_result"]["native_exit_code"] == 0
    assert item["implementation_observation"] == "changed_during_execution"
    with pytest.raises(
        admission._EvidenceFailure, match="verification_implementation_missing"
    ):
        admission._implementation(item)


def _assert_native_source_identity(report, git):
    for check in report["checks"]:
        for result in check.get("native_results") or ():
            check_contract.validate_result(result)
            source = result["source_ref"]
            assert source["snapshot"] == git["snapshot"]
            assert source.get("declared_target_tree") == git.get("execution_tree")
            assert source.get("head_commit") == git.get("head_commit")
            assert source.get("index_tree") == git.get("index_tree")
            assert source["actual_execution_source"] == "dagger_directory"
            assert source["binding_status"] == (
                "identity_only" if git.get("execution_tree") else "unknown"
            )
            assert source["scope_kind"] == "changed_paths"
            assert source["verified_input_scope"] == []
            assert "content_digest" not in source
            assert result["result_origin"] == "dagger"
    assert report["source_binding_verified"] == "unknown"
    assert report["trusted"] is False


@pytest.mark.parametrize("snapshot", ["worktree", "index", "commit"])
@pytest.mark.parametrize("framework", ["unittest", "pytest"])
def test_policy_only_native_results_keep_plan_git_identity(
    modules, snapshot, framework
):
    _, collector = modules
    plan = _v2_dagger_plan(edges=[], prerequisites=[], actions={})
    plan["git"] = _plan_git_identity(snapshot)
    plan["selection"]["framework"] = framework
    native = _ContractNativeDouble(collector)
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(plan)),
            MemoryDirectory(),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["status"] == "passed", report
    _assert_native_source_identity(report, plan["git"])
    assert native.test_invocations == native.weaver_invocations == 1
    asyncio.run(saved.enforce())
    assert native.test_invocations == native.weaver_invocations == 1


@pytest.mark.parametrize(
    "snapshot,bad_consumer",
    [
        ("worktree", None),
        ("index", None),
        ("commit", None),
        ("index", "tests"),
        ("index", "weaver"),
    ],
)
@pytest.mark.parametrize("framework", ["unittest", "pytest"])
def test_dag_generated_refs_are_bound_before_native_result_identity(
    modules, snapshot, bad_consumer, framework
):
    _, collector = modules
    data = b"controlled generated input"
    paths = {
        "tests": "generated/test-input.txt",
        "weaver": "generated/registry-input.txt",
    }
    writer = (
        "import os; from pathlib import Path; r=Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']); "
        "(r/'generated').mkdir(); "
        + "; ".join(f"(r/{path!r}).write_bytes({data!r})" for path in paths.values())
    )
    actions = {"generate": {"type": "command", "argv": [sys.executable, "-c", writer]}}
    edges = [
        {
            "producer_ref": {"kind": "prerequisite_action", "name": "generate"},
            "consumer_ref": {"kind": "tests"}
            if consumer == "tests"
            else {"kind": "check", "name": "weaver_registry"},
            "dependency_kind": "data",
            "requires_pass": True,
            "output_ref": {
                "kind": "file",
                "path": path,
                "sha256": "f" * 64
                if consumer == bad_consumer
                else hashlib.sha256(data).hexdigest(),
            },
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("generate"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        }
        for consumer, path in paths.items()
    ]
    plan = _v2_dagger_plan(edges=edges, prerequisites=["generate"], actions=actions)
    plan["git"] = _plan_git_identity(snapshot)
    plan["selection"]["framework"] = framework
    native = _ContractNativeDouble(collector)
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(plan)),
            MemoryDirectory(),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    _assert_native_source_identity(report, plan["git"])
    consumers = {"tests": report["tests"], "weaver": report["checks"][0]}
    for consumer, item in consumers.items():
        if consumer == bad_consumer:
            assert item["status"] == "not_executed"
            assert item["reason"] == "data_artifact_digest_mismatch"
            assert not item.get("native_results")
            continue
        expected = {
            "kind": "generated_input",
            "input_kind": "file",
            "producer_ref": {"kind": "prerequisite_action", "name": "generate"},
            "path": paths[consumer],
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        assert native.consumer_sources[consumer].files[paths[consumer]] == data
        assert item["generated_input_refs"] == [expected]
        for result in item["native_results"]:
            assert [
                ref for ref in result["input_refs"] if ref["kind"] == "generated_input"
            ] == [expected]
            check_contract.validate_result(result)
    assert native.test_invocations == int(bad_consumer != "tests")
    assert native.weaver_invocations == int(bad_consumer != "weaver")
    if bad_consumer is None:
        assert report["status"] == "passed", report
        asyncio.run(saved.enforce())
    else:
        assert report["status"] == "blocked", report
        with pytest.raises(RuntimeError):
            asyncio.run(saved.enforce())


@pytest.mark.parametrize("snapshot", ["worktree", "commit"])
def test_dagger_plan_execution_producer_artifact_handoff_reaches_resolution(
    modules, tmp_path, snapshot
):
    from _git_repo import git_stdout as run
    from test_reconciliation import make_observation, make_routing

    from engineering_ci import execution, hygiene, reconciliation, selection

    _result, collector = modules
    gen_file = "scripts/generated.sh"
    gen_file_bytes = b"#!/bin/sh\necho dagger-file\n"
    gen_file_sha = hashlib.sha256(gen_file_bytes).hexdigest()

    gen_dir = "scripts/generated_dir"
    dir_stage = tmp_path / "dir_stage"
    (dir_stage / "sub").mkdir(parents=True)
    (dir_stage / "empty_subdir").mkdir()
    (dir_stage / "sub/helper.sh").write_bytes(b"#!/bin/sh\necho dagger-dir\n")
    gen_dir_sha = execution.artifact_directory_id(dir_stage)

    emit_script = tmp_path / "emit.py"
    emit_script.write_text(
        f"""\
import os
from pathlib import Path

root = Path(os.environ["ENGINEERING_CI_ARTIFACT_DIR"])
(root / {gen_file!r}).parent.mkdir(parents=True, exist_ok=True)
(root / {gen_file!r}).write_bytes({gen_file_bytes!r})
(root / {gen_dir!r} / "sub").mkdir(parents=True, exist_ok=True)
(root / {gen_dir!r} / "empty_subdir").mkdir(parents=True, exist_ok=True)
(root / {gen_dir!r} / "sub/helper.sh").write_bytes(b"#!/bin/sh\\necho dagger-dir\\n")
""",
        encoding="utf-8",
    )

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "scripts").mkdir()
    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n[[modules]]\npath = "src"\ndepends_on = []\n',
        encoding="utf-8",
        newline="\n",
    )
    (repo / "ci-selection.toml").write_text(
        f"""\
schema_version = 1
checks = ["shellcheck"]

[[non_code_rules]]
prefix = "scripts/"
tests = []
reason = "shell scripts"

[prerequisite_actions.generate]
type = "command"
argv = {json.dumps([sys.executable, str(emit_script)])}

[[dependency_edges]]
producer_ref = {{ kind = "prerequisite_action", name = "generate" }}
consumer_ref = {{ kind = "check", name = "shellcheck" }}
dependency_kind = "data"
requires_pass = true
output_ref = {{ kind = "file", path = "{gen_file}", sha256 = "{gen_file_sha}" }}

[[dependency_edges]]
producer_ref = {{ kind = "prerequisite_action", name = "generate" }}
consumer_ref = {{ kind = "check", name = "shellcheck" }}
dependency_kind = "data"
requires_pass = true
output_ref = {{ kind = "directory", path = "{gen_dir}", sha256 = "{gen_dir_sha}" }}
""",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "ci-hygiene.toml").write_text(
        'schema_version = 1\nchecks = ["forwarding"]\n',
        encoding="utf-8",
        newline="\n",
    )
    (repo / "scripts/check.sh").write_text(
        "#!/bin/sh\necho repo-script\n", encoding="utf-8", newline="\n"
    )
    (repo / "src/mod.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    run(repo, "init", "-q", "-b", "main")
    run(repo, "config", "user.email", "dagger86@example.invalid")
    run(repo, "config", "user.name", "Dagger 86 Test")
    run(repo, "config", "core.autocrlf", "false")
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", "init")
    head = run(repo, "rev-parse", "HEAD").strip()

    cfg = selection.load_config(repo / "ci-selection.toml")
    hyg = hygiene.load_config(repo / "ci-hygiene.toml")
    cs = selection.ChangeSet(
        root=repo,
        base_ref="origin/main",
        head_ref="HEAD",
        base_commit=head,
        head_commit=head,
        tree=run(repo, "rev-parse", "HEAD^{tree}").strip(),
        paths=("scripts/check.sh",),
        worktree_dirty=False,
        complete=True,
        snapshot=snapshot,
    )
    sel = selection.select(cs, cfg, root=repo)
    plan_doc = selection.plan(
        sel,
        config=cfg,
        config_path=repo / "ci-selection.toml",
        hygiene_config=hyg,
        hygiene_config_path=repo / "ci-hygiene.toml",
        root=repo,
    )

    source_tree = MemoryDirectory(
        {
            "ci-selection.toml": (repo / "ci-selection.toml").read_bytes(),
            "ci-hygiene.toml": (repo / "ci-hygiene.toml").read_bytes(),
            "tach.toml": (repo / "tach.toml").read_bytes(),
            "scripts/check.sh": (repo / "scripts/check.sh").read_bytes(),
            "src/mod.py": (repo / "src/mod.py").read_bytes(),
        }
    )
    saved = asyncio.run(
        collector.execute(
            NativeDouble(),
            MemoryFile(json.dumps(plan_doc)),
            source_tree,
            "3.14",
            "ci-weaver.toml",
            run_ref="dag-run",
            attempt_ref="3",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["status"] == "passed", json.dumps(
        [
            (c.get("name"), c.get("status"), c.get("reason"), c.get("stderr"))
            for c in report["checks"]
        ]
    )
    handoff = report["producer_artifact_handoff"]
    assert handoff["execution_context"] == "dagger_export"
    assert handoff["execution_identity"]["run_ref"] == "dag-run"
    assert handoff["execution_identity"]["attempt_ref"] == "3"
    assert len(handoff["artifacts"]) == 2

    exported = tmp_path / "exported_dagger_artifacts"
    asyncio.run(saved.artifacts.export(exported))
    assert (exported / "produced/prerequisite_action/generate" / gen_file).is_file()
    assert (
        exported / "produced/prerequisite_action/generate" / gen_dir / "empty_subdir"
    ).is_dir()

    authority = execution.producer_artifact_authority_from_execution(
        plan_doc,
        report,
        bundle_root=exported,
        allowed_checks={"shellcheck"},
        expected_run_ref="dag-run",
        expected_attempt_ref="3",
    )

    resolution = execution.build_source_resolution(
        plan_doc,
        "shellcheck",
        root=repo,
        producer_artifact_handoff=handoff,
        producer_artifacts_dir=exported,
        producer_artifact_authority=authority,
        expected_run_ref="dag-run",
        expected_attempt_ref="3",
    )
    assert resolution["producer_artifact_handoff_id"] == handoff["handoff_digest"]
    assert resolution["producer_execution_identity"]["run_ref"] == "dag-run"
    assert resolution["producer_execution_identity"]["attempt_ref"] == "3"
    assert {
        (ref["kind"], ref["input_kind"], ref["path"])
        for ref in resolution["input_refs"]
        if ref.get("kind") == "generated_input"
    } == {
        ("generated_input", "file", gen_file),
        ("generated_input", "directory", gen_dir),
    }
    native = next(
        row["native_result"] for row in report["checks"] if row["name"] == "shellcheck"
    )
    assert resolution["source_ref"] == native["source_ref"]
    expected = plan_doc["expected_checks"]
    exp_entry = next(
        item for item in expected["checks"] if item["name"] == "shellcheck"
    )
    rec = reconciliation.reconcile_expected_results(
        expected,
        routing=[
            make_routing(
                exp_entry,
                run_ref="dag-run",
                attempt_ref="3",
                runner_ref=native["runner_ref"],
            )
        ],
        resolutions=[resolution],
        observations=[
            make_observation(
                "job-1",
                [native],
                run_ref="dag-run",
                attempt_ref="3",
                runner_ref=native["runner_ref"],
            )
        ],
    )
    rec_entry = next(item for item in rec["entries"] if item["name"] == "shellcheck")
    if snapshot == "commit":
        assert resolution["source_ref"]["scope_kind"] == "check_input_closure"
        assert resolution["source_ref"]["binding_status"] == "content_digest"
        assert rec_entry["binding_status"] == "matched"
        assert rec_entry["native_status"] == "passed"
        assert rec_entry["native_satisfaction"]["status"] == "satisfied"
    else:
        assert resolution["source_ref"]["scope_kind"] == "changed_paths"
        assert rec_entry["binding_status"] == "unknown"
        assert rec_entry["reason"] == "expected_source_scope_insufficient"

    omitted_attempt = execution.evaluate_source_resolution(
        plan_doc,
        "shellcheck",
        root=repo,
        producer_artifact_handoff=handoff,
        producer_artifacts_dir=exported,
        producer_artifact_authority=authority,
    )
    assert omitted_attempt["resolution_status"] == "unverified"
    assert omitted_attempt["reason"] == "producer_handoff_attempt_unverified"

    (
        exported / "produced/prerequisite_action/generate" / gen_dir / "empty_subdir"
    ).rmdir()
    truncated = execution.evaluate_source_resolution(
        plan_doc,
        "shellcheck",
        root=repo,
        producer_artifact_handoff=handoff,
        producer_artifacts_dir=exported,
        producer_artifact_authority=authority,
        expected_run_ref="dag-run",
        expected_attempt_ref="3",
    )
    assert truncated["resolution_status"] == "contradicted"
    assert truncated["reason"] == "producer_directory_truncated"
    rec_trunc = reconciliation.reconcile_expected_results(
        expected,
        routing=[
            make_routing(
                exp_entry,
                run_ref="dag-run",
                attempt_ref="3",
                runner_ref=native["runner_ref"],
            )
        ],
        resolutions=[truncated],
        observations=[
            make_observation(
                "job-1",
                [native],
                run_ref="dag-run",
                attempt_ref="3",
                runner_ref=native["runner_ref"],
            )
        ],
    )
    trunc_entry = next(
        item for item in rec_trunc["entries"] if item["name"] == "shellcheck"
    )
    assert trunc_entry["binding_status"] == "insufficient"
    assert trunc_entry["reason"] == "producer_directory_truncated"
    assert trunc_entry["native_status"] == "passed"


def test_dagger_index_separates_identity_only_from_source_bound_host_checks(
    modules, tmp_path
):
    from engineering_ci import plan_contract
    from engineering_ci import selection as real_selection

    _, collector = modules
    sources_text = (
        'schema_version = 1\nmanifest = "data/catalog/manifest.json"\n'
        'acquired_roots = ["data/acquired"]\n'
        "exempt_paths = []\nenvironment_prefixes = []\n"
        "require_text_unset = false\n"
    )
    acquired_bytes = b"v1\n"
    manifest_text = (
        json.dumps(
            [
                {
                    "path": "data/acquired/a.bin",
                    "sha256": hashlib.sha256(acquired_bytes).hexdigest(),
                    "size_bytes": len(acquired_bytes),
                }
            ]
        )
        + "\n"
    )
    src = tmp_path / "src"
    raw_files = {
        "ci-sources.toml": sources_text.encode("utf-8"),
        "data/acquired/a.bin": acquired_bytes,
        "data/catalog/manifest.json": manifest_text.encode("utf-8"),
    }
    for rel, raw in raw_files.items():
        target = src / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

    verified_source_tree_id = real_selection.directory_content_id(src, version=2)
    tree_hex = "a" * 40
    base_plan = _v2_dagger_plan(
        edges=[],
        prerequisites=[],
        actions={},
        tests=("tests.controlled",),
        checks=("source",),
    )
    base_plan["git"] = {
        "base_ref": "HEAD",
        "head_ref": "HEAD",
        "base_commit": "1" * 40,
        "head_commit": "1" * 40,
        "snapshot": "index",
        "execution_tree": tree_hex,
        "index_tree": tree_hex,
        "changed_paths": ["data/acquired/a.bin"],
        "source_tree_id": None,
    }
    base_plan["check_scope"] = [
        {
            "name": "source",
            "status": "selected",
            "inputs": ["data/acquired/a.bin"],
            "reason": "source inputs changed",
        }
    ]
    base_plan["selection"]["check_scope"] = list(base_plan["check_scope"])

    dag_plan = json.loads(json.dumps(base_plan))
    dag_plan["selection"]["prerequisites"] = ["prep"]
    dag_plan["prerequisite_actions"] = {
        "prep": {
            "type": "command",
            "argv": [sys.executable, "-c", "pass"],
        }
    }
    dag_plan["dependency_contract"] = plan_contract.graph_contract(
        [
            {
                "producer_ref": {"kind": "prerequisite_action", "name": "prep"},
                "consumer_ref": {"kind": "check", "name": "source"},
                "dependency_kind": "pre_execution_pass",
                "requires_pass": True,
                "output_ref": None,
                "source_binding_ref": "git",
                "declaration_ref": _v2_decl("prep"),
                "execution_phase": "pre_execution",
                "resolution": "resolved",
                "unresolved_reason": None,
            }
        ]
    )

    class SimpleNative(NativeDouble):
        async def exit_code(self):
            self.calls.append("tests")
            return 0

    for variant in (base_plan, dag_plan):
        native = SimpleNative()
        saved = asyncio.run(
            collector.execute(
                native,
                MemoryFile(json.dumps(variant)),
                MemoryDirectory(raw_files),
                "3.14",
                "ci-weaver.toml",
            )
        )
        report = json.loads(asyncio.run(saved.report()))
        assert report["status"] == "blocked", (report.get("reason"), report)
        assert report["exit_code"] == 5, report
        assert report["reason"] == "dagger_export_index_source_unverified", report
        assert report["source_tree_verified"] == "not_requested"
        src_check = next(c for c in report["checks"] if c["name"] == "source")
        assert src_check["status"] == "not_executed"
        assert src_check["reason"] == "dagger_export_index_source_unverified"

        verified = json.loads(json.dumps(variant))
        verified["git"]["source_tree_id"] = verified_source_tree_id
        verified["git"]["source_tree_id_version"] = 2
        native_ok = SimpleNative()
        saved_ok = asyncio.run(
            collector.execute(
                native_ok,
                MemoryFile(json.dumps(verified)),
                MemoryDirectory(raw_files),
                "3.14",
                "ci-weaver.toml",
            )
        )
        ok_report = json.loads(asyncio.run(saved_ok.report()))
        assert ok_report["status"] == "passed", (
            ok_report.get("reason"),
            ok_report.get("checks"),
        )
        assert ok_report["exit_code"] == 0, ok_report
        assert ok_report["source_tree_verified"] == "verified"
        src_ok = next(c for c in ok_report["checks"] if c["name"] == "source")
        assert src_ok["status"] == "passed"


def test_dagger_index_identity_conflicts_still_refuse_early(modules, tmp_path):
    from engineering_ci import plan_contract
    from engineering_ci import selection as real_selection

    _, collector = modules
    base = {
        "kind": plan_contract.PLAN_KIND,
        "schema_version": 2,
        "generator": {"config_sha256": "a" * 64},
        "git": {
            "snapshot": "index",
            "execution_tree": "a" * 40,
            "index_tree": "b" * 40,
            "source_tree_id": None,
        },
        "selection": {"tests": ["tests.controlled"]},
        "dependency_contract": plan_contract.graph_contract([]),
    }
    native = NativeDouble()
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(base)),
            MemoryDirectory({"ci-selection.toml": "# clean\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["status"] == "not_executed"
    assert report["reason"] == "index_source_identity_mismatch"
    assert report["exit_code"] == 2
    assert native.calls == []

    missing_exec = json.loads(json.dumps(base))
    missing_exec["git"] = {
        "snapshot": "index",
        "execution_tree": None,
        "index_tree": None,
        "source_tree_id": "c" * 64,
    }
    saved_missing = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(missing_exec)),
            MemoryDirectory({"ci-selection.toml": "# clean\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    rep_missing = json.loads(asyncio.run(saved_missing.report()))
    assert rep_missing["status"] == "not_executed"
    assert rep_missing["reason"] == "dagger_export_index_source_unverified"
    assert rep_missing["exit_code"] == 4

    src = tmp_path / "src"
    src.mkdir()
    (src / "ci-selection.toml").write_bytes(b"# clean\n")
    wrong_id = json.loads(json.dumps(base))
    wrong_id["git"] = {
        "snapshot": "index",
        "execution_tree": "a" * 40,
        "index_tree": "a" * 40,
        "source_tree_id": "sha256:" + "0" * 64,
    }
    assert wrong_id["git"]["source_tree_id"] != real_selection.directory_content_id(src)
    saved_wrong = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(wrong_id)),
            MemoryDirectory({"ci-selection.toml": "# clean\n"}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    rep_wrong = json.loads(asyncio.run(saved_wrong.report()))
    assert rep_wrong["status"] == "not_executed"
    assert rep_wrong["reason"] == "source_tree_mismatch"
    assert rep_wrong["exit_code"] == 4


def test_v2_build_data_artifact_reaches_consumer_and_records_filtered_view(modules):
    _, collector = modules
    manifest_bytes = b'{"built":true}\n'
    writer = (
        "import os; from pathlib import Path; "
        "target = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']) / 'build' / 'generated' / 'manifest.json'; "
        "target.parent.mkdir(parents=True, exist_ok=True); "
        "target.write_bytes(b'{\"built\":true}\\n')"
    )
    action = {"type": "command", "argv": [sys.executable, "-c", writer]}
    edge = {
        "producer_ref": {"kind": "prerequisite_action", "name": "gen"},
        "consumer_ref": {"kind": "tests"},
        "dependency_kind": "data",
        "requires_pass": True,
        "output_ref": {"kind": "file", "path": "build/generated/manifest.json"},
        "source_binding_ref": "git",
        "declaration_ref": _v2_decl("gen"),
        "execution_phase": "pre_execution",
        "resolution": "resolved",
        "unresolved_reason": None,
    }
    plan = _v2_dagger_plan(
        edges=[edge],
        prerequisites=["gen"],
        actions={"gen": action},
        checks=["weaver_registry"],
    )

    class Native(NativeDouble):
        def __init__(self):
            super().__init__()
            self.test_source = None

        def _bound_public_source(self, source):
            files, dirs = source._materialize()
            return MemoryDirectory(
                {k: v for k, v in files.items() if not k.startswith(".git/")},
                dirs={d for d in dirs if d != ".git" and not d.startswith(".git/")},
            )

        def _uv_container(self, source, version):
            self.test_source = source
            return self

        async def stdout(self):
            return json.dumps(
                {
                    "executable": sys.executable,
                    "python": "3.14.0",
                    "platform": "linux",
                    "tool_version": "3.14.0",
                }
            )

    native = Native()
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(plan)),
            MemoryDirectory(
                {
                    ".git/HEAD": "ref: refs/heads/main\n",
                    "ci-selection.toml": "# clean\n",
                }
            ),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["status"] == "passed", report
    assert native.test_source.files["build/generated/manifest.json"] == manifest_bytes
    obs = report["tests"]["native_result"]["evidence"]["observation"]
    assert obs["container_source_filtered"] is True
    assert (
        obs["source_directory"]["digest"] != obs["consumed_source_directory"]["digest"]
    )
    assert report["tests"]["native_result"]["evidence"]["source_limit"] == (
        "input_closure_not_proven"
    )


def _filter_source_with_patterns(source_dir, patterns):
    """Apply Dagger-style exclude patterns to a MemoryDirectory."""
    import fnmatch

    files, dirs = source_dir._materialize()

    def excluded(rel):
        parts = rel.split("/")
        for pat in patterns:
            if pat.startswith("**/"):
                sub = pat[3:]
                if any(fnmatch.fnmatchcase(part, sub) for part in parts):
                    return True
                if fnmatch.fnmatchcase(rel, pat) or fnmatch.fnmatchcase(parts[-1], sub):
                    return True
            elif fnmatch.fnmatchcase(parts[0], pat) or fnmatch.fnmatchcase(rel, pat):
                return True
        return False

    return MemoryDirectory(
        {k: v for k, v in files.items() if not excluded(k)},
        dirs={d for d in dirs if not excluded(d)},
    )


def _write_memdir(source_dir, root):
    """Write a MemoryDirectory synchronously onto a temp Path for container probes."""
    files, dirs = source_dir._materialize()
    for rel in sorted(dirs):
        (root / rel).mkdir(parents=True, exist_ok=True)
    for rel, raw in sorted(files.items()):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)


def _make_runtime_unittest_container_class(workspace_root, *, mutate_during_test=None):
    """Run real `python -m unittest` pre-mounted on `workspace_root` without post-exec hashing."""
    import subprocess

    class RuntimeContainer:
        def __init__(
            self,
            *,
            command=None,
            exit_code_val=0,
            stdout_text="",
            stderr_text="",
        ):
            self.command = command
            self.exit_code_val = exit_code_val
            self.stdout_text = stdout_text
            self.stderr_text = stderr_text

        def with_exec(self, command, **kwargs):
            cmd = list(command)
            if "unittest" in cmd:
                target_args = cmd[cmd.index("unittest") + 1 :]
                proc = subprocess.run(
                    [sys.executable, "-m", "unittest", *target_args],
                    cwd=workspace_root,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if mutate_during_test is not None:
                    mutate_during_test(workspace_root)
                return RuntimeContainer(
                    command=cmd,
                    exit_code_val=proc.returncode,
                    stdout_text=proc.stdout,
                    stderr_text=proc.stderr,
                )
            if len(cmd) >= 2 and cmd[-2] == "-c" and "importlib.metadata" in cmd[-1]:
                return RuntimeContainer(
                    command=cmd,
                    exit_code_val=0,
                    stdout_text=json.dumps(
                        {
                            "executable": sys.executable,
                            "python": "3.14.0",
                            "platform": "linux",
                            "tool_version": "3.14.0",
                        }
                    ),
                )
            return RuntimeContainer(command=cmd)

        async def exit_code(self):
            return self.exit_code_val

        async def stdout(self):
            return self.stdout_text

        async def stderr(self):
            return self.stderr_text

    return RuntimeContainer


def test_pre_execution_closure_proof_preserves_verified_and_downgrades_deviations(
    modules, tmp_path
):
    import importlib
    import shutil

    from engineering_ci import selection as real_selection

    _, collector = modules
    tooling = importlib.import_module(collector.__package__ + ".tooling")

    raw_files = {
        ".git/HEAD": b"ref: refs/heads/main\n",
        "ci-selection.toml": (
            b'schema_version = 1\ntests_dir = "tests"\nsrc_root = "src"\nframework = "unittest"\n'
        ),
        "ci-weaver.toml": b"# weaver\n",
        ".env.test": b"APP_ENV=testing\n",
        "config/test.local.toml": b"[service]\nport = 8080\n",
        ".docker/deploy.sh": b"#!/bin/sh\necho ok\n",
        "tests/test_controlled.py": (
            b"import unittest\n"
            b"from pathlib import Path\n\n"
            b"class ControlledTest(unittest.TestCase):\n"
            b"    def test_ok(self):\n"
            b"        self.assertEqual(Path('.env.test').read_bytes(), b'APP_ENV=testing\\n')\n"
        ),
    }
    src = tmp_path / "src"
    for rel, raw in raw_files.items():
        target = src / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

    tree_hex = "a" * 40
    plan = _v2_dagger_plan(
        edges=[],
        prerequisites=[],
        actions={},
        tests=("tests.test_controlled",),
        checks=("weaver_registry",),
    )
    plan["git"] = {
        "base_ref": "HEAD",
        "head_ref": "HEAD",
        "base_commit": "1" * 40,
        "head_commit": "1" * 40,
        "snapshot": "index",
        "execution_tree": tree_hex,
        "index_tree": tree_hex,
        "changed_paths": [".env.test", "config/test.local.toml", ".docker/deploy.sh"],
        "source_tree_id": real_selection.directory_content_id(src, version=2),
        "source_tree_id_version": 2,
    }

    def run_case(
        case_dir,
        *,
        bind_src=src,
        mutate_during_test=None,
        bound_transform=None,
    ):
        ws_root = case_dir / "container_ws"
        ws_root.mkdir(parents=True, exist_ok=True)
        bound_kwarg_seen = []

        class Native:
            def _bound_public_source(self, source):
                filtered = _filter_source_with_patterns(source, tooling.SOURCE_NOISE)
                if bound_transform is not None:
                    return bound_transform(filtered)
                return filtered

            def _uv_container(self, source, version, _bound_source=None):
                bound_kwarg_seen.append(_bound_source is not None)
                mount = (
                    _bound_source
                    if _bound_source is not None
                    else self._bound_public_source(source)
                )
                _write_memdir(mount, ws_root)
                return _make_runtime_unittest_container_class(
                    ws_root, mutate_during_test=mutate_during_test
                )()

            async def weaver_artifacts(self, source, kind, config):
                return MemoryDirectory(
                    {
                        "report.json": json.dumps(
                            {
                                "name": "weaver_registry",
                                "status": "passed",
                                "exit_code": 0,
                            }
                        )
                    }
                )

        case_files = {
            rel: path.read_bytes()
            for path in bind_src.rglob("*")
            if path.is_file()
            for rel in [path.relative_to(bind_src).as_posix()]
        }
        plan_case = json.loads(json.dumps(plan))
        plan_case["git"]["source_tree_id_version"] = 2
        plan_case["git"]["source_tree_id"] = real_selection.directory_content_id(
            bind_src, version=2
        )
        saved = asyncio.run(
            collector.execute(
                Native(),
                MemoryFile(json.dumps(plan_case)),
                MemoryDirectory(case_files),
                "3.14",
                "ci-weaver.toml",
            )
        )
        return json.loads(asyncio.run(saved.report())), bound_kwarg_seen

    # 1. Verified bound source delivers every tree member, isolating only the root
    # Git Context; runtime test writes/edits in workspace AFTER start do not falsify binding.
    def _runtime_side_effects(ws):
        (ws / "runtime_created.log").write_text("runtime output\n", encoding="utf-8")
        (ws / ".env.test").write_bytes(b"APP_ENV=mutated_by_test_after_start\n")

    ok_report, ok_kwargs = run_case(
        tmp_path / "ok", mutate_during_test=_runtime_side_effects
    )
    assert ok_kwargs == [True]
    assert ok_report["status"] == "passed", ok_report
    ok_native = ok_report["tests"]["native_result"]
    ok_obs = ok_native["evidence"]["observation"]
    assert ok_obs["container_source_filtered"] is True
    assert ok_obs["container_source_excludes"] == [".git"]
    assert ok_obs["equivalence_verified_at"] == "pre_execution"
    assert ok_obs["source_equivalence_status"] == "verified_equivalent"
    assert ok_native["source_ref"]["binding_status"] == "content_digest"
    assert ok_native["source_ref"]["scope_kind"] == "source_members"
    assert ok_native["evidence"]["source_limit"] == "input_closure_not_proven"

    # 2. When a consumer view explicitly filters only .git while matching the bound byte
    # tree, pre-execution full-tree closure proof verifies equivalence as verified_equivalent.
    same_src = tmp_path / "same_src"
    shutil.copytree(src, same_src, ignore=shutil.ignore_patterns(".git"))
    same_report, _ = run_case(tmp_path / "identical", bind_src=same_src)
    same_native = same_report["tests"]["native_result"]
    assert same_native["evidence"]["observation"]["container_source_filtered"] is False
    assert (
        same_native["evidence"]["observation"]["source_equivalence_status"]
        == "unfiltered_identical"
    )
    assert same_native["source_ref"] == ok_native["source_ref"]

    src_memdir = MemoryDirectory(
        {
            rel: path.read_bytes()
            for path in src.rglob("*")
            if path.is_file()
            for rel in [path.relative_to(src).as_posix()]
        }
    )
    src_without_git = _filter_source_with_patterns(src_memdir, [".git", ".git/**"])

    class DirectRefusalNative:
        def __init__(self):
            self.invocations = 0

        def _uv_container(self, source, version, _bound_source=None):
            self.invocations += 1
            ws = tmp_path / f"direct_ws_{self.invocations}"
            ws.mkdir(parents=True, exist_ok=True)
            _write_memdir(_bound_source or source, ws)
            return _make_runtime_unittest_container_class(ws)()

    git_filtered_native = DirectRefusalNative()
    git_filtered_plan = json.loads(json.dumps(plan))
    git_filtered_payload, _ = asyncio.run(
        collector._tests(
            git_filtered_native,
            src_memdir,
            ("tests.test_controlled",),
            "unittest",
            "3.14",
            plan=git_filtered_plan,
            binding_root=src,
            consumed_source=src_without_git,
        )
    )
    assert git_filtered_native.invocations == 1
    assert git_filtered_payload["tests"]["exit_code"] == 0
    gf_native = git_filtered_payload["tests"]["native_result"]
    gf_obs = gf_native["evidence"]["observation"]
    assert gf_obs["container_source_filtered"] is True
    assert gf_obs["source_equivalence_status"] == "verified_equivalent"
    assert gf_native["source_ref"] == ok_native["source_ref"]

    # 3. P1-01: Bound tracked fixture under a SOURCE_NOISE directory (.ruff_cache/fixture.txt)
    # actually read by unittest: bare _bound_public_source fails (exit=1), while fixed _tests
    # delivers the verified bound Directory directly (no strip/restore churn) and passes (exit=0).
    fix_src = tmp_path / "fix_src"
    shutil.copytree(src, fix_src)
    (fix_src / ".ruff_cache").mkdir()
    (fix_src / ".ruff_cache/fixture.txt").write_bytes(b"fixture-bound=ok\n")
    (fix_src / "tests/test_controlled.py").write_bytes(
        b"import unittest\n"
        b"from pathlib import Path\n\n"
        b"class ControlledTest(unittest.TestCase):\n"
        b"    def test_ok(self):\n"
        b"        self.assertEqual(Path('.env.test').read_bytes(), b'APP_ENV=testing\\n')\n"
        b"        self.assertEqual(Path('.ruff_cache/fixture.txt').read_bytes(), b'fixture-bound=ok\\n')\n"
    )
    fix_memdir = MemoryDirectory(
        {
            rel: path.read_bytes()
            for path in fix_src.rglob("*")
            if path.is_file()
            for rel in [path.relative_to(fix_src).as_posix()]
        }
    )
    bare_filtered = _filter_source_with_patterns(fix_memdir, tooling.SOURCE_NOISE)
    assert ".ruff_cache/fixture.txt" not in bare_filtered.files
    bare_ws = tmp_path / "bare_ws"
    bare_ws.mkdir()
    _write_memdir(bare_filtered, bare_ws)
    bare_proc = _make_runtime_unittest_container_class(bare_ws)().with_exec(
        ["uv", "run", "--no-sync", "python", "-m", "unittest", "tests.test_controlled"]
    )
    assert bare_proc.exit_code_val == 1
    assert "FileNotFoundError" in bare_proc.stderr_text

    # Unfiltered identical source vs fixed direct bound delivery produce the same exit=0.
    unfiltered_fix_src = tmp_path / "unfiltered_fix_src"
    shutil.copytree(fix_src, unfiltered_fix_src, ignore=shutil.ignore_patterns(".git"))
    unfiltered_report, _ = run_case(
        tmp_path / "unfiltered_fix", bind_src=unfiltered_fix_src
    )
    assert unfiltered_report["tests"]["exit_code"] == 0
    assert (
        unfiltered_report["tests"]["native_result"]["source_ref"]["binding_status"]
        == "content_digest"
    )

    direct_report, direct_kwargs = run_case(tmp_path / "direct_bound", bind_src=fix_src)
    assert direct_kwargs == [True]
    assert direct_report["tests"]["exit_code"] == 0
    direct_native = direct_report["tests"]["native_result"]
    direct_obs = direct_native["evidence"]["observation"]
    assert direct_obs["container_source_filtered"] is True
    assert direct_obs["container_source_excludes"] == [".git"]
    assert "restored_bound_paths" not in direct_obs
    assert direct_obs["source_equivalence_status"] == "verified_equivalent"
    assert direct_native["source_ref"]["binding_status"] == "content_digest"
    assert direct_native["source_ref"]["scope_kind"] == "source_members"
    assert (
        ".ruff_cache/fixture.txt" in direct_native["source_ref"]["verified_input_scope"]
    )

    # Known missing bound input refuses BEFORE running unittest (no synthetic exit=1).
    fix_plan = json.loads(json.dumps(plan))
    fix_plan["git"]["source_tree_id_version"] = 2
    fix_plan["git"]["source_tree_id"] = real_selection.directory_content_id(
        fix_src, version=2
    )
    miss_native = DirectRefusalNative()
    miss_payload, miss_files = asyncio.run(
        collector._tests(
            miss_native,
            fix_memdir,
            ("tests.test_controlled",),
            "unittest",
            "3.14",
            plan=fix_plan,
            binding_root=fix_src,
            consumed_source=bare_filtered,
        )
    )
    assert miss_native.invocations == 0
    miss_tests = miss_payload["tests"]
    assert miss_tests["status"] == "not_executed"
    assert miss_tests["exit_code"] is None
    assert miss_tests["reason"] == "missing_bound_inputs"
    assert miss_tests["check_contract"]["status"] == "not_started"
    assert miss_tests["native_results"] == []
    assert miss_tests["source_delivery"]["source_equivalence_status"] == (
        "missing_bound_inputs"
    )
    assert miss_tests["source_delivery"]["missing_bound_paths"] == [
        ".ruff_cache/fixture.txt"
    ]
    miss_delivery = json.loads(
        asyncio.run(miss_files.file("source-delivery.json").contents())
    )
    assert miss_delivery["missing_bound_paths"] == [".ruff_cache/fixture.txt"]
    miss_agg = collector._aggregate(
        {
            "tests": miss_tests,
            "checks": [],
            "prerequisites": [],
            "targets": ["tests.test_controlled"],
        }
    )
    assert miss_agg["status"] == "blocked"
    assert miss_agg["exit_code"] == 5
    assert miss_agg["reason"] == "missing_bound_inputs"

    # 4. Unexpected extra or tampered pre-exec input in consumed_source ->
    # refuses BEFORE test execution with not_executed and exact diff paths.
    extra_native = DirectRefusalNative()
    extra_payload, _ = asyncio.run(
        collector._tests(
            extra_native,
            src_memdir,
            ("tests.test_controlled",),
            "unittest",
            "3.14",
            plan=json.loads(json.dumps(plan)),
            binding_root=src,
            consumed_source=src_memdir.with_new_file(
                "unexpected_extra.txt", b"extra pre-exec\n"
            ),
        )
    )
    assert extra_native.invocations == 0
    extra_tests = extra_payload["tests"]
    assert extra_tests["status"] == "not_executed"
    assert extra_tests["exit_code"] is None
    assert extra_tests["reason"] == "unexpected_bound_inputs"
    assert extra_tests["check_contract"]["status"] == "not_started"
    assert extra_tests["native_results"] == []
    assert extra_tests["source_delivery"]["unexpected_bound_paths"] == [
        "unexpected_extra.txt"
    ]

    mismatch_native = DirectRefusalNative()
    mismatch_payload, _ = asyncio.run(
        collector._tests(
            mismatch_native,
            src_memdir,
            ("tests.test_controlled",),
            "unittest",
            "3.14",
            plan=json.loads(json.dumps(plan)),
            binding_root=src,
            consumed_source=src_memdir.with_new_file(
                ".env.test", b"APP_ENV=tampered\n"
            ),
        )
    )
    assert mismatch_native.invocations == 0
    assert mismatch_payload["tests"]["status"] == "not_executed"
    assert mismatch_payload["tests"]["exit_code"] is None
    assert mismatch_payload["tests"]["reason"] == "mismatched_bound_inputs"
    assert mismatch_payload["tests"]["source_delivery"]["mismatched_bound_paths"] == [
        ".env.test"
    ]


def test_v2_data_overlay_applies_after_source_noise_filtering_and_preserves_env_and_local_toml(
    modules, tmp_path
):
    import importlib

    _, collector = modules
    tooling = importlib.import_module(collector.__package__ + ".tooling")
    env_bytes = b"APP_ENV=overlay\n"
    local_bytes = b"[overlay]\nport = 9090\n"
    cache_overlay_bytes = b"overlay-must-survive\n"

    writer = (
        "import os; from pathlib import Path; "
        "root = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']); "
        "(root / '.env.test').write_bytes(b'APP_ENV=overlay\\n'); "
        "(root / 'config').mkdir(parents=True, exist_ok=True); "
        "(root / 'config' / 'generated.local.toml').write_bytes(b'[overlay]\\nport = 9090\\n'); "
        "(root / '.ruff_cache').mkdir(parents=True, exist_ok=True); "
        "(root / '.ruff_cache' / 'generated-data.txt').write_bytes(b'overlay-must-survive\\n')"
    )
    action = {"type": "command", "argv": [sys.executable, "-c", writer]}
    edges = [
        {
            "producer_ref": {"kind": "prerequisite_action", "name": "gen"},
            "consumer_ref": {"kind": "tests"},
            "dependency_kind": "data",
            "requires_pass": True,
            "output_ref": {"kind": "file", "path": rel},
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("gen"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        }
        for rel in (
            ".env.test",
            "config/generated.local.toml",
            ".ruff_cache/generated-data.txt",
        )
    ]
    plan = _v2_dagger_plan(
        edges=edges,
        prerequisites=["gen"],
        actions={"gen": action},
        tests=("tests.test_overlay_unit",),
        checks=("weaver_registry",),
    )

    ws_root = tmp_path / "unittest_ws"
    ws_root.mkdir(parents=True, exist_ok=True)

    class Native:
        def __init__(self):
            self.test_source = None
            self.bound_kwarg_passed = False

        def _bound_public_source(self, source):
            return _filter_source_with_patterns(source, tooling.SOURCE_NOISE)

        # Mirrors real EngineeringCi._uv_container: omits _bound_source -> second filter runs!
        def _uv_container(self, source, version, _bound_source=None):
            self.bound_kwarg_passed = _bound_source is not None
            mounted = (
                _bound_source
                if _bound_source is not None
                else self._bound_public_source(source)
            )
            self.test_source = mounted
            _write_memdir(mounted, ws_root)
            return _make_runtime_unittest_container_class(ws_root)()

        async def weaver_artifacts(self, source, kind, config):
            return MemoryDirectory(
                {
                    "report.json": json.dumps(
                        {
                            "name": "weaver_registry",
                            "status": "passed",
                            "exit_code": 0,
                        }
                    )
                }
            )

    native = Native()
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(plan)),
            MemoryDirectory(
                {
                    ".git/HEAD": b"ref: refs/heads/main\n",
                    "ci-selection.toml": b"# clean\n",
                    "tests/test_overlay_unit.py": (
                        b"import unittest\n"
                        b"from pathlib import Path\n\n"
                        b"class OverlayTest(unittest.TestCase):\n"
                        b"    def test_reads_all_overlays(self):\n"
                        b"        self.assertEqual(Path('.env.test').read_bytes(), b'APP_ENV=overlay\\n')\n"
                        b"        self.assertEqual(Path('config/generated.local.toml').read_bytes(), b'[overlay]\\nport = 9090\\n')\n"
                        b"        self.assertEqual(Path('.ruff_cache/generated-data.txt').read_bytes(), b'overlay-must-survive\\n')\n"
                    ),
                }
            ),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["status"] == "passed", report
    assert report["tests"]["exit_code"] == 0
    assert native.bound_kwarg_passed is True
    assert ".git/HEAD" not in native.test_source.files
    assert native.test_source.files[".env.test"] == env_bytes
    assert native.test_source.files["config/generated.local.toml"] == local_bytes
    assert (
        native.test_source.files[".ruff_cache/generated-data.txt"]
        == cache_overlay_bytes
    )
    overlay_obs = report["tests"]["native_result"]["evidence"]["observation"]
    assert overlay_obs["consumed_source_directory"]["digest"] == asyncio.run(
        native.test_source.digest()
    )
    assert report["tests"]["native_result"]["evidence"]["source_limit"] == (
        "input_closure_not_proven"
    )
    assert len(report["tests"]["generated_input_refs"]) == 3


def test_v2_data_overlay_on_verified_git_tree_refreshes_consumed_digest_and_verifies_consumer_view(
    modules, tmp_path
):
    import importlib

    from engineering_ci import selection as real_selection

    _, collector = modules
    tooling = importlib.import_module(collector.__package__ + ".tooling")

    base_bytes = b"base-ruff-fixture=ok\n"
    local_bytes = b"[overlay]\nport = 9090\n"
    cache_overlay_bytes = b"overlay-must-survive\n"

    writer = (
        "import os; from pathlib import Path; "
        "root = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']); "
        "(root / 'config').mkdir(parents=True, exist_ok=True); "
        "(root / 'config' / 'generated.local.toml').write_bytes(b'[overlay]\\nport = 9090\\n'); "
        "(root / '.ruff_cache').mkdir(parents=True, exist_ok=True); "
        "(root / '.ruff_cache' / 'generated-data.txt').write_bytes(b'overlay-must-survive\\n')"
    )
    action = {"type": "command", "argv": [sys.executable, "-c", writer]}
    edges = [
        {
            "producer_ref": {"kind": "prerequisite_action", "name": "gen"},
            "consumer_ref": {"kind": "tests"},
            "dependency_kind": "data",
            "requires_pass": True,
            "output_ref": {"kind": "file", "path": rel},
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("gen"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        }
        for rel in ("config/generated.local.toml", ".ruff_cache/generated-data.txt")
    ]
    raw_files = {
        ".git/HEAD": b"ref: refs/heads/main\n",
        "ci-selection.toml": b"# clean\n",
        ".ruff_cache/base.txt": base_bytes,
        "tests/test_verified_overlay.py": (
            b"import unittest\n"
            b"from pathlib import Path\n\n"
            b"class VerifiedOverlayTest(unittest.TestCase):\n"
            b"    def test_reads_base_and_overlay(self):\n"
            b"        self.assertEqual(Path('.ruff_cache/base.txt').read_bytes(), b'base-ruff-fixture=ok\\n')\n"
            b"        self.assertEqual(Path('config/generated.local.toml').read_bytes(), b'[overlay]\\nport = 9090\\n')\n"
            b"        self.assertEqual(Path('.ruff_cache/generated-data.txt').read_bytes(), b'overlay-must-survive\\n')\n"
        ),
    }
    base_src = tmp_path / "base_src"
    for rel, raw in raw_files.items():
        target = base_src / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

    tree_hex = "b" * 40
    plan = _v2_dagger_plan(
        edges=edges,
        prerequisites=["gen"],
        actions={"gen": action},
        tests=("tests.test_verified_overlay",),
        checks=("weaver_registry",),
    )
    plan["git"] = {
        "base_ref": "HEAD",
        "head_ref": "HEAD",
        "base_commit": "1" * 40,
        "head_commit": "1" * 40,
        "snapshot": "index",
        "execution_tree": tree_hex,
        "index_tree": tree_hex,
        "changed_paths": [".ruff_cache/base.txt"],
        "source_tree_id": real_selection.directory_content_id(base_src, version=2),
        "source_tree_id_version": 2,
    }

    ws_root = tmp_path / "verified_overlay_ws"
    ws_root.mkdir(parents=True, exist_ok=True)

    class Native:
        def __init__(self):
            self.test_source = None
            self.bound_kwarg_passed = False
            self.invocations = 0

        def _bound_public_source(self, source):
            return _filter_source_with_patterns(source, tooling.SOURCE_NOISE)

        def _uv_container(self, source, version, _bound_source=None):
            self.invocations += 1
            self.bound_kwarg_passed = _bound_source is not None
            mounted = (
                _bound_source
                if _bound_source is not None
                else self._bound_public_source(source)
            )
            self.test_source = mounted
            _write_memdir(mounted, ws_root)
            return _make_runtime_unittest_container_class(ws_root)()

        async def weaver_artifacts(self, source, kind, config):
            return MemoryDirectory(
                {
                    "report.json": json.dumps(
                        {
                            "name": "weaver_registry",
                            "status": "passed",
                            "exit_code": 0,
                        }
                    )
                }
            )

    native = Native()
    base_memdir = MemoryDirectory(raw_files)
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(plan)),
            base_memdir,
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["status"] == "passed", report
    assert report["tests"]["exit_code"] == 0
    assert native.bound_kwarg_passed is True
    assert native.test_source.files[".ruff_cache/base.txt"] == base_bytes
    assert not any(rel.startswith(".git/") for rel in native.test_source.files)
    assert native.test_source.files["config/generated.local.toml"] == local_bytes
    assert (
        native.test_source.files[".ruff_cache/generated-data.txt"]
        == cache_overlay_bytes
    )
    raw_digest = asyncio.run(base_memdir.digest())
    mounted_digest = asyncio.run(native.test_source.digest())
    obs = report["tests"]["native_result"]["evidence"]["observation"]
    assert obs["consumed_source_directory"]["digest"] == mounted_digest
    assert obs["consumed_source_directory"]["digest"] != raw_digest
    assert obs["consumer_view_closure_verified"] is True
    assert obs["source_equivalence_status"] == "verified_consumer_view"
    assert len(report["tests"]["generated_input_refs"]) == 2

    # Corrupted overlaid consumer view (missing base fixture or tampered overlay) refuses BEFORE tests.
    bad_native = Native()
    bad_consumed = native.test_source.with_new_file(
        "unexpected_extra.txt", b"corrupt-consumer-view\n"
    )
    bad_payload, bad_files = asyncio.run(
        collector._tests(
            bad_native,
            native.test_source,
            ("tests.test_verified_overlay",),
            "unittest",
            "3.14",
            plan=plan,
            generated_inputs=report["tests"]["generated_input_refs"],
            binding_root=base_src,
            consumed_source=bad_consumed,
        )
    )
    assert bad_native.invocations == 0
    bad_tests = bad_payload["tests"]
    assert bad_tests["status"] == "not_executed"
    assert bad_tests["exit_code"] is None
    assert bad_tests["reason"] == "unverified_consumer_view"
    assert bad_tests["check_contract"]["status"] == "not_started"
    assert bad_tests["native_results"] == []
    assert bad_tests["source_delivery"]["consumer_view_closure_verified"] is False
    bad_delivery = json.loads(
        asyncio.run(bad_files.file("source-delivery.json").contents())
    )
    assert bad_delivery["source_equivalence_status"] == "unverified_consumer_view"


@pytest.mark.parametrize("framework", ["unittest", "pytest"])
def test_verified_tree_isolates_root_git_context_from_ordinary_consumers_only(
    modules, monkeypatch, tmp_path, framework
):
    import importlib
    import shutil

    from engineering_ci import selection as real_selection

    _, collector = modules
    tooling = importlib.import_module(collector.__package__ + ".tooling")
    adapter = importlib.import_module(collector.__package__ + ".native_results")

    doc_content = b"# Generated Doc\n\nSee [anchor](README.md).\n"
    local_bytes = b"[overlay]\nport = 9090\n"
    writer = (
        "import os; from pathlib import Path; "
        "root = Path(os.environ['ENGINEERING_CI_ARTIFACT_DIR']); "
        "(root / 'docs').mkdir(parents=True, exist_ok=True); "
        f"(root / 'docs' / 'generated.md').write_bytes({doc_content!r}); "
        "(root / 'config').mkdir(parents=True, exist_ok=True); "
        f"(root / 'config' / 'generated.local.toml').write_bytes({local_bytes!r})"
    )

    def edge(consumer_ref, rel, raw):
        return {
            "producer_ref": {"kind": "prerequisite_action", "name": "gen"},
            "consumer_ref": consumer_ref,
            "dependency_kind": "data",
            "requires_pass": True,
            "output_ref": {
                "kind": "file",
                "path": rel,
                "sha256": hashlib.sha256(raw).hexdigest(),
            },
            "source_binding_ref": "git",
            "declaration_ref": _v2_decl("gen"),
            "execution_phase": "pre_execution",
            "resolution": "resolved",
            "unresolved_reason": None,
        }

    edges = [
        edge({"kind": "tests"}, "config/generated.local.toml", local_bytes),
        edge(
            {"kind": "check", "name": "weaver_registry"},
            "config/generated.local.toml",
            local_bytes,
        ),
        edge({"kind": "check", "name": "docs"}, "docs/generated.md", doc_content),
    ]
    tree_files = {
        "ci-selection.toml": b"# clean\n",
        "ci-hygiene.toml": (
            b"schema_version = 1\n"
            b'checks = ["docs"]\n'
            b"[lychee]\n"
            b'executable = "lychee"\n'
            b'arguments = ["--offline", "--no-progress"]\n'
        ),
        "README.md": b"# Root\n",
        ".ruff_cache/fixture.txt": b"fixture-bound=ok\n",
        "tests/test_ctx.py": (
            b"import unittest\n"
            b"from pathlib import Path\n\n"
            b"class GitContextBoundaryTest(unittest.TestCase):\n"
            b"    def test_tree_members_overlay_without_git_context(self):\n"
            b"        self.assertFalse(Path('.git').exists())\n"
            b"        self.assertEqual(Path('.ruff_cache/fixture.txt').read_bytes(), b'fixture-bound=ok\\n')\n"
            b"        self.assertEqual(Path('config/generated.local.toml').read_bytes(), b'[overlay]\\nport = 9090\\n')\n"
        ),
    }
    git_context = {
        ".git/HEAD": b"ref: refs/heads/source\n",
        ".git/index": b"controlled-index\n",
    }
    src = tmp_path / "src"
    for rel, raw in {**tree_files, **git_context}.items():
        target = src / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

    plan = _v2_dagger_plan(
        edges=edges,
        prerequisites=["gen"],
        actions={"gen": {"type": "command", "argv": [sys.executable, "-c", writer]}},
        tests=("tests.test_ctx",),
        checks=("weaver_registry", "docs"),
    )
    plan["selection"]["framework"] = framework
    plan["git"] = {
        "base_ref": "HEAD",
        "head_ref": "HEAD",
        "base_commit": "1" * 40,
        "head_commit": "1" * 40,
        "snapshot": "index",
        "execution_tree": "c" * 40,
        "index_tree": "c" * 40,
        "comparison_status": "complete",
        "changed_paths": ["README.md"],
        "source_tree_id": real_selection.directory_content_id(src, version=2),
        "source_tree_id_version": 2,
    }

    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda cmd, *a, **kw: (
            None if cmd in {"lychee", "git"} else real_which(cmd, *a, **kw)
        ),
    )
    ws_root = tmp_path / "ctx_ws"
    ws_root.mkdir()

    class Native:
        def __init__(self):
            self.test_source = None
            self.weaver_bound = None
            self.weaver_excludes = None
            self.git_sources = []
            self.pytest_target_source = None

        def _bound_public_source(self, source):
            return _filter_source_with_patterns(source, tooling.SOURCE_NOISE)

        def _uv_container(self, source, version, _bound_source=None):
            mounted = (
                _bound_source
                if _bound_source is not None
                else self._bound_public_source(source)
            )
            self.test_source = mounted
            _write_memdir(mounted, ws_root)
            return _make_runtime_unittest_container_class(ws_root)()

        async def _run_pytest(
            self,
            source,
            version,
            target,
            *,
            _targets,
            _bound_source=None,
            _target_source=None,
        ):
            self.pytest_target_source = _target_source
            mounted = (
                _bound_source
                if _bound_source is not None
                else self._bound_public_source(source)
            )
            self.test_source = mounted
            _write_memdir(mounted, ws_root)
            proc = _make_runtime_unittest_container_class(ws_root)().with_exec(
                ["uv", "run", "--no-sync", "python", "-m", "unittest", *_targets]
            )
            code = await proc.exit_code()
            return types.SimpleNamespace(
                exit_code=code,
                report=_completed_pytest_observation(code),
                output=await proc.stdout(),
                stderr=await proc.stderr(),
                xml="<testsuite/>",
                container=_make_runtime_unittest_container_class(ws_root)(),
            )

        def _pytest_bundle(self, execution):
            return MemoryDirectory({"junit.xml": execution.xml, "exit-code.txt": "0\n"})

        async def _weaver_execution(
            self,
            source,
            kind,
            config,
            *,
            context=None,
            plan=None,
            generated_inputs=(),
            _bound_source=None,
            _source_excludes=None,
        ):
            self.weaver_bound = _bound_source
            self.weaver_excludes = _source_excludes
            stages = ("registry-check", "registry-package", "registry-local-check")
            raw = {
                "name": "weaver_" + kind,
                "status": "passed",
                "exit_code": 0,
                "gate_exit_code": 0,
                "baseline_required": False,
                "version": weaver_tool.VERSION,
                "tool_asset_sha256": weaver_tool.LINUX_SHA256,
                "source_digest": await _bound_source.digest(),
                "inputs": {"config_sha256": "c" * 64},
                "commands": [
                    {
                        "argv": ["weaver", "registry", "check"],
                        "exit_code": 0,
                        "stdout": stage + ".stdout",
                        "stderr": stage + ".stderr",
                    }
                    for stage in stages
                ],
            }
            files = MemoryDirectory(
                {
                    "report.json": json.dumps(raw),
                    **{
                        stage + suffix: "controlled native output"
                        for stage in stages
                        for suffix in (".stdout", ".stderr")
                    },
                }
            )
            return await adapter.weaver_result(
                files,
                _bound_source,
                kind,
                context=context,
                plan=plan,
                generated_inputs=generated_inputs,
                input_source=source,
                source_excludes=_source_excludes,
            )

        async def _run_git(self, source, argv_tail):
            self.git_sources.append(set(source.files))
            return {
                "exit_code": 0,
                "stdout": "README.md\0",
                "stderr": "",
                "observation": {"execution_location": "dagger_container"},
            }

        async def _run_lychee(self, source, argv_tail):
            return {
                "exit_code": 0,
                "stdout": "1 OK\n",
                "stderr": "",
                "observation": {
                    "execution_location": "dagger_container",
                    "freshness_policy": "native_exec_cache",
                    "process_started_at": "controlled-process-time",
                    "origin_execution_attributed": False,
                },
            }

    native = Native()
    saved = asyncio.run(
        collector.execute(
            native,
            MemoryFile(json.dumps(plan)),
            MemoryDirectory({**tree_files, **git_context}),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["tree_verified"] is True, report

    # Ordinary unittest consumer: tracked cache-name fixture + Data Overlay, no Git Context.
    assert report["tests"]["status"] == "passed", report["tests"]
    assert report["tests"]["exit_code"] == 0
    assert not any(rel.startswith(".git/") for rel in native.test_source.files)
    assert native.test_source.files[".ruff_cache/fixture.txt"] == b"fixture-bound=ok\n"
    assert native.test_source.files["config/generated.local.toml"] == local_bytes
    if framework == "pytest":
        assert native.pytest_target_source.files == tree_files
    test_obs = report["tests"]["native_result"]["evidence"]["observation"]
    assert test_obs["container_source_excludes"] == [".git"]
    assert test_obs["consumer_view_closure_verified"] is True
    assert test_obs["source_equivalence_status"] == "verified_consumer_view"
    assert test_obs["consumed_source_directory"]["digest"] == asyncio.run(
        native.test_source.digest()
    )

    # Ordinary Weaver consumer: same boundary, actual excludes recorded.
    assert native.weaver_excludes == tooling.GIT_CONTEXT_EXCLUDES
    weaver_files = native.weaver_bound.files
    assert not any(rel.startswith(".git/") for rel in weaver_files)
    assert weaver_files[".ruff_cache/fixture.txt"] == b"fixture-bound=ok\n"
    assert weaver_files["config/generated.local.toml"] == local_bytes
    weaver_check = next(c for c in report["checks"] if c["name"] == "weaver_registry")
    assert weaver_check["status"] == "passed", weaver_check
    assert weaver_check["container_source_filtered"] is True
    assert weaver_check["container_source_excludes"] == [".git"]

    # Git-native consumer keeps the controlled root Git Context.
    assert native.git_sources, report["checks"]
    assert all({".git/HEAD", ".git/index"} <= files for files in native.git_sources)


def test_repository_script_scan_keeps_docker_targets_and_refuses_filtered_targets(
    monkeypatch, modules, tmp_path
):
    import importlib

    from engineering_ci import workflow_analysis

    _, collector = modules
    tooling = importlib.import_module(collector.__package__ + ".tooling")
    dagger_mod = sys.modules["dagger"]

    class FakeDagDir(MemoryDirectory):
        def with_directory(self, prefix, directory, *, exclude=()):
            filtered = _filter_source_with_patterns(directory, exclude)
            merged = super().with_directory(prefix, filtered)
            return FakeDagDir(merged.files, dirs=merged.dirs)

    def identity(*args, **kwargs):
        if args and callable(args[0]) and not kwargs:
            return args[0]
        return lambda fn: fn

    monkeypatch.setattr(dagger_mod, "function", identity, raising=False)
    monkeypatch.setattr(dagger_mod, "check", identity, raising=False)
    monkeypatch.setattr(dagger_mod, "object_type", identity, raising=False)
    monkeypatch.setattr(dagger_mod, "DefaultPath", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(dagger_mod, "Ignore", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(
        dagger_mod,
        "dag",
        types.SimpleNamespace(directory=lambda: FakeDagDir()),
        raising=False,
    )
    for attr in ("Directory", "Container", "Secret"):
        if not hasattr(dagger_mod, attr):
            monkeypatch.setattr(dagger_mod, attr, object, raising=False)
    spec = importlib.util.spec_from_file_location(
        collector.__package__ + ".main", MODULE / "main.py"
    )
    main_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, main_mod)
    spec.loader.exec_module(main_mod)

    engine = main_mod.EngineeringCi()
    scan_calls = []

    class ScanContainer:
        def __init__(self, source_dir, *, stdout_text="[]", code=0):
            self.source_dir = source_dir
            self.stdout_text = stdout_text
            self.code = code

        def with_new_file(self, path, contents):
            return ScanContainer(
                self.source_dir, stdout_text=self.stdout_text, code=self.code
            )

        def with_exec(self, command, **kwargs):
            if (
                len(command) >= 3
                and command[0] == "python"
                and "repository_scan_targets" in command[2]
            ):
                ws = tmp_path / (
                    f"scan_{len(scan_calls)}_"
                    + hashlib.sha256(
                        json.dumps(
                            {
                                k: v.decode("latin1")
                                for k, v in self.source_dir.files.items()
                            },
                            sort_keys=True,
                        ).encode("utf-8")
                    ).hexdigest()[:12]
                )
                ws.mkdir(parents=True, exist_ok=True)
                _write_memdir(self.source_dir, ws)
                policy = json.loads(command[3])
                observed = workflow_analysis.repository_scan_targets(ws, policy)
                scan_calls.append(list(self.source_dir.files))
                return ScanContainer(
                    self.source_dir,
                    stdout_text=json.dumps(observed),
                    code=0,
                )
            return ScanContainer(
                self.source_dir, stdout_text='{"comments": []}', code=0
            )

        async def stdout(self):
            return self.stdout_text

        async def stderr(self):
            return ""

        async def exit_code(self):
            return self.code

    monkeypatch.setattr(
        engine,
        "_uv_tool_container",
        lambda source, _bound_source=None: ScanContainer(
            _bound_source if _bound_source is not None else source
        ),
    )

    # Case A: .git/HEAD + .docker/deploy.sh + scripts/ok.sh -> both scanned, NO duplicate raw scan!
    scan_calls.clear()
    ok_source = MemoryDirectory(
        {
            ".git/HEAD": b"ref: refs/heads/main\n",
            "scripts/ok.sh": b"#!/bin/sh\necho ok\n",
            ".docker/deploy.sh": b"#!/bin/sh\necho deploy\n",
        }
    )
    ok_report = asyncio.run(
        engine._run_shellcheck(
            ok_source, workflow_analysis.shellcheck_policy(scan_paths=["."])
        )
    )
    assert ok_report["outcome"] == "clean", ok_report
    assert {item["path"] for item in ok_report["target_sources"]} == {
        ".docker/deploy.sh",
        "scripts/ok.sh",
    }
    assert len(scan_calls) == 1

    # Case B: scripts/ok.sh + .ruff_cache/hidden.sh -> refuse, never pass on subset!
    hidden_source = MemoryDirectory(
        {
            "scripts/ok.sh": b"#!/bin/sh\necho ok\n",
            ".ruff_cache/hidden.sh": b"#!/bin/sh\necho $unquoted\n",
        }
    )
    refused = asyncio.run(
        engine._run_shellcheck(
            hidden_source, workflow_analysis.shellcheck_policy(scan_paths=["."])
        )
    )
    assert refused["outcome"] == "not_executed"
    assert refused["exit_code"] is None
    assert refused["reason"] == "source_filter_excluded_scan_targets"
    assert [t["path"] for t in refused["excluded_targets"]] == [".ruff_cache/hidden.sh"]

    # Case C: ONLY .ruff_cache/hidden.sh -> source_filter_excluded_scan_targets, not no_applicable_scripts.
    only_hidden = MemoryDirectory({".ruff_cache/hidden.sh": b"#!/bin/sh\necho hi\n"})
    refused_only = asyncio.run(
        engine._run_shellcheck(
            only_hidden, workflow_analysis.shellcheck_policy(scan_paths=["."])
        )
    )
    assert refused_only["outcome"] == "not_executed"
    assert refused_only["reason"] == "source_filter_excluded_scan_targets"

    # Case D: Comparator detects problems & config_problem using repository_scan_targets's exact keys!
    anomaly_only = workflow_analysis.repository_scan_filter_refusal(
        workflow_analysis.shellcheck_policy(scan_paths=["."]),
        {
            "targets": [{"path": "scripts/ok.sh"}],
            "problems": {},
            "config_problem": None,
        },
        {
            "targets": [{"path": "scripts/ok.sh"}],
            "problems": {".ruff_cache/escape.sh": "workflow_target_outside_root"},
            "config_problem": None,
        },
    )
    assert anomaly_only is not None
    assert anomaly_only["outcome"] == "not_executed"
    assert anomaly_only["reason"] == "source_filter_excluded_scan_targets"
    assert anomaly_only["target_problems"] == {
        ".ruff_cache/escape.sh": "workflow_target_outside_root"
    }
    assert anomaly_only["excluded_problems"] == {
        ".ruff_cache/escape.sh": "workflow_target_outside_root"
    }
    assert (
        tooling.SOURCE_NOISE
    )  # keeps import explicitly used and checked alongside main_mod


def test_pre_execution_metadata_failure_preserves_source_execution_while_mount_failure_blocks(
    monkeypatch, modules, tmp_path
):
    import importlib

    from engineering_ci import selection as real_selection

    _, collector = modules
    tooling = importlib.import_module(collector.__package__ + ".tooling")

    src = tmp_path / "src"
    raw_files = {
        ".git/HEAD": b"ref: refs/heads/main\n",
        "ci-selection.toml": (
            b'schema_version = 1\ntests_dir = "tests"\nsrc_root = "src"\nframework = "unittest"\n'
        ),
        "ci-weaver.toml": b"# weaver\n",
        ".env.test": b"APP_ENV=meta\n",
        ".ruff_cache/fixture.txt": b"fixture-meta=ok\n",
        "tests/test_controlled.py": (
            b"import unittest\nfrom pathlib import Path\n\n"
            b"class MetaTest(unittest.TestCase):\n"
            b"    def test_ok(self):\n"
            b"        self.assertEqual(Path('.env.test').read_bytes(), b'APP_ENV=meta\\n')\n"
            b"        self.assertEqual(Path('.ruff_cache/fixture.txt').read_bytes(), b'fixture-meta=ok\\n')\n"
        ),
    }
    for rel, raw in raw_files.items():
        target = src / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

    tree_hex = "a" * 40
    plan = _v2_dagger_plan(
        edges=[],
        prerequisites=[],
        actions={},
        tests=("tests.test_controlled",),
        checks=("weaver_registry",),
    )
    plan["git"] = {
        "base_ref": "HEAD",
        "head_ref": "HEAD",
        "base_commit": "1" * 40,
        "head_commit": "1" * 40,
        "snapshot": "index",
        "execution_tree": tree_hex,
        "index_tree": tree_hex,
        "changed_paths": [".env.test", ".ruff_cache/fixture.txt"],
        "source_tree_id": real_selection.directory_content_id(src, version=2),
        "source_tree_id_version": 2,
    }

    class FailingDigestDir(MemoryDirectory):
        async def digest(self):
            raise RuntimeError("directory digest rpc failed")

        def with_file(self, path, file):
            base = super().with_file(path, file)
            return FailingDigestDir(base.files, dirs=base.dirs)

        def with_new_file(self, path, contents):
            base = super().with_new_file(path, contents)
            return FailingDigestDir(base.files, dirs=base.dirs)

    orig_with_directory = MemoryDirectory.with_directory

    def _preserve_failing_digest(self, prefix, directory, *, exclude=()):
        result = orig_with_directory(self, prefix, directory, exclude=exclude)
        if isinstance(directory, FailingDigestDir):
            return FailingDigestDir(result.files, dirs=result.dirs)
        return result

    monkeypatch.setattr(MemoryDirectory, "with_directory", _preserve_failing_digest)

    # 1. Optional metadata failure (digest RPC error) keeps execution running with limited proof.
    ws_ok = tmp_path / "ws_meta_fail"
    ws_ok.mkdir()

    class NativeMetaFail:
        def _bound_public_source(self, source):
            filtered = _filter_source_with_patterns(source, tooling.SOURCE_NOISE)
            return FailingDigestDir(filtered.files, dirs=filtered.dirs)

        def _uv_container(self, source, version, _bound_source=None):
            mount = (
                _bound_source
                if _bound_source is not None
                else self._bound_public_source(source)
            )
            _write_memdir(mount, ws_ok)
            return _make_runtime_unittest_container_class(ws_ok)()

        async def weaver_artifacts(self, source, kind, config):
            return MemoryDirectory(
                {
                    "report.json": json.dumps(
                        {"name": "weaver_registry", "status": "passed", "exit_code": 0}
                    )
                }
            )

    case_files = {
        rel: path.read_bytes()
        for path in src.rglob("*")
        if path.is_file()
        for rel in [path.relative_to(src).as_posix()]
    }
    saved = asyncio.run(
        collector.execute(
            NativeMetaFail(),
            MemoryFile(json.dumps(plan)),
            FailingDigestDir(case_files),
            "3.14",
            "ci-weaver.toml",
        )
    )
    report = json.loads(asyncio.run(saved.report()))
    assert report["tests"]["exit_code"] == 0, report
    native = report["tests"]["native_result"]
    obs = native["evidence"]["observation"]
    assert obs["metadata_status"] == "unavailable"
    assert obs["source_directory"]["status"] == "unavailable"
    assert obs["consumed_source_directory"]["status"] == "unavailable"
    assert obs["source_equivalence_status"] == "unproven"
    assert native["evidence"]["source_limit"] == "input_closure_not_proven"
    assert native["source_ref"]["binding_status"] == "identity_only"

    # 2. Genuine Source mount failure stops test execution as not_executed blockage.
    class NativeMountFail(NativeMetaFail):
        def _uv_container(self, source, version, _bound_source=None):
            raise RuntimeError("cannot mount /workspace directory")

    blocked = asyncio.run(
        collector.execute(
            NativeMountFail(),
            MemoryFile(json.dumps(plan)),
            MemoryDirectory(case_files),
            "3.14",
            "ci-weaver.toml",
        )
    )
    blocked_report = json.loads(asyncio.run(blocked.report()))
    assert blocked_report["tests"]["status"] == "not_executed"
    assert blocked_report["tests"]["exit_code"] is None
    assert blocked_report["tests"]["reason"] == "native_execution_error"


def test_weaver_result_preserves_native_exit_and_report_when_metadata_fails(
    modules,
):
    import importlib

    _, collector = modules
    native_results = importlib.import_module(collector.__package__ + ".native_results")
    plan = _v2_dagger_plan(
        edges=[],
        prerequisites=[],
        actions={},
        tests=("tests.controlled",),
        checks=("weaver_registry",),
    )

    def _weaver_raw(exit_code):
        status = "passed" if exit_code == 0 else "failed"
        commands = [
            {
                "argv": ["weaver", "registry", "check"],
                "exit_code": exit_code,
                "stdout": "registry-check.stdout",
            }
        ]
        if exit_code == 0:
            commands.extend(
                [
                    {
                        "argv": ["weaver", "registry", "package"],
                        "exit_code": 0,
                        "stdout": "registry-package.stdout",
                    },
                    {
                        "argv": ["weaver", "registry", "check"],
                        "exit_code": 0,
                        "stdout": "registry-local-check.stdout",
                    },
                ]
            )
        return {
            "name": "weaver_registry",
            "status": status,
            "exit_code": exit_code,
            "gate_status": status,
            "gate_exit_code": exit_code,
            "version": weaver_tool.VERSION,
            "tool_asset_sha256": weaver_tool.LINUX_SHA256,
            "baseline_required": False,
            "source_digest": "sha256:" + "a" * 64,
            "inputs": {"config_sha256": "b" * 64},
            "commands": commands,
        }

    class FailingDigestDir(MemoryDirectory):
        async def digest(self):
            raise RuntimeError("metadata transport unavailable")

    # Baseline normal delivery passes cleanly without metadata_errors.
    base_dir = MemoryDirectory(
        {"report.json": json.dumps(_weaver_raw(0)), "raw.log": "ok"}
    )
    ok_out = asyncio.run(
        native_results.weaver_result(
            base_dir,
            MemoryDirectory({"ci-weaver.toml": "# clean\n"}),
            "registry",
            plan=plan,
            input_source=MemoryDirectory({"ci-weaver.toml": "# clean\n"}),
        )
    )
    ok_check = json.loads(asyncio.run(ok_out.file("check-result.json").contents()))
    assert ok_check["status"] == "passed"
    assert ok_check["check_contract"]["status"] == "valid"
    assert ok_check["native_satisfaction"]["status"] == "satisfied"
    assert ok_check["native_results"][0]["native_exit_code"] == 0
    assert "metadata_status" not in ok_check

    # 1. Native failure (exit=1) + artifact digest failure -> keep native failed/1 & report.json!
    fail_files = FailingDigestDir(
        {"report.json": json.dumps(_weaver_raw(1)), "raw.log": "err"}
    )
    fail_out = asyncio.run(
        native_results.weaver_result(
            fail_files,
            MemoryDirectory({"ci-weaver.toml": "# clean\n"}),
            "registry",
            plan=plan,
            input_source=MemoryDirectory({"ci-weaver.toml": "# clean\n"}),
        )
    )
    fail_check = json.loads(asyncio.run(fail_out.file("check-result.json").contents()))
    assert fail_check["status"] == "failed"
    assert fail_check["exit_code"] == 1
    assert fail_check["native_results"][0]["native_exit_code"] == 1
    assert fail_check["metadata_status"] == "unavailable"
    assert fail_check["metadata_errors"]["native_artifacts"]["status"] == "unavailable"
    assert (
        json.loads(asyncio.run(fail_out.file("report.json").contents()))["exit_code"]
        == 1
    )
    assert asyncio.run(fail_out.file("raw.log").contents()) == "err"

    # 2. Native pass (exit=0) + consumed source digest failure -> keep passed/0, block Gate!
    src_fail_out = asyncio.run(
        native_results.weaver_result(
            base_dir,
            FailingDigestDir({"ci-weaver.toml": "# clean\n"}),
            "registry",
            plan=plan,
            input_source=MemoryDirectory({"ci-weaver.toml": "# clean\n"}),
        )
    )
    src_fail_check = json.loads(
        asyncio.run(src_fail_out.file("check-result.json").contents())
    )
    assert src_fail_check["status"] == "passed"
    assert src_fail_check["exit_code"] == 0
    assert src_fail_check["native_results"][0]["native_exit_code"] == 0
    assert src_fail_check["metadata_status"] == "unavailable"
    assert (
        src_fail_check["metadata_errors"]["consumed_source_directory"]["status"]
        == "unavailable"
    )
    blocked_agg = collector._aggregate(
        {
            "tests": {"status": "passed", "exit_code": 0},
            "checks": [src_fail_check],
            "prerequisites": [],
            "targets": [],
        }
    )
    assert blocked_agg["status"] == "blocked"
    assert blocked_agg["reason"] == "weaver_metadata_unavailable"

    # Native failed stays failed at Gate even when metadata also failed!
    failed_agg = collector._aggregate(
        {
            "tests": {"status": "passed", "exit_code": 0},
            "checks": [fail_check],
            "prerequisites": [],
            "targets": [],
        }
    )
    assert failed_agg["status"] == "failed"
    assert failed_agg["exit_code"] == 1

    # 3. Optional input_source digest failure alone marks partial and preserves passed Gate.
    opt_fail_out = asyncio.run(
        native_results.weaver_result(
            base_dir,
            MemoryDirectory({"ci-weaver.toml": "# clean\n"}),
            "registry",
            plan=plan,
            input_source=FailingDigestDir({"ci-weaver.toml": "# clean\n"}),
        )
    )
    opt_check = json.loads(
        asyncio.run(opt_fail_out.file("check-result.json").contents())
    )
    assert opt_check["status"] == "passed"
    assert opt_check["metadata_status"] == "partial"
    assert opt_check["container_source_filtered"] is None
    assert (
        opt_check["metadata_errors"]["input_source_directory"]["status"]
        == "unavailable"
    )


def test_sc02_dagger_execute_plan_refuses_unproven_legacy_v1_and_accepts_v2(
    modules, tmp_path, monkeypatch
):
    """SC-02/03/04: Dagger git-free execute_plan refuses legacy v1 declarations without Tree v2 proof."""
    from engineering_ci import selection as real_selection
    from engineering_ci import source_inventory

    _, collector = modules
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "a").write_bytes(b"first\0b\0second")
    (dir_b / "a").write_bytes(b"first")
    (dir_b / "b").write_bytes(b"second")

    v1_digest = real_selection.directory_content_id(dir_a, version=1)
    assert v1_digest == real_selection.directory_content_id(dir_b, version=1)
    v2_digest = real_selection.directory_content_id(dir_a, version=2)

    observe_calls = []
    real_observe = source_inventory.observe_members

    def counting_observe(*args, **kwargs):
        observe_calls.append(args[0])
        return real_observe(*args, **kwargs)

    monkeypatch.setattr(source_inventory, "observe_members", counting_observe)
    monkeypatch.setattr(
        real_selection,
        "directory_content_id_for",
        lambda *_a, **_kw: pytest.fail(
            "execute_plan must not perform a duplicate pre-execution directory_content_id_for walk"
        ),
    )

    tree_hex = "a" * 40
    for label, files, git_block, expected_ok, expected_reason, expected_state in (
        (
            "legacy_v1_same_bytes_no_odb",
            {"a": b"first\0b\0second"},
            {
                "snapshot": "commit",
                "execution_tree": tree_hex,
                "source_tree_id": v1_digest,
            },
            False,
            "source_tree_v1_proof_insufficient",
            "unverified",
        ),
        (
            "legacy_v1_collision_dir_b",
            {"a": b"first", "b": b"second"},
            {
                "snapshot": "commit",
                "execution_tree": tree_hex,
                "source_tree_id": v1_digest,
            },
            False,
            "source_tree_v1_proof_insufficient",
            "unverified",
        ),
        (
            "current_v2_collision_dir_b",
            {"a": b"first", "b": b"second"},
            {
                "snapshot": "commit",
                "execution_tree": tree_hex,
                "source_tree_id": v2_digest,
                "source_tree_id_version": 2,
            },
            False,
            "source_tree_mismatch",
            "failed",
        ),
        (
            "current_v2_genuine_dir_a",
            {"a": b"first\0b\0second"},
            {
                "snapshot": "commit",
                "execution_tree": tree_hex,
                "source_tree_id": v2_digest,
                "source_tree_id_version": 2,
            },
            True,
            None,
            "verified",
        ),
    ):
        plan = _v2_dagger_plan(
            edges=[],
            prerequisites=[],
            actions={},
            tests=("tests.controlled",),
            checks=(),
        )
        plan["git"] = {
            "base_ref": "HEAD",
            "head_ref": "HEAD",
            "base_commit": "1" * 40,
            "head_commit": "1" * 40,
            **git_block,
        }

        class _PassNative(NativeDouble):
            async def exit_code(self):
                return 0

        observe_calls.clear()
        saved = asyncio.run(
            collector.execute(
                _PassNative(),
                MemoryFile(json.dumps(plan)),
                MemoryDirectory(files),
                "3.14",
                "ci-weaver.toml",
            )
        )
        report = json.loads(asyncio.run(saved.report()))
        # Pre-execution proof observes once; only accepted test runs add test_source_members.
        assert len(observe_calls) == (2 if expected_ok else 1), (label, observe_calls)
        if expected_ok:
            assert report["tree_verified"] is True, (label, report)
            assert report["source_tree_verified"] == expected_state, (label, report)
            assert report["exit_code"] == 0, (label, report)
        else:
            assert report["tree_verified"] is False, (label, report)
            assert report["source_tree_verified"] == expected_state, (label, report)
            assert report["status"] == "not_executed", (label, report)
            assert report["reason"] == expected_reason, (label, report)
            assert report["exit_code"] == 4, (label, report)


def test_s82_dagger_repository_scan_executes_real_package_closure_filtered_and_unfiltered(
    tmp_path, monkeypatch
):
    """S82: Dagger _run_repository_script delivers full package closure without relative-import failure."""
    import importlib.util
    import os
    import subprocess
    import types

    from engineering_ci import workflow_analysis

    class _FakeReturnType:
        ANY = "ANY"

    class FakeDagDir(MemoryDirectory):
        def with_directory(self, prefix, directory, *, exclude=()):
            filtered = _filter_source_with_patterns(directory, exclude)
            merged = super().with_directory(prefix, filtered)
            return FakeDagDir(merged.files, dirs=merged.dirs)

    fake_dagger = types.ModuleType("dagger")
    fake_dagger.Directory = object
    fake_dagger.File = object
    fake_dagger.Container = object
    fake_dagger.Secret = object
    fake_dagger.ReturnType = _FakeReturnType
    fake_dagger.dag = types.SimpleNamespace(directory=lambda: FakeDagDir())
    fake_dagger.object_type = lambda cls: cls
    fake_dagger.field = lambda *a, **kw: None
    fake_dagger.function = lambda fn=None, **kw: (
        fn if fn is not None else (lambda inner: inner)
    )
    fake_dagger.check = lambda fn=None, **kw: (
        fn if fn is not None else (lambda inner: inner)
    )
    fake_dagger.DefaultPath = lambda *a, **kw: object()
    fake_dagger.Ignore = lambda *a, **kw: object()
    fake_dagger.Doc = lambda *a, **kw: object()
    monkeypatch.setitem(sys.modules, "dagger", fake_dagger)

    pkg_dir = (
        Path(__file__).resolve().parents[1]
        / ".dagger"
        / "src"
        / "engineering_ci_module"
    )
    pkg_mod = types.ModuleType("engineering_ci_module")
    pkg_mod.__path__ = [str(pkg_dir)]
    monkeypatch.setitem(sys.modules, "engineering_ci_module", pkg_mod)

    spec = importlib.util.spec_from_file_location(
        "engineering_ci_module.main", pkg_dir / "main.py"
    )
    main_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, main_mod)
    spec.loader.exec_module(main_mod)

    engine = main_mod.EngineeringCi()
    executed_scans = []
    stage_counter = [0]

    class SubprocessScanContainer:
        def __init__(self, source_dir, *, files=None, stdout_text="[]", code=0):
            self.source_dir = source_dir
            self.files = dict(files or {})
            self.stdout_text = stdout_text
            self.code = code

        def with_new_file(self, path, contents):
            return SubprocessScanContainer(
                self.source_dir,
                files={**self.files, path: contents},
                stdout_text=self.stdout_text,
                code=self.code,
            )

        def with_exec(self, command, **kwargs):
            if (
                len(command) >= 4
                and command[0] == "python"
                and command[1] == "-c"
                and "repository_scan_targets" in command[2]
            ):
                run_idx = stage_counter[0]
                stage_counter[0] += 1
                stage = tmp_path / f"s82_stage_{run_idx}"
                pkg_root = stage / "eci_scan_pkg"
                ws_root = stage / "workspace"
                pkg_root.mkdir(parents=True)
                ws_root.mkdir(parents=True)
                for dest, content in self.files.items():
                    assert dest.startswith("/tmp/eci_scan_pkg/"), dest
                    rel = dest.removeprefix("/tmp/eci_scan_pkg/")
                    target = pkg_root / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8", newline="\n")
                _write_memdir(self.source_dir, ws_root)
                # Execute the EXACT emitted script with empty PYTHONPATH to prove
                # zero reliance on ambient host package imports.
                adapted_script = (
                    command[2]
                    .replace("'/tmp/eci_scan_pkg'", repr(str(pkg_root)))
                    .replace("'/workspace'", repr(str(ws_root)))
                )
                env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
                env["PYTHONPATH"] = ""
                proc = subprocess.run(
                    [sys.executable, "-c", adapted_script, command[3]],
                    cwd=stage,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                assert proc.returncode == 0, proc.stderr
                executed_scans.append(
                    (sorted(self.files), sorted(self.source_dir.files))
                )
                return SubprocessScanContainer(
                    self.source_dir,
                    files=self.files,
                    stdout_text=proc.stdout,
                    code=0,
                )
            tool_out = (
                "[]"
                if "actionlint" in " ".join(command) or "zizmor" in " ".join(command)
                else '{"comments": []}'
            )
            return SubprocessScanContainer(
                self.source_dir,
                files=self.files,
                stdout_text=tool_out,
                code=0,
            )

        async def stdout(self):
            return self.stdout_text

        async def stderr(self):
            return ""

        async def exit_code(self):
            return self.code

    monkeypatch.setattr(
        engine,
        "_uv_tool_container",
        lambda source, _bound_source=None: SubprocessScanContainer(
            _bound_source if _bound_source is not None else source
        ),
    )

    # 1. Filtered + unfiltered cross-check (contains excluded .ruff_cache/hidden.sh so raw_container also scans)
    mixed_source = MemoryDirectory(
        {
            ".github/workflows/ci.yml": b"name: ci\non: [push]\njobs:\n  b:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
            "scripts/check.sh": b"#!/bin/sh\necho ok\n",
            ".ruff_cache/hidden.sh": b"#!/bin/sh\necho noise\n",
        }
    )
    for runner, policy in (
        (
            engine._run_actionlint,
            workflow_analysis.actionlint_policy(
                None, "", shellcheck=False, json_format=True
            ),
        ),
        (
            engine._run_shellcheck,
            workflow_analysis.shellcheck_policy(None, "warning", "", ""),
        ),
        (
            engine._run_zizmor,
            workflow_analysis.zizmor_policy(None, "", "", True),
        ),
    ):
        executed_scans.clear()
        report = asyncio.run(runner(mixed_source, policy))
        assert report["outcome"] in {"clean", "findings"}, (policy["tool"], report)
        assert executed_scans, policy["tool"]
        for attached_files, _ in executed_scans:
            assert "/tmp/eci_scan_pkg/engineering_ci/__init__.py" in attached_files
            assert (
                "/tmp/eci_scan_pkg/engineering_ci/workflow_analysis.py"
                in attached_files
            )
            assert (
                "/tmp/eci_scan_pkg/engineering_ci/source_inventory.py" in attached_files
            )
            assert "/tmp/eci_scan_pkg/engineering_ci/_io.py" in attached_files
            assert "/tmp/eci_scan_pkg/engineering_ci/_paths.py" in attached_files
            assert "/tmp/eci_scan_pkg/engineering_ci/git_source.py" in attached_files

    # 2. Explicitly trigger unfiltered cross-check branch (scan_paths=["."] exposes excluded .ruff_cache/hidden.sh)
    executed_scans.clear()
    explicit_refusal = asyncio.run(
        engine._run_shellcheck(
            mixed_source,
            workflow_analysis.shellcheck_policy(["."], "warning", "", ""),
        )
    )
    assert len(executed_scans) == 2, explicit_refusal
    assert explicit_refusal["outcome"] == "not_executed", explicit_refusal
    assert explicit_refusal["reason"] == "source_filter_excluded_scan_targets", (
        explicit_refusal
    )


def test_r3_1_r4_2_dagger_no_work_verification_and_overlay_delivered_target_binding(
    modules, monkeypatch, tmp_path
):
    """R3.1: Dagger no-work path verifies index/source_tree_id/config before returning
    not_executed; R4.2: Dagger _run_pytest resolves overlay targets against the final
    delivered view with typed generated_origin while preventing base package hijack."""
    from engineering_ci import selection as real_selection

    _, collector = modules

    # --- R3.1: Forged no-work Plan with wrong source_tree_id MUST be refused ---
    base_files = {
        "ci-selection.toml": b'schema_version = 1\nframework = "pytest"\ntach = "tach.toml"\nchecks = []\n',
        "src/pkg.py": b"X = 1\n",
    }
    base_disk = tmp_path / "nowork_base"
    for rel, raw in base_files.items():
        target = base_disk / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    real_id = real_selection.directory_content_id(base_disk, version=2)
    no_work_plan = _v2_dagger_plan(
        edges=[],
        prerequisites=[],
        actions={},
        tests=(),
        checks=(),
    )
    no_work_plan["check_scope"] = [
        {"name": "pytest", "status": "no_changes", "inputs": []}
    ]
    no_work_plan["selection"]["check_scope"] = list(no_work_plan["check_scope"])
    no_work_plan["git"] = {
        "snapshot": "commit",
        "execution_tree": "a" * 40,
        "tree": "a" * 40,
        "changed_paths": [],
        "source_tree_id": "0" * 64,  # Forged!
        "source_tree_id_version": 2,
    }

    class DummyModule:
        pass

    forged_res = asyncio.run(
        collector.execute(
            DummyModule(),
            MemoryFile(json.dumps(no_work_plan)),
            MemoryDirectory(base_files),
            "3.14",
            "ci-weaver.toml",
        )
    )
    forged_report = json.loads(asyncio.run(forged_res.report()))
    assert forged_report["status"] == "not_executed"
    assert forged_report["exit_code"] == 4
    assert forged_report["reason"] == "source_tree_mismatch"

    # Control: honest verified no-work Plan returns not_executed / no_selected_tests (never PASS)
    honest_no_work = json.loads(json.dumps(no_work_plan))
    honest_no_work["git"]["source_tree_id"] = real_id
    honest_res = asyncio.run(
        collector.execute(
            DummyModule(),
            MemoryFile(json.dumps(honest_no_work)),
            MemoryDirectory(base_files),
            "3.14",
            "ci-weaver.toml",
        )
    )
    honest_report = json.loads(asyncio.run(honest_res.report()))
    assert honest_report["status"] == "not_executed"
    assert honest_report["reason"] == "no_selected_tests"

    # --- R4.2: Dagger _run_pytest resolves overlay generated dir on delivered view
    # and keeps base package tests/pkg unbound to dotted overlay file `tests.pkg` ---
    class _FakeReturnType:
        ANY = "ANY"

    class _FakeExistsType:
        REGULAR_TYPE = "REGULAR_TYPE"
        DIRECTORY_TYPE = "DIRECTORY_TYPE"

    class ProbeDir(MemoryDirectory):
        async def glob(self, pattern):
            return [k for k in self.files if k == pattern]

        async def exists(
            self, path, *, expected_type=None, do_not_follow_symlinks=False
        ):
            assert isinstance(do_not_follow_symlinks, bool)
            cur_files, cur_dirs = self._materialize()
            if expected_type == _FakeExistsType.REGULAR_TYPE:
                return path in cur_files
            if expected_type == _FakeExistsType.DIRECTORY_TYPE:
                return path in cur_dirs
            return path in cur_files or path in cur_dirs

    class FakePytestContainer:
        def __init__(self, *, argv=None, files=None):
            self.argv = argv or []
            self.files = dict(files or {})

        def with_new_file(self, path, contents):
            return FakePytestContainer(
                argv=self.argv, files={**self.files, path: contents}
            )

        def with_env_variable(self, name, value):
            return self

        def with_exec(self, command, **kwargs):
            return FakePytestContainer(argv=list(command), files=self.files)

        async def exit_code(self):
            return 0

        async def stdout(self):
            if self.argv and "read-xml" in self.argv:
                return json.dumps({"xml": "<testsuite tests='1'/>", "diagnostic": ""})
            return "1 passed\n"

        async def stderr(self):
            return ""

        def file(self, path):
            if "launch" in path:
                return MemoryFile(
                    json.dumps(
                        {
                            "status": "completed",
                            "native_exit_code": 0,
                            "executable": "pytest",
                            "tool_version": "9.0.3",
                        }
                    )
                )
            return MemoryFile("")

    fake_dagger = types.ModuleType("dagger")
    fake_dagger.Directory = object
    fake_dagger.File = object
    fake_dagger.Container = object
    fake_dagger.Secret = object
    fake_dagger.ReturnType = _FakeReturnType
    fake_dagger.ExistsType = _FakeExistsType
    fake_dagger.ExecError = RuntimeError
    fake_dagger.dag = types.SimpleNamespace(directory=lambda: ProbeDir())
    fake_dagger.object_type = lambda cls: cls
    fake_dagger.field = lambda *a, **kw: None
    fake_dagger.function = lambda fn=None, **kw: (
        fn if fn is not None else (lambda inner: inner)
    )
    fake_dagger.check = lambda fn=None, **kw: (
        fn if fn is not None else (lambda inner: inner)
    )
    fake_dagger.DefaultPath = lambda *a, **kw: object()
    fake_dagger.Ignore = lambda *a, **kw: object()
    fake_dagger.Doc = lambda *a, **kw: object()
    monkeypatch.setitem(sys.modules, "dagger", fake_dagger)

    pkg_dir = (
        Path(__file__).resolve().parents[1]
        / ".dagger"
        / "src"
        / "engineering_ci_module"
    )
    pkg_mod = types.ModuleType("engineering_ci_module")
    pkg_mod.__path__ = [str(pkg_dir)]
    monkeypatch.setitem(sys.modules, "engineering_ci_module", pkg_mod)
    spec = importlib.util.spec_from_file_location(
        "engineering_ci_module.main", pkg_dir / "main.py"
    )
    main_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, main_mod)
    spec.loader.exec_module(main_mod)

    engine = main_mod.EngineeringCi()
    monkeypatch.setattr(
        engine,
        "_uv_container",
        lambda *a, **kw: FakePytestContainer(),
    )
    base_dir = ProbeDir(
        {
            "tests/pkg/__init__.py": b"",
            "tests/pkg/test_base.py": b"def test_b(): pass\n",
        }
    )
    delivered_dir = ProbeDir(
        {
            **base_dir.files,
            "tests/gen/test_dir_gen.py": b"def test_g(): pass\n",
            "tests.pkg": b"hijack\n",
        }
    )
    delivered_outputs = [
        {
            "kind": "directory",
            "path": "tests/gen",
            "producer_ref": {"kind": "prerequisite_action", "name": "gen_dir"},
        },
        {
            "kind": "file",
            "path": "tests.pkg",
            "producer_ref": {"kind": "prerequisite_action", "name": "gen_alias"},
        },
    ]
    res = asyncio.run(
        engine._run_pytest(
            delivered_dir,
            "3.14",
            "tests/gen/test_dir_gen.py",
            _targets=["tests/gen/test_dir_gen.py", "tests.pkg"],
            _bound_source=delivered_dir,
            _target_source=base_dir,
            _delivered_outputs=delivered_outputs,
        )
    )
    inv = res.report["selection_invocation"]
    bound_meta = inv["bound_targets"]
    assert len(bound_meta) == 2
    assert bound_meta[0]["resolved_path"] == "tests/gen/test_dir_gen.py"
    assert bound_meta[0]["generated_origin"]["kind"] == "directory"
    assert bound_meta[0]["generated_origin"]["path"] == "tests/gen"
    assert bound_meta[1]["resolved_path"] == "tests/pkg"
    assert bound_meta[1]["argument"] == "./tests/pkg"
    assert "generated_origin" not in bound_meta[1]  # cleared on fallback to base!


def test_r7_4_dagger_two_way_malformed_tool_metadata_archive_and_report_fail_closed(
    modules, monkeypatch, tmp_path
):
    """R7.4 Dagger-side two-way end-to-end acceptance through plan_execution.execute:
    malformed tool metadata or asset mismatch on either docs witness (links OR
    inventory) preserves raw native exit, observed_tool_metadata, tool_resolution_error,
    and legal sibling NativeResult inside the actual PlanExecution report.json &
    artifacts bundle while failing closed on satisfaction and report verification."""
    import subprocess

    from engineering_ci import check_contract, hygiene
    from engineering_ci import selection as real_selection

    _, collector = modules
    docs_def = check_contract.definition_for("docs")

    src_files = {
        "ci-selection.toml": (
            b'schema_version = 1\nframework = "pytest"\ntach = "tach.toml"\n'
            b'checks = ["docs"]\n'
        ),
        "ci-hygiene.toml": b'schema_version = 1\nchecks = ["docs"]\n',
        "tach.toml": b'source_roots = ["src"]\n[[modules]]\npath = "pkg"\ndepends_on = []\n',
        "src/pkg/__init__.py": b"",
        "README.md": b"# Hello\n",
    }
    disk = tmp_path / "r74_dagger_src"
    for rel, raw in src_files.items():
        target = disk / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    subprocess.run(["git", "init", "-q"], cwd=disk, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=disk, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=disk, check=True)
    subprocess.run(["git", "add", "-A"], cwd=disk, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=disk, check=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=disk,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    src_files["README.md"] = b"# Hello Updated\n"
    (disk / "README.md").write_bytes(src_files["README.md"])
    subprocess.run(["git", "add", "README.md"], cwd=disk, check=True)
    subprocess.run(["git", "commit", "-qm", "update readme"], cwd=disk, check=True)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=disk,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    cfg_model = real_selection.load_config(disk / "ci-selection.toml")
    cs = real_selection.changeset(disk, base=base_sha, head=head_sha, mode="commit")
    sel = real_selection.select(cs, cfg_model, root=disk)
    docs_plan = real_selection.plan(
        sel,
        config=cfg_model,
        config_path=disk / "ci-selection.toml",
        root=disk,
    )
    # Strip host git root so Dagger runs pure exported source mode with verified source_tree_id
    docs_plan["git"]["root"] = None
    docs_plan["git"]["source_tree_id"] = real_selection.directory_content_id(
        disk, version=2
    )
    docs_plan["git"]["source_tree_id_version"] = 2

    cases = [
        (
            "bad-links",
            {
                "name": "docs",
                "status": "passed",
                "exit_code": 0,
                "executable": "lychee",
                "access_id": "lychee/docs",
                "artifact_sha256": "bad-sha",
                "stdout": "ok",
                "stderr": "",
                "inventory": {
                    "tool": "git",
                    "executable": "git",
                    "exit_code": 0,
                    "access_id": "git/ls-files",
                    "stdout": "README.md\n",
                    "stderr": "",
                },
            },
            "tool_artifact_sha256_invalid",
            1,
            0,
        ),
        (
            "bad-inventory",
            {
                "name": "docs",
                "status": "passed",
                "exit_code": 0,
                "executable": "lychee",
                "access_id": "lychee/docs",
                "stdout": "ok",
                "stderr": "",
                "inventory": {
                    "tool": "git",
                    "executable": "git",
                    "exit_code": 0,
                    "access_id": "git/ls-files",
                    "tool_id": "wrong-dagger-git",
                    "tool_id_source": "eci_pinned_asset",
                    "stdout": "README.md\n",
                    "stderr": "",
                },
            },
            "result_tool_mismatch",
            0,
            1,
        ),
    ]

    class _DummyModule:
        pass

    for label, fake_docs_item, expected_err, bad_idx, good_idx in cases:
        monkeypatch.setattr(
            hygiene,
            "run",
            lambda _root, *_a, _item=fake_docs_item, **_kw: {
                "status": "passed",
                "inventory": dict(_item["inventory"]),
                "checks": [dict(_item)],
            },
        )
        pe = asyncio.run(
            collector.execute(
                _DummyModule(),
                MemoryFile(json.dumps(docs_plan)),
                MemoryDirectory(src_files),
                "3.14",
                "ci-weaver.toml",
            )
        )
        raw_report = asyncio.run(pe.report())
        report = json.loads(raw_report)
        # Artifacts bundle actually contains plan.json, report.json, and host/report.json
        assert "plan.json" in pe.artifacts.files
        assert "report.json" in pe.artifacts.files
        assert "host/report.json" in pe.artifacts.files
        archived_report = json.loads(pe.artifacts.files["report.json"])
        assert archived_report == report
        assert archived_report["source_handoff"]["host_report_sha256"] == (
            hashlib.sha256(pe.artifacts.files["host/report.json"].encode()).hexdigest()
        )

        docs_checks = [c for c in archived_report["checks"] if c.get("name") == "docs"]
        assert len(docs_checks) == 1, label
        native_results = docs_checks[0]["native_results"]
        assert len(native_results) == 2, label
        bad_nr = native_results[bad_idx]
        good_nr = native_results[good_idx]
        assert bad_nr["tool"] is None, label
        assert bad_nr["native_exit_code"] == 0, label
        assert bad_nr["evidence"]["tool_resolution_error"] == expected_err, label
        assert "observed_tool_metadata" in bad_nr["evidence"], label
        assert good_nr["tool"] is not None, label

        sat = check_contract.evaluate_check_satisfaction(docs_def, native_results)
        assert sat["status"] == "unsatisfied", label
