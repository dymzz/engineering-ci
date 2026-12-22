"""Pinned scanner policy, native exit-code semantics and report shaping."""

import asyncio
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
MODULES = ROOT / ".dagger/src/engineering_ci_module"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, MODULES / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


static = load("python_static_unit", "python_static.py")


def vulture_output(line=9, name="never_called", confidence=60):
    return (
        f"dead.py:{line}: unused function '{name}' ({confidence}% confidence)\n"
        f"dead.py:{line + 1}: unused variable 'left' (60% confidence)\n"
    )


def pyright_payload(errors=1, files=1, rule="reportReturnType"):
    diagnostics = [
        {
            "file": "typed.py",
            "severity": "error",
            "message": 'Type "str" is not assignable to return type "int"',
            "range": {"start": {"line": 5, "character": 11}},
            "rule": rule,
        }
    ][:errors]
    return json.dumps(
        {
            "version": static.SCANNER_VERSIONS["pyright"],
            "generalDiagnostics": diagnostics,
            "summary": {
                "filesAnalyzed": files,
                "errorCount": errors,
                "warningCount": 0,
                "informationCount": 0,
            },
        }
    )


def deptry_payload(code="DEP002", module="requests"):
    return json.dumps(
        [
            {
                "error": {
                    "code": code,
                    "message": f"'{module}' defined as a dependency but not used",
                },
                "module": module,
                "location": {"file": "pyproject.toml", "line": None, "column": None},
            }
        ]
    )


def pylint_payload(path="dup_a.py"):
    return json.dumps(
        [
            {
                "type": "refactor",
                "module": "dup_a",
                "obj": "build_record",
                "line": 5,
                "column": 0,
                "path": path,
                "symbol": "build_record",
                "message": "Similar lines in 2 files",
                "message-id": "R0801",
            }
        ]
    )


class PinnedVersionsTests(unittest.TestCase):
    def test_every_scanner_has_one_pinned_version(self):
        self.assertEqual(
            set(static.SCANNER_VERSIONS),
            {"vulture", "pyright", "deptry", "pylint"},
        )
        for tool, version in static.SCANNER_VERSIONS.items():
            with self.subTest(tool=tool):
                self.assertRegex(version, r"^\d+\.\d+(\.\d+)?$")
                expected = ["uvx", "--from", f"{tool}=={version}", tool]
                if tool == "pyright":
                    expected[2:3] = [
                        f"pyright[nodejs]=={version}",
                        "--with",
                        f"nodejs-wheel=={static.PYRIGHT_NODE_VERSION}",
                    ]
                self.assertEqual(static.runner_prefix(tool, version), expected)

    def test_runner_cannot_drift_from_the_pinned_version(self):
        with self.assertRaises(ValueError):
            static.runner_prefix("vulture", "2.15")
        with self.assertRaises(ValueError):
            static.runner_prefix("bandit", "1.0")

    def test_runner_keeps_the_consumer_environment_untouched(self):
        prefix = static.runner_prefix("deptry", static.SCANNER_VERSIONS["deptry"])
        self.assertNotIn("sync", prefix)
        self.assertNotIn("run", prefix)


class PolicyTests(unittest.TestCase):
    def test_unsafe_paths_and_options_are_rejected(self):
        for builder, kwargs in (
            (static.vulture_policy, {"scan_path": "../src"}),
            (static.vulture_policy, {"scan_path": "/etc"}),
            (static.vulture_policy, {"scan_path": "-q"}),
            (static.vulture_policy, {"scan_path": "D:/src"}),
            (static.vulture_policy, {"scan_path": "  "}),
            (static.vulture_policy, {"min_confidence": 101}),
            (static.vulture_policy, {"min_confidence": True}),
            (static.vulture_policy, {"exclude": "a\nb"}),
            (static.vulture_policy, {"whitelist_path": ".."}),
            (static.pyright_policy, {"config": "../pyproject.toml"}),
            (static.pyright_policy, {"level": "verbose"}),
            (static.pyright_policy, {"python_path": "relative/python"}),
            (static.pyright_policy, {"python_path": "/workspace/../etc/python"}),
            (static.pyright_policy, {"python_version": "3.14\n"}),
            (static.deptry_policy, {"scan_path": "/workspace/src"}),
            (static.deptry_policy, {"config": "-c"}),
            (static.deptry_policy, {"per_rule_ignores": "DEP001=x\n"}),
            (static.pylint_policy, {"scan_paths": []}),
            (static.pylint_policy, {"scan_paths": ["src"] * 33}),
            (static.pylint_policy, {"scan_paths": ["--rcfile"]}),
            (static.pylint_policy, {"min_similarity_lines": 0}),
            (static.pylint_policy, {"ignore_paths": ["src"] * 33}),
        ):
            with (
                self.subTest(builder=builder.__name__, kwargs=kwargs),
                self.assertRaises(ValueError),
            ):
                builder(**kwargs)

    def test_container_interpreter_path_is_accepted(self):
        policy = static.pyright_policy(python_path="/workspace/.venv/bin/python")
        self.assertEqual(policy["python_path"], "/workspace/.venv/bin/python")

    def test_default_policies_match_the_documented_scope(self):
        self.assertEqual(static.vulture_policy()["scan_path"], ".")
        self.assertEqual(static.deptry_policy()["scan_path"], "src")
        self.assertEqual(static.pylint_policy()["scan_paths"], ["src"])
        self.assertEqual(static.pylint_policy()["min_similarity_lines"], 4)
        self.assertEqual(static.pyright_policy()["level"], "")


class ArgumentTests(unittest.TestCase):
    def test_vulture_uses_native_confidence_exclude_and_whitelist(self):
        policy = static.vulture_policy(
            scan_path="src",
            min_confidence=80,
            exclude="tests/*",
            whitelist_path="tools/whitelist.py",
        )
        self.assertEqual(
            static.vulture_arguments(policy),
            [
                "--min-confidence",
                "80",
                "--exclude",
                "tests/*",
                "tools/whitelist.py",
                "src",
            ],
        )

    def test_pyright_requests_one_json_execution(self):
        policy = static.pyright_policy(
            scan_path="src",
            config="pyrightconfig.json",
            level="error",
            python_path="/workspace/.venv/bin/python",
            python_version="3.14",
        )
        arguments = static.pyright_arguments(policy)
        self.assertEqual(arguments[0], "--outputjson")
        self.assertEqual(arguments.count("--outputjson"), 1)
        self.assertNotIn("--level", arguments)
        self.assertEqual(arguments[-1], "src")
        self.assertIn("/workspace/.venv/bin/python", arguments)

    def test_pyright_preserves_native_validation_of_information_level(self):
        policy = static.pyright_policy(level="information")
        self.assertEqual(
            static.pyright_arguments(policy),
            ["--outputjson", "--level", "information", "."],
        )

    def test_pyright_uses_configured_roots_without_an_explicit_scan_path(self):
        policy = static.pyright_policy(scan_path="", config="pyproject.toml")
        self.assertEqual(
            static.pyright_arguments(policy),
            ["--outputjson", "--project", "pyproject.toml"],
        )

    def test_deptry_keeps_native_root_semantics(self):
        self.assertEqual(
            static.deptry_arguments(static.deptry_policy("src")),
            ["--no-ansi", "src"],
        )

    def test_pylint_enables_only_duplicate_code(self):
        arguments = static.pylint_arguments(
            static.pylint_policy(["src", "worker"], min_similarity_lines=6)
        )
        self.assertEqual(arguments[:2], ["--disable=all", "--enable=duplicate-code"])
        self.assertNotIn("--enable=all", arguments)
        self.assertEqual(arguments[-2:], ["src", "worker"])
        self.assertIn("6", arguments)
        # One run has to emit both the exit status and the native diagnostics.
        self.assertIn("--output-format=json", arguments)


class VultureSemanticsTests(unittest.TestCase):
    def report(self, exit_code, stdout=""):
        return static.static_report(static.vulture_policy("."), exit_code, stdout)

    def test_zero_is_clean_and_three_is_a_finding(self):
        self.assertEqual(self.report(0)["outcome"], "clean")
        found = self.report(3, vulture_output())
        self.assertEqual(found["outcome"], "findings")
        self.assertEqual(found["reason"], "dead_code_found")
        self.assertEqual(found["exit_code"], 3)

    def test_parse_and_input_errors_never_become_findings(self):
        for code in (1, 2, 127):
            with self.subTest(code=code):
                report = self.report(code)
                self.assertEqual(report["outcome"], "failure")
                self.assertEqual(report["finding_count"], 0)

    def test_findings_keep_native_text_location_and_confidence(self):
        report = self.report(3, vulture_output())
        self.assertEqual(report["finding_count"], 2)
        first = report["findings"][0]
        self.assertEqual(first["path"], "dead.py")
        self.assertEqual(first["line"], 9)
        self.assertEqual(first["confidence"], 60)
        self.assertIn("never_called", first["message"])

    def test_native_stdout_survives_into_the_report(self):
        report = self.report(3, vulture_output())
        self.assertIn("60% confidence", report["stdout"])
        self.assertIsNone(report["native_json"])


class PyrightSemanticsTests(unittest.TestCase):
    def report(self, exit_code, native="", *, stderr="", level=""):
        return static.static_report(
            static.pyright_policy(".", level=level),
            exit_code,
            stderr=stderr,
            native_raw=native,
        )

    def test_one_is_type_errors_and_zero_is_clean(self):
        for level in ("", "error", "warning"):
            with self.subTest(level=level):
                report = self.report(1, pyright_payload(), level=level)
                self.assertEqual(report["exit_code"], 1)
                self.assertEqual(report["outcome"], "findings")
                self.assertEqual(report["finding_count"], 1)
        self.assertEqual(self.report(0, pyright_payload(errors=0))["outcome"], "clean")

    def test_configuration_and_input_errors_stay_failures(self):
        cases = {2: "fatal_error", 3: "configuration_error", 4: "invalid_input"}
        for code, reason in cases.items():
            with self.subTest(code=code):
                report = self.report(code)
                self.assertEqual(report["outcome"], "failure")
                self.assertEqual(report["reason"], reason)

    def test_zero_analysed_files_is_not_executed_not_clean(self):
        report = self.report(0, pyright_payload(errors=0, files=0))
        self.assertEqual(report["outcome"], "not_executed")
        self.assertEqual(report["reason"], "no_applicable_source")
        self.assertTrue(any("analyzed 0 files" in x for x in report["limitations"]))

    def test_unresolved_imports_are_reported_as_a_limitation(self):
        report = self.report(1, pyright_payload(rule="reportMissingImports"))
        self.assertEqual(report["outcome"], "findings")
        self.assertTrue(
            any("did not resolve" in item for item in report["limitations"])
        )

    def test_only_import_warnings_make_type_analysis_incomplete(self):
        for rule, outcome in (
            ("reportMissingModuleSource", "failure"),
            ("reportUnusedImport", "clean"),
        ):
            with self.subTest(rule=rule):
                payload = json.loads(pyright_payload(rule=rule))
                payload["generalDiagnostics"][0]["severity"] = "warning"
                payload["summary"].update(errorCount=0, warningCount=1)
                report = self.report(0, json.dumps(payload))
                self.assertEqual(report["exit_code"], 0)
                self.assertEqual(report["outcome"], outcome)
                self.assertEqual(report["findings"][0]["rule"], rule)
                if outcome == "failure":
                    self.assertEqual(report["reason"], "pyright_analysis_incomplete")

                filtered = self.report(0, json.dumps(payload), level="error")
                self.assertEqual(filtered["exit_code"], 0)
                self.assertEqual(filtered["outcome"], outcome)
                self.assertEqual(filtered["reason"], report["reason"])
                self.assertEqual(filtered["limitations"], report["limitations"])
                self.assertEqual(filtered["native_json"], payload)
                self.assertEqual(filtered["finding_count"], 0)
                self.assertEqual(filtered["findings"], [])

    def test_warning_level_keeps_informational_import_limitations(self):
        payload = json.loads(pyright_payload())
        diagnostic = payload["generalDiagnostics"][0]
        payload["generalDiagnostics"] = [
            {**diagnostic, "severity": "warning", "rule": "reportUnusedImport"},
            {
                **diagnostic,
                "severity": "information",
                "rule": "reportMissingModuleSource",
            },
        ]
        payload["summary"].update(errorCount=0, warningCount=1, informationCount=1)
        native = json.dumps(payload)
        report = self.report(0, native, level="warning")
        self.assertEqual(report["outcome"], "failure")
        self.assertEqual(report["reason"], "pyright_analysis_incomplete")
        self.assertEqual(report["finding_count"], 1)
        self.assertEqual(report["findings"][0]["rule"], "reportUnusedImport")
        self.assertEqual(report["native_json"], payload)

    def test_missing_configured_source_makes_partial_analysis_incomplete(self):
        missing = 'File or directory "/workspace/src/contract.py" does not exist.'
        stderr = f"{missing}\n"
        report = self.report(0, pyright_payload(errors=0), stderr=stderr)
        self.assertEqual(report["native_json"]["summary"]["filesAnalyzed"], 1)
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["outcome"], "failure")
        self.assertEqual(report["reason"], "pyright_analysis_incomplete")
        self.assertEqual(report["limitations"], [missing])
        self.assertEqual(report["stderr"], stderr)

    def test_ignored_configuration_members_make_the_run_incomplete(self):
        # Messages observed from the pinned 1.1.414 CLI: the loader keeps running
        # with the rest of the configuration and the exit status stays 0.
        native_messages = (
            'Ignoring path "C:/w/contract.py" in "include" array because it is not relative.',
            'Ignoring path "C:/w/x" in "strict" array because it is not relative.',
            'Index 1 of "include" array should be a string.',
            'Config "include" entry must contain an array.',
            'Config contains unrecognized setting "bogusSetting".',
            'Config "reportArgumentType" entry must be true, false, "error", "warning", "information" or "none".',
            'Config "pythonVersion" field contains unsupported version.',
            'Config file "/workspace/missing.json" could not be read.',
            (
                'Circular reference in configuration file "extends" setting: '
                "/workspace/b.json extends /workspace/a.json"
            ),
        )
        for message in native_messages:
            with self.subTest(message=message):
                report = self.report(
                    0,
                    pyright_payload(errors=0),
                    stderr=f"Installed 5 packages\n{message}\n",
                )
                self.assertEqual(report["exit_code"], 0)
                self.assertEqual(report["outcome"], "failure")
                self.assertEqual(report["reason"], "pyright_analysis_incomplete")
                self.assertEqual(report["limitations"], [message])

    def test_every_configuration_diagnostic_is_kept_with_type_errors(self):
        first = 'Ignoring path "/a" in "include" array because it is not relative.'
        second = 'Config contains unrecognized setting "typo".'
        report = self.report(1, pyright_payload(), stderr=f"{first}\n{second}\r\n")
        self.assertEqual(report["outcome"], "findings")
        self.assertEqual(report["limitations"], [first, second])

    def test_configuration_diagnostics_are_bounded_but_counted(self):
        stderr = "".join(
            f'Index {index} of "include" array should be a string.\n'
            for index in range(static.MAX_CONFIG_LIMITATIONS + 4)
        )
        report = self.report(0, pyright_payload(errors=0), stderr=stderr)
        self.assertEqual(report["outcome"], "failure")
        self.assertEqual(len(report["limitations"]), static.MAX_CONFIG_LIMITATIONS + 1)
        self.assertIn("4 further", report["limitations"][-1])

    def test_ordinary_stderr_does_not_limit_a_clean_run(self):
        stderr = (
            "Downloading pyright (5.9MiB)\n"
            "Installed 5 packages in 5.68s\n"
            "No configuration file found.\n"
            "Config files are described in the documentation.\n"
        )
        report = self.report(0, pyright_payload(errors=0), stderr=stderr)
        self.assertEqual(report["outcome"], "clean")
        self.assertEqual(report["limitations"], [])

    def test_integrity_diagnostics_stay_locatable_under_filters_and_cuts(self):
        # Many ordinary warnings would fill findings/summary; the decisive
        # missing-import information must still be named in limitations under
        # level=error, which drops it from the displayed findings entirely.
        diagnostics = [
            {
                "file": f"noise{index}.py",
                "severity": "warning",
                "message": f"unused {index}",
                "range": {"start": {"line": index, "character": 0}},
                "rule": "reportUnusedImport",
            }
            for index in range(static.MAX_FINDINGS + 5)
        ]
        diagnostics.append(
            {
                "file": "missing_mod.py",
                "severity": "information",
                "message": "Import of missing_pkg could not be resolved from source",
                "range": {"start": {"line": 2, "character": 0}},
                "rule": "reportMissingModuleSource",
            }
        )
        payload = {
            "version": static.SCANNER_VERSIONS["pyright"],
            "generalDiagnostics": diagnostics,
            "summary": {
                "filesAnalyzed": len(diagnostics),
                "errorCount": 0,
                "warningCount": static.MAX_FINDINGS + 5,
                "informationCount": 1,
            },
        }
        report = self.report(0, json.dumps(payload), level="error")
        self.assertEqual(report["outcome"], "failure")
        self.assertEqual(report["reason"], "pyright_analysis_incomplete")
        self.assertEqual(report["finding_count"], 0)
        self.assertEqual(report["findings"], [])
        self.assertTrue(
            any("did not resolve" in item for item in report["limitations"])
        )
        self.assertTrue(
            any(
                "missing_mod.py:3 [reportMissingModuleSource]" in item
                and "missing_pkg" in item
                for item in report["limitations"]
            )
        )
        summary = static.findings_summary(report)
        self.assertIn("missing_mod.py:3 [reportMissingModuleSource]", summary)
        self.assertIn("missing_pkg", summary)

    def test_integrity_locations_survive_unfiltered_findings_truncation(self):
        # level="" keeps warnings in findings; the decisive import information is
        # last and would fall past MAX_FINDINGS without the limitations copy.
        diagnostics = [
            {
                "file": f"noise{index}.py",
                "severity": "warning",
                "message": f"unused {index}",
                "range": {"start": {"line": index, "character": 0}},
                "rule": "reportUnusedImport",
            }
            for index in range(static.MAX_FINDINGS + 5)
        ]
        diagnostics.append(
            {
                "file": "tail_import.py",
                "severity": "information",
                "message": "Import of missing_pkg could not be resolved from source",
                "range": {"start": {"line": 3, "character": 0}},
                "rule": "reportMissingModuleSource",
            }
        )
        payload = {
            "version": static.SCANNER_VERSIONS["pyright"],
            "generalDiagnostics": diagnostics,
            "summary": {
                "filesAnalyzed": len(diagnostics),
                "errorCount": 0,
                "warningCount": static.MAX_FINDINGS + 5,
                "informationCount": 1,
            },
        }
        report = self.report(0, json.dumps(payload))
        self.assertEqual(report["outcome"], "failure")
        self.assertEqual(report["omitted_findings"], 6)
        self.assertNotIn(
            "tail_import.py", [item["path"] for item in report["findings"]]
        )
        self.assertTrue(
            any(
                "tail_import.py:4 [reportMissingModuleSource]" in item
                for item in report["limitations"]
            )
        )
        self.assertIn(
            "tail_import.py:4 [reportMissingModuleSource]",
            static.findings_summary(report),
        )

    def test_integrity_diagnostics_are_bounded_but_counted(self):

        diagnostics = [
            {
                "file": f"imp{index}.py",
                "severity": "warning",
                "message": f"missing {index}",
                "range": {"start": {"line": 0, "character": 0}},
                "rule": "reportMissingImports",
            }
            for index in range(static.MAX_INTEGRITY_LIMITATIONS + 3)
        ]
        payload = {
            "version": static.SCANNER_VERSIONS["pyright"],
            "generalDiagnostics": diagnostics,
            "summary": {
                "filesAnalyzed": len(diagnostics),
                "errorCount": 0,
                "warningCount": len(diagnostics),
                "informationCount": 0,
            },
        }
        report = self.report(0, json.dumps(payload), level="error")
        self.assertEqual(report["outcome"], "failure")
        integrity_lines = [
            item for item in report["limitations"] if "reportMissingImports" in item
        ]
        self.assertEqual(len(integrity_lines), static.MAX_INTEGRITY_LIMITATIONS)
        self.assertTrue(
            any(
                "3 further integrity diagnostics omitted" in item
                for item in report["limitations"]
            )
        )
        self.assertIn(
            "imp0.py:1 [reportMissingImports]", static.findings_summary(report)
        )

    def test_native_diagnostics_and_version_are_preserved(self):
        report = self.report(1, pyright_payload())
        self.assertTrue(report["native_json_available"])
        self.assertEqual(report["observed_version"], static.SCANNER_VERSIONS["pyright"])
        self.assertEqual(report["findings"][0]["line"], 6)
        self.assertEqual(report["findings"][0]["rule"], "reportReturnType")

    def test_unparsable_native_output_is_a_limitation_not_a_crash(self):
        report = self.report(1, "{not json")
        self.assertFalse(report["native_json_available"])
        self.assertTrue(any("not valid JSON" in x for x in report["limitations"]))

    def test_incomplete_or_inconsistent_pyright_reports_fail_closed(self):
        invalid_cases = [
            (0, ""),
            (0, "{}"),
            (1, "{}"),
            (0, "[]"),
            (0, json.dumps({"version": "1.1.414", "generalDiagnostics": []})),
            (1, json.dumps({"version": "1.1.414", "generalDiagnostics": []})),
            (
                0,
                json.dumps(
                    {
                        "generalDiagnostics": [],
                        "summary": {
                            "filesAnalyzed": 1,
                            "errorCount": 0,
                            "warningCount": 0,
                            "informationCount": 0,
                        },
                    }
                ),
            ),
            (
                0,
                json.dumps(
                    {
                        "version": "1.1.414",
                        "generalDiagnostics": [],
                        "summary": {
                            "filesAnalyzed": "1",
                            "errorCount": 0,
                            "warningCount": 0,
                            "informationCount": 0,
                        },
                    }
                ),
            ),
            (
                1,
                json.dumps(
                    {
                        "version": "1.1.414",
                        "generalDiagnostics": [{"rule": "reportReturnType"}],
                        "summary": {
                            "filesAnalyzed": 1,
                            "errorCount": 1,
                            "warningCount": 0,
                            "informationCount": 0,
                        },
                    }
                ),
            ),
            (0, pyright_payload(errors=1, files=1)),
            (1, pyright_payload(errors=0, files=1)),
            (
                0,
                json.dumps(
                    {
                        "version": "1.1.414",
                        "generalDiagnostics": [],
                        "summary": {
                            "filesAnalyzed": 1,
                            "errorCount": 0,
                            "warningCount": 0,
                            "informationCount": 0,
                        },
                        "padding": "x" * (static.MAX_NATIVE_BYTES + 10),
                    }
                ),
            ),
        ]
        for code, raw in invalid_cases:
            with self.subTest(code=code, raw=raw[:80]):
                report = self.report(code, raw)
                self.assertEqual(report["outcome"], "failure")
                self.assertEqual(report["reason"], "pyright_report_unavailable")
                self.assertEqual(report["exit_code"], code)
                if len(raw.encode("utf-8")) > static.MAX_NATIVE_BYTES:
                    self.assertTrue(report["native_truncated"])
                    self.assertIsNone(report["native_json"])

    def test_missing_pyright_non_error_diagnostics_fail_closed(self):
        for count_field in ("warningCount", "informationCount"):
            with self.subTest(count_field=count_field):
                payload = json.loads(pyright_payload(errors=0, files=2))
                payload["summary"][count_field] = 1
                report = self.report(0, json.dumps(payload), level="error")
                self.assertEqual(report["outcome"], "failure")
                self.assertEqual(report["reason"], "pyright_report_unavailable")
                self.assertEqual(report["exit_code"], 0)
                self.assertEqual(report["native_json"], payload)

    def test_fatal_error_preserves_available_diagnostics_without_passing(self):
        report = self.report(2, pyright_payload(errors=1, files=1))
        self.assertEqual(report["outcome"], "failure")
        self.assertEqual(report["reason"], "fatal_error")
        self.assertEqual(report["finding_count"], 1)

    def test_malformed_diagnostic_rule_does_not_crash_facts(self):
        for bad_rule in (["reportMissingImports"], {"rule": "reportMissingImports"}):
            payload = json.dumps(
                {
                    "version": static.SCANNER_VERSIONS["pyright"],
                    "generalDiagnostics": [
                        {
                            "file": "typed.py",
                            "severity": "error",
                            "message": 'Type "str" is not assignable to return type "int"',
                            "range": {"start": {"line": 5, "character": 11}},
                            "rule": bad_rule,
                            "category": ["type"],
                        }
                    ],
                    "summary": {
                        "filesAnalyzed": 1,
                        "errorCount": 1,
                        "warningCount": 0,
                        "informationCount": 0,
                    },
                }
            )
            with self.subTest(bad_rule=bad_rule):
                report = self.report(1, payload)
                self.assertEqual(report["outcome"], "findings")
                self.assertEqual(report["finding_count"], 1)
                self.assertEqual(report["findings"][0]["rule"], "diagnostic")
                self.assertEqual(report["limitations"], [])


class DeptrySemanticsTests(unittest.TestCase):
    def report(self, exit_code, native=""):
        return static.static_report(
            static.deptry_policy("src"), exit_code, native_raw=native
        )

    def test_one_with_a_native_report_is_a_finding(self):
        report = self.report(1, deptry_payload())
        self.assertEqual(report["outcome"], "findings")
        self.assertEqual(report["findings"][0]["rule"], "DEP002")
        self.assertEqual(report["findings"][0]["module"], "requests")

    def test_one_without_a_native_report_is_a_crash_not_a_finding(self):
        # deptry exits 1 from an uncaught exception too.
        report = self.report(1, "")
        self.assertEqual(report["outcome"], "failure")
        self.assertEqual(report["reason"], "deptry_execution_error")
        self.assertEqual(report["finding_count"], 0)

    def test_two_is_an_input_error_and_zero_requires_an_empty_report(self):
        self.assertEqual(self.report(2)["reason"], "invalid_input")
        self.assertEqual(self.report(0, "[]")["outcome"], "clean")
        self.assertEqual(self.report(0, "")["reason"], "deptry_report_unavailable")
        self.assertEqual(
            self.report(0, deptry_payload())["reason"], "deptry_report_unavailable"
        )
        self.assertEqual(self.report(1, "[]")["reason"], "deptry_report_unavailable")


class PylintSemanticsTests(unittest.TestCase):
    def report(self, exit_code, native=""):
        return static.static_report(
            static.pylint_policy(["src"]), exit_code, native_raw=native
        )

    def test_refactor_bit_is_the_duplicate_code_finding(self):
        report = self.report(8, pylint_payload())
        self.assertEqual(report["outcome"], "findings")
        self.assertEqual(report["reason"], "duplicate_code_found")
        self.assertEqual(report["findings"][0]["rule"], "R0801")

    def test_warning_and_convention_bits_are_findings_too(self):
        for code in (4, 16, 12):
            with self.subTest(code=code):
                self.assertEqual(
                    self.report(code, pylint_payload())["outcome"], "findings"
                )

    def test_fatal_error_and_usage_bits_stay_failures(self):
        for code in (1, 2, 32, 3):
            with self.subTest(code=code):
                self.assertEqual(self.report(code)["outcome"], "failure")

    def test_findings_without_the_native_report_do_not_pass(self):
        report = self.report(8)
        self.assertEqual(report["outcome"], "failure")
        self.assertEqual(report["reason"], "pylint_report_unavailable")
        self.assertEqual(report["finding_count"], 0)

    def test_failure_bit_wins_over_a_finding_bit(self):
        report = self.report(2 | 8, pylint_payload())
        self.assertEqual(report["outcome"], "failure")

    def test_unparsable_target_is_not_a_complete_duplicate_scan(self):
        # Observed with pinned 4.1.3 under `--disable=all --enable=duplicate-code`:
        # an unparsable target still reports E0001, exits 2|8 and the R0801 for
        # the parsable files is kept next to it.
        payload = json.loads(pylint_payload("src/b.py"))
        payload.insert(
            0,
            {
                "type": "error",
                "module": "c",
                "obj": "",
                "line": 1,
                "column": 12,
                "path": "src/c.py",
                "symbol": "syntax-error",
                "message": "Parsing failed: 'invalid syntax (c, line 1)'",
                "message-id": "E0001",
            },
        )
        report = self.report(2 | 8, json.dumps(payload))
        self.assertEqual(report["outcome"], "failure")
        self.assertEqual(report["reason"], "pylint_execution_error")
        self.assertEqual(
            [item["rule"] for item in report["findings"]], ["E0001", "R0801"]
        )
        self.assertIn("E0001", static.findings_summary(report))

    def test_zero_is_clean_and_unknown_bits_are_failures(self):
        self.assertEqual(self.report(0, "[]")["outcome"], "clean")
        self.assertEqual(self.report(64)["reason"], "unknown_pylint_exit_code")

    def test_invalid_empty_or_inconsistent_pylint_reports_fail_closed(self):
        invalid_cases = [
            (0, ""),
            (0, "{}"),
            (0, "{not json"),
            (0, "true"),
            (0, pylint_payload()),
            (0, json.dumps([123])),
            (8, "[]"),
            (8, "{}"),
            (8, "{not json"),
            (8, json.dumps([{"path": "dup_a.py"}])),
            (
                8,
                json.dumps(
                    [
                        {
                            "type": "refactor",
                            "line": "5",
                            "path": "dup_a.py",
                            "symbol": "duplicate-code",
                            "message": "Similar lines in 2 files",
                            "message-id": "R0801",
                        }
                    ]
                ),
            ),
            (
                0,
                json.dumps([{"padding": "y" * (static.MAX_NATIVE_BYTES + 10)}]),
            ),
            (
                8,
                json.dumps([{"padding": "y" * (static.MAX_NATIVE_BYTES + 10)}]),
            ),
        ]
        for code, raw in invalid_cases:
            with self.subTest(code=code, raw=raw[:80]):
                report = self.report(code, raw)
                self.assertEqual(report["outcome"], "failure")
                self.assertEqual(report["reason"], "pylint_report_unavailable")
                self.assertEqual(report["exit_code"], code)
                if len(raw.encode("utf-8")) > static.MAX_NATIVE_BYTES:
                    self.assertTrue(report["native_truncated"])
                    self.assertIsNone(report["native_json"])


class ReportShapeTests(unittest.TestCase):
    def test_policy_keeps_only_the_caller_selectable_options(self):
        report = static.static_report(static.vulture_policy("src", 90), 0)
        self.assertEqual(
            set(report["policy"]),
            {"scan_path", "min_confidence", "exclude", "whitelist_path"},
        )
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["pinned_version"], static.SCANNER_VERSIONS["vulture"])

    def test_invalid_exit_codes_are_rejected(self):
        for code in (-1, 256, "0", 1.0, True):
            with self.subTest(code=code), self.assertRaises(ValueError):
                static.static_report(static.vulture_policy("."), code)

    def test_finding_lists_are_bounded_without_losing_the_count(self):
        output = "".join(
            f"a.py:{index}: unused variable 'x' (60% confidence)\n"
            for index in range(static.MAX_FINDINGS + 25)
        )
        report = static.static_report(static.vulture_policy("."), 3, output)
        self.assertEqual(len(report["findings"]), static.MAX_FINDINGS)
        self.assertEqual(report["finding_count"], static.MAX_FINDINGS + 25)
        self.assertEqual(report["omitted_findings"], 25)

    def test_streams_are_bounded_from_the_end(self):
        noise = "x" * (static.MAX_STREAM_CHARS + 500)
        report = static.static_report(static.vulture_policy("."), 1, "", noise)
        self.assertEqual(len(report["stderr"]), static.MAX_STREAM_CHARS)

    def test_oversized_native_output_is_flagged_not_silently_dropped(self):
        raw = json.dumps([{"padding": "y" * (static.MAX_NATIVE_BYTES + 10)}])
        report = static.static_report(static.deptry_policy("src"), 1, native_raw=raw)
        self.assertTrue(report["native_truncated"])
        self.assertIsNone(report["native_json"])
        self.assertTrue(any("1 MiB" in x for x in report["limitations"]))


class SameRunEvidenceTests(unittest.TestCase):
    def test_same_run_evidence_keeps_native_exit_summary_and_diagnostics(self):
        payload = json.loads(pyright_payload(errors=0))
        payload["generalDiagnostics"] = [
            {
                "file": "mod.py",
                "severity": "warning",
                "message": "Import of pkg could not be resolved from source",
                "range": {"start": {"line": 0, "character": 0}},
                "rule": "reportMissingModuleSource",
            }
        ]
        payload["summary"].update(errorCount=0, warningCount=1)
        report = static.static_report(
            static.pyright_policy(".", level="error"),
            0,
            native_raw=json.dumps(payload),
        )
        evidence = static.same_run_evidence(report)
        self.assertEqual(evidence["kind"], "static_same_run_evidence")
        self.assertEqual(evidence["exit_code"], 0)
        self.assertEqual(evidence["outcome"], "failure")
        self.assertEqual(evidence["native_summary"]["filesAnalyzed"], 1)
        self.assertEqual(evidence["findings"], [])
        self.assertTrue(
            any(
                "mod.py:1 [reportMissingModuleSource]" in item
                for item in evidence["limitations"]
            )
        )
        self.assertIsNone(evidence.get("native_json"))

    def test_clean_same_run_evidence_still_exposes_ordinary_warnings(self):
        payload = json.loads(pyright_payload(errors=0))
        payload["generalDiagnostics"] = [
            {
                "file": "used.py",
                "severity": "warning",
                "message": "Import of os is not accessed",
                "range": {"start": {"line": 0, "character": 0}},
                "rule": "reportUnusedImport",
            }
        ]
        payload["summary"].update(errorCount=0, warningCount=1)
        report = static.static_report(
            static.pyright_policy("."),
            0,
            native_raw=json.dumps(payload),
        )
        self.assertEqual(report["outcome"], "clean")
        evidence = static.same_run_evidence(report)
        self.assertEqual(evidence["finding_count"], 1)
        self.assertEqual(evidence["findings"][0]["rule"], "reportUnusedImport")
        self.assertEqual(evidence["limitations"], [])


class SummaryTests(unittest.TestCase):
    def test_summary_keeps_native_locations_and_limitations(self):
        report = static.static_report(
            static.pyright_policy("."),
            1,
            native_raw=pyright_payload(errors=1, files=0),
        )
        summary = static.findings_summary(report)
        self.assertIn("pyright 1.1.414 exit 1 (findings)", summary)
        self.assertIn("typed.py:6", summary)
        self.assertIn("reportReturnType", summary)
        self.assertIn("limitation:", summary)

    @staticmethod
    def warnings_then_error(warnings):
        def diagnostic(severity, index, rule):
            return {
                "file": f"m{index}.py",
                "severity": severity,
                "message": f"{severity} {index}",
                "range": {"start": {"line": index, "character": 0}},
                "rule": rule,
            }

        diagnostics = [
            diagnostic("warning", index, "reportUnusedImport")
            for index in range(warnings)
        ] + [diagnostic("error", warnings, "reportArgumentType")]
        return json.dumps(
            {
                "version": static.SCANNER_VERSIONS["pyright"],
                "generalDiagnostics": diagnostics,
                "summary": {
                    "filesAnalyzed": warnings + 1,
                    "errorCount": 1,
                    "warningCount": warnings,
                    "informationCount": 0,
                },
            }
        )

    def test_decisive_error_survives_both_truncation_levels(self):
        # 10 and 99 fit the summary and report; 11, 100 and 101 need one or both
        # cuts, and the only error is the last native diagnostic.
        for warnings in (10, 11, 99, 100, 101, 250):
            with self.subTest(warnings=warnings):
                report = static.static_report(
                    static.pyright_policy("."),
                    1,
                    native_raw=self.warnings_then_error(warnings),
                )
                total = warnings + 1
                self.assertEqual(report["outcome"], "findings")
                self.assertEqual(report["finding_count"], total)
                self.assertEqual(report["findings"][0]["severity"], "error")
                self.assertEqual(
                    report["omitted_findings"], max(0, total - static.MAX_FINDINGS)
                )
                summary = static.findings_summary(report)
                self.assertIn(f"m{warnings}.py", summary)
                self.assertIn("reportArgumentType", summary)
                shown = min(total, static.MAX_SUMMARY_FINDINGS)
                if total > shown:
                    self.assertIn(
                        f"{total - shown} additional findings omitted", summary
                    )
                else:
                    self.assertNotIn("additional findings omitted", summary)

    def test_severity_order_is_stable_within_one_severity(self):
        report = static.static_report(
            static.pyright_policy("."),
            1,
            native_raw=self.warnings_then_error(3),
        )
        self.assertEqual(
            [item["path"] for item in report["findings"]],
            ["m3.py", "m0.py", "m1.py", "m2.py"],
        )

    def test_finding_free_failure_still_shows_native_output(self):
        report = static.static_report(
            static.pylint_policy(["src"]), 1, stderr="ImportError: no astroid\n"
        )
        summary = static.findings_summary(report)
        self.assertIn("(failure)", summary)
        self.assertIn("ImportError", summary)


class StdoutJsonChannelTests(unittest.TestCase):
    def test_pyright_and_pylint_consume_stdout_json_when_native_raw_empty(self):
        pyright_findings = static.static_report(
            static.pyright_policy("."), 1, stdout=pyright_payload()
        )
        self.assertEqual(pyright_findings["outcome"], "findings")
        self.assertTrue(pyright_findings["native_json_available"])
        self.assertEqual(
            pyright_findings["observed_version"], static.SCANNER_VERSIONS["pyright"]
        )
        self.assertEqual(pyright_findings["findings"][0]["rule"], "reportReturnType")
        self.assertEqual(pyright_findings["findings"][0]["line"], 6)

        pyright_empty_scope = static.static_report(
            static.pyright_policy("."),
            0,
            stdout=pyright_payload(errors=0, files=0),
        )
        self.assertEqual(pyright_empty_scope["outcome"], "not_executed")
        self.assertEqual(pyright_empty_scope["reason"], "no_applicable_source")

        pyright_clean = static.static_report(
            static.pyright_policy("."), 0, stdout=pyright_payload(errors=0, files=1)
        )
        self.assertEqual(pyright_clean["outcome"], "clean")

        pylint_clean = static.static_report(
            static.pylint_policy(["src"]), 0, stdout="[]"
        )
        self.assertEqual(pylint_clean["outcome"], "clean")

        for code, bad_stdout in (
            (0, ""),
            (0, "{}"),
            (1, "{}"),
            (1, "{not json"),
        ):
            with self.subTest(code=code, bad_stdout=bad_stdout):
                failed = static.static_report(
                    static.pyright_policy("."), code, stdout=bad_stdout
                )
                self.assertEqual(failed["outcome"], "failure")
                self.assertEqual(failed["reason"], "pyright_report_unavailable")

        for code, bad_stdout in ((0, ""), (0, "{}"), (0, "{bad"), (8, "[]")):
            with self.subTest(pylint_code=code, bad_stdout=bad_stdout):
                failed = static.static_report(
                    static.pylint_policy(["src"]), code, stdout=bad_stdout
                )
                self.assertEqual(failed["outcome"], "failure")
                self.assertEqual(failed["reason"], "pylint_report_unavailable")

        pylint_findings = static.static_report(
            static.pylint_policy(["src"]), 8, stdout=pylint_payload()
        )
        self.assertEqual(pylint_findings["outcome"], "findings")
        self.assertEqual(pylint_findings["reason"], "duplicate_code_found")
        self.assertTrue(pylint_findings["native_json_available"])
        self.assertEqual(pylint_findings["findings"][0]["rule"], "R0801")

    def test_deptry_keeps_file_json_channel_distinct_from_stdout(self):
        stdout_only = static.static_report(
            static.deptry_policy("src"), 1, stdout=deptry_payload(), native_raw=""
        )
        self.assertEqual(stdout_only["outcome"], "failure")
        self.assertEqual(stdout_only["reason"], "deptry_execution_error")
        self.assertFalse(stdout_only["native_json_available"])

        from_file = static.static_report(
            static.deptry_policy("src"), 1, stdout="", native_raw=deptry_payload()
        )
        self.assertEqual(from_file["outcome"], "findings")
        self.assertTrue(from_file["native_json_available"])
        self.assertEqual(from_file["findings"][0]["rule"], "DEP002")

    def test_dagger_run_static_routes_stdout_json_and_deptry_file_channel(self):
        dagger_stub = types.ModuleType("dagger")
        dagger_stub.DefaultPath = lambda p: p
        dagger_stub.Ignore = lambda *p: p
        dagger_stub.check = lambda fn: fn
        dagger_stub.function = lambda fn=None, **kw: fn if fn else (lambda f: f)
        dagger_stub.object_type = lambda cls=None, **kw: cls if cls else (lambda c: c)
        dagger_stub.field = lambda *a, **kw: None
        dagger_stub.ReturnType = types.SimpleNamespace(ANY="ANY")
        dagger_stub.Directory = object
        dagger_stub.Secret = object
        dagger_stub.Container = object
        dagger_stub.File = object
        dagger_stub.dag = types.SimpleNamespace(cache_volume=lambda name: name)

        calls = []

        class FakeContainer:
            def __init__(self, payload_by_tool):
                self._payload = payload_by_tool

            def with_exec(self, args, **kwargs):
                calls.append(list(args))
                if len(args) >= 4 and args[:2] == ["python", "-c"]:
                    return FakeExecResult(0, self._payload["file_json"], "")
                return FakeExecResult(
                    self._payload["exit_code"],
                    self._payload["stdout"],
                    self._payload.get("stderr", ""),
                )

        class FakeExecResult:
            def __init__(self, code, stdout_text, stderr_text):
                self._code = code
                self._stdout = stdout_text
                self._stderr = stderr_text

            def with_exec(self, args, **kwargs):
                calls.append(list(args))
                return FakeExecResult(0, self._stdout_file(), "")

            def _stdout_file(self):
                return self._stderr

            async def exit_code(self):
                return self._code

            async def stdout(self):
                return self._stdout

            async def stderr(self):
                return self._stderr

        class DualExecResult(FakeExecResult):
            def __init__(self, code, stdout_text, stderr_text, file_json):
                super().__init__(code, stdout_text, stderr_text)
                self._file_json = file_json

            def _stdout_file(self):
                return self._file_json

        class DualFakeContainer(FakeContainer):
            def with_exec(self, args, **kwargs):
                calls.append(list(args))
                return DualExecResult(
                    self._payload["exit_code"],
                    self._payload["stdout"],
                    self._payload.get("stderr", ""),
                    self._payload.get("file_json", ""),
                )

        parent_src = str((ROOT / ".dagger/src").resolve())
        with (
            patch.dict(sys.modules, {"dagger": dagger_stub}),
            patch.object(sys, "path", [parent_src, *sys.path]),
        ):
            for name in list(sys.modules):
                if name == "engineering_ci_module" or name.startswith(
                    "engineering_ci_module."
                ):
                    sys.modules.pop(name, None)
            import engineering_ci_module.main as main_mod

            try:
                ci = main_mod.EngineeringCi()

                # Pyright stdout JSON:
                calls.clear()
                pyright_container = DualFakeContainer(
                    {"exit_code": 1, "stdout": pyright_payload(), "file_json": ""}
                )
                with patch.object(
                    ci, "_uv_container", return_value=pyright_container
                ) as mock_uv:
                    rep_pyright = asyncio.run(
                        ci._run_static(
                            object(),
                            "3.14",
                            static.pyright_policy("src", level="error"),
                        )
                    )
                self.assertEqual(
                    mock_uv.call_args.kwargs.get("system_packages"),
                    ("libatomic1",),
                )
                self.assertEqual(rep_pyright["outcome"], "findings")
                self.assertTrue(rep_pyright["native_json_available"])
                self.assertEqual(
                    rep_pyright["observed_version"], static.SCANNER_VERSIONS["pyright"]
                )
                self.assertEqual(rep_pyright["findings"][0]["rule"], "reportReturnType")
                self.assertEqual(len(calls), 1)
                self.assertIn("--outputjson", calls[0])
                self.assertNotIn("--level", calls[0])
                self.assertIn(f"nodejs-wheel=={static.PYRIGHT_NODE_VERSION}", calls[0])

                # Pylint stdout JSON:
                calls.clear()
                pylint_container = DualFakeContainer(
                    {"exit_code": 8, "stdout": pylint_payload(), "file_json": ""}
                )
                with patch.object(
                    ci, "_uv_container", return_value=pylint_container
                ) as mock_uv:
                    rep_pylint = asyncio.run(
                        ci._run_static(
                            object(),
                            "3.14",
                            static.pylint_policy(["src"]),
                        )
                    )
                self.assertEqual(mock_uv.call_args.kwargs.get("system_packages"), ())
                self.assertEqual(rep_pylint["outcome"], "findings")
                self.assertEqual(rep_pylint["reason"], "duplicate_code_found")
                self.assertTrue(rep_pylint["native_json_available"])
                self.assertEqual(rep_pylint["findings"][0]["rule"], "R0801")
                self.assertEqual(len(calls), 1)
                self.assertIn("--output-format=json", calls[0])

                # Deptry keeps file-based native_output channel distinct from stdout:
                calls.clear()
                deptry_container = DualFakeContainer(
                    {"exit_code": 1, "stdout": "", "file_json": deptry_payload()}
                )
                with patch.object(
                    ci, "_uv_container", return_value=deptry_container
                ) as mock_uv:
                    rep_deptry = asyncio.run(
                        ci._run_static(
                            object(),
                            "3.14",
                            static.deptry_policy("src"),
                            native_output=main_mod._DEPTRY_JSON,
                        )
                    )
                self.assertEqual(mock_uv.call_args.kwargs.get("system_packages"), ())
                self.assertEqual(rep_deptry["outcome"], "findings")
                self.assertEqual(rep_deptry["findings"][0]["rule"], "DEP002")
                self.assertEqual(len(calls), 2)
                self.assertIn("--json-output", calls[0])
                self.assertEqual(calls[1][:2], ["python", "-c"])
            finally:
                for name in list(sys.modules):
                    if name == "engineering_ci_module" or name.startswith(
                        "engineering_ci_module."
                    ):
                        sys.modules.pop(name, None)


class SourceBoundaryTests(unittest.TestCase):
    def test_public_source_noise_keeps_consumer_artifacts_builds_and_design(self):
        import ast

        contract_path = ROOT / "src" / "engineering_ci" / "ci_check_inputs.py"
        contract_text = contract_path.read_text(encoding="utf-8")
        contract_ast = ast.parse(contract_text)
        source_noise = next(
            ast.literal_eval(node.value)
            for node in contract_ast.body
            if isinstance(node, ast.Assign)
            and any(getattr(t, "id", None) == "SOURCE_NOISE" for t in node.targets)
        )
        for required_kept in (
            "build",
            "dist",
            ".artifacts",
            "**/.artifacts",
            "design",
            "guides",
            ".agent",
            ".work",
            ".tools",
            ".tmp",
            ".log",
            ".env",
            ".env.*",
            ".secrets",
            ".aws",
            ".ssh",
            ".docker",
            "**/*.local.toml",
            ".pytest_cache",
            "**/.pytest_cache",
            ".mypy_cache",
            "**/.mypy_cache",
            ".pyright",
            "**/.pyright",
            ".tach",
            "**/.tach",
            ".lycheecache",
            "**/.lycheecache",
            ".DS_Store",
            "Thumbs.db",
        ):
            self.assertNotIn(required_kept, source_noise)
        for required_noise in (
            ".git",
            ".venv",
            "**/.venv",
            "__pycache__",
            ".ruff_cache",
            "**/.ruff_cache",
        ):
            self.assertIn(required_noise, source_noise)

        repo_text = (MODULES / "repository.py").read_text(encoding="utf-8")
        self.assertIn("from engineering_ci.ci_check_inputs import", repo_text)
        for shared_name in (
            "HOST_SECRET_EXCLUDES",
            "HOST_LOCAL_EXCLUDES",
            "SOURCE_EXCLUDES",
            "WEAVER_DEFAULT_EXCLUDES",
            "WORKSPACE_SCRATCH",
        ):
            self.assertIn(shared_name, repo_text)
        for host_only in (
            ".env.*",
            ".docker",
            "**/*.local.toml",
            ".pytest_cache",
            ".mypy_cache",
            ".pyright",
            ".tach",
            ".lycheecache",
            ".DS_Store",
            "Thumbs.db",
        ):
            self.assertIn(host_only, contract_text)

        main_text = (MODULES / "main.py").read_text(encoding="utf-8")
        main_ast = ast.parse(main_text)
        root = next(
            node
            for node in main_ast.body
            if isinstance(node, ast.ClassDef) and node.name == "EngineeringCi"
        )
        method_nodes = {
            node.name: node
            for node in root.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        methods = {
            name: ast.get_source_segment(main_text, node) or ""
            for name, node in method_nodes.items()
        }
        self.assertNotIn("repository.SOURCE_EXCLUDES", methods["_uv_tool_container"])
        self.assertIn("_bound_public_source", methods["_uv_tool_container"])
        self.assertIn("_bound_public_source", methods["_uv_container"])
        self.assertIn("_bound_public_source", methods["_weaver_execution"])
        self.assertIn("self._run_tach(source)", methods["tach_check"])
        self.assertIn(
            "self._exec_uv_tool(source, argv, _bound_source=_bound_source)",
            methods["_run_tach"],
        )
        self.assertIn(
            "self._uv_tool_container(source, _bound_source=_bound_source)",
            methods["_exec_uv_tool"],
        )
        for caller, callee, source_arg in (
            ("tach_check", "_run_tach", "source"),
            ("_run_tach", "_exec_uv_tool", "source"),
            ("_exec_uv_tool", "_uv_tool_container", "source"),
            ("_uv_tool_container", "_bound_public_source", "source"),
            ("tach", "tach_check", "source"),
            ("tach", "_run_tach", "boundary_source"),
        ):
            with self.subTest(caller=caller, callee=callee):
                self.assertTrue(
                    any(
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == callee
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "self"
                        and node.args
                        and isinstance(node.args[0], ast.Name)
                        and node.args[0].id == source_arg
                        for node in ast.walk(method_nodes[caller])
                    )
                )
        self.assertIn(
            "repository_scan_filter_refusal", methods["_run_repository_script"]
        )
        self.assertIn(
            "_needs_unfiltered_scan_cross_check", methods["_run_repository_script"]
        )
        for weaver_method in ("weaver_registry", "weaver_live", "weaver_terminal"):
            self.assertIn("WEAVER_DEFAULT_EXCLUDES", methods[weaver_method])
        # The scanner and native version fixture prepare the same Node runtime.
        self.assertIn("system_packages", methods["_uv_container"])
        self.assertIn("_PYRIGHT_SYSTEM_PACKAGES", methods["_run_static"])
        self.assertIn("_PYRIGHT_SYSTEM_PACKAGES", methods["_static_fixture_versions"])
        uv_src = methods["_uv_container"]
        self.assertLess(uv_src.index("system_packages"), uv_src.index('"/workspace"'))

        plan_exec_text = (MODULES / "plan_execution.py").read_text(encoding="utf-8")
        self.assertIn("_overlay_bound_source", plan_exec_text)
        self.assertIn("_git_tree_members", plan_exec_text)
        self.assertIn("GIT_CONTEXT_EXCLUDES", plan_exec_text)
        self.assertIn("_verify_pre_execution_source_closure", plan_exec_text)
        self.assertNotIn("_restore_missing_bound_files", plan_exec_text)
        self.assertIn("source_delivery", plan_exec_text)
        self.assertIn("_accepts_bound_source_kwarg", plan_exec_text)
        native_results_text = (MODULES / "native_results.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("_downgrade_binding_source", native_results_text)
        self.assertIn("pre_execution_proof", native_results_text)
        self.assertIn("metadata_errors", native_results_text)
        self.assertNotIn("_WORKSPACE_CLOSURE_PROBE", native_results_text)


class AdoptionGateTests(unittest.TestCase):
    def test_extra_paths_join_the_same_vulture_command(self):
        policy = static.vulture_policy(
            "src",
            80,
            "tests/fixtures",
            "config/vulture_whitelist.py",
            [".dagger/src", "tests"],
        )
        self.assertEqual(
            static.vulture_arguments(policy),
            [
                "--min-confidence",
                "80",
                "--exclude",
                "tests/fixtures",
                "config/vulture_whitelist.py",
                "src",
                ".dagger/src",
                "tests",
            ],
        )
        self.assertEqual(
            set(static.static_report(static.vulture_policy("src", 80), 0)["policy"]),
            {"scan_path", "min_confidence", "exclude", "whitelist_path"},
        )

    def test_require_clean_rejects_an_injected_finding(self):
        clean = static.static_report(static.vulture_policy("src", 80), 0, "")
        static.require_clean(clean)
        report = static.static_report(
            static.vulture_policy("src", 80),
            3,
            "src/a.py:1: unused function 'f' (90% confidence)\n",
        )
        with self.assertRaises(RuntimeError) as caught:
            static.require_clean(report)
        self.assertIn("findings", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
