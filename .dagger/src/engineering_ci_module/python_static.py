"""Pinned Python static-analysis scanners driven through their native CLIs.

Dagger-independent on purpose: this module only builds argument vectors,
classifies the exit code the tool already produced and normalises the output
that tool emitted. It never re-runs a scan to render a report and never
re-implements a scanner's diagnostics.

A non-zero status counts as a finding only where the tool's own semantics say
so; a crash, a configuration error and an input error stay failures and never
turn into a pass.

Verification status of the tables below:

All four tools were executed against their pinned versions, and every code in
these tables was observed directly rather than taken from documentation:

- vulture: 0 clean, 3 dead code, 1 unparsable file or missing path.
- pyright: 0 clean, 1 type errors, 3 unparsable config, 4 missing path, and a
  `filesAnalyzed` of 0 under the tool's own exclude rules.
- deptry: 0 clean only with a valid empty JSON list, 1 with a valid non-empty
  report, 2 invalid input. Exit 0 or 1 without that report is a failure.
  deptry also exits 1 from an uncaught exception.
- pylint: 0 clean, 8 for the R0801 refactor message, with 1/2/32 reserved for
  fatal, error and usage failures. A duplicate group yields exactly one R0801
  that names both members inside its message.

Every table also fails closed: a code path that did not behave as described
becomes a `failure`, never a pass, so an unconfirmed reading cannot let a broken
scanner through.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import PurePosixPath

SCANNER_VERSIONS = {
    "vulture": "2.16",
    "pyright": "1.1.414",
    "deptry": "0.25.1",
    "pylint": "4.1.3",
}
PYRIGHT_NODE_VERSION = "24.19.0"

STDOUT_JSON_TOOLS = frozenset({"pyright", "pylint"})

MAX_NATIVE_BYTES = 1024 * 1024
MAX_STREAM_CHARS = 8000
MAX_FINDINGS = 100
MAX_SUMMARY_FINDINGS = 10

# Pyright reports an unresolved import as an ordinary diagnostic, but type
# checking is then incomplete. Keep it separately so a caller can state the
# limit instead of presenting a partial run as a clean one.
PYRIGHT_IMPORT_RULES = frozenset(
    {
        "reportMissingImports",
        "reportMissingModuleSource",
        "reportMissingTypeStubs",
    }
)
_PYRIGHT_FINDING_LEVELS = {
    "error": ("error",),
    "warning": ("error", "warning"),
}
# The report keeps at most MAX_FINDINGS entries and a summary shows fewer, so
# the entries that decide the outcome must come first. Python's sort is stable,
# so the native order is kept within one severity.
_PYRIGHT_SEVERITY_ORDER = {"error": 0, "warning": 1, "information": 2}

# Pyright's configuration loader reports a setting it cannot honour on stderr
# and then keeps running with the rest of the configuration, so the exit status
# can stay 0 for a run that never analysed an intended file or rule. These are
# the loader's own messages, matched by shape and never by re-parsing the
# configuration. Plain uv download/progress output does not match.
_PYRIGHT_CONFIG_DIAGNOSTIC = re.compile(
    r'^(?:File or directory ".+" does not exist\.'
    r'|Ignoring path ".+" in "[^"]+" array because it is not relative\.'
    r'|Index \d+ of "[^"]+" array should be a string\.'
    r'|Config contains unrecognized setting ".+"\.'
    r'|Config "[^"]+" (?:entry|field) .+\.'
    r'|Config file ".+" could not be (?:read|parsed)\.'
    r'|Circular reference in configuration file "extends" setting:.+)$'
)
MAX_CONFIG_LIMITATIONS = 10
# Completeness-driving import diagnostics stay in limitations so level filters
# and findings/summary truncation cannot drop the reason the run failed.
MAX_INTEGRITY_LIMITATIONS = 10

# pylint encodes the emitted message categories in the exit status. 1/2/32 are
# fatal, error and usage error; 4/8/16 are warning, refactor and convention.
_PYLINT_FINDING_BITS = 4 | 8 | 16
_PYLINT_FAILURE_BITS = 1 | 2 | 32

_PYRIGHT_FAILURES = {
    2: "fatal_error",
    3: "configuration_error",
    4: "invalid_input",
}

_VULTURE_LINE = re.compile(
    r"^(?P<path>.+?):(?P<line>\d+): (?P<message>.+?)"
    r"(?: \((?P<confidence>\d+)% confidence\))?$"
)


def _text(name: str, value: str, limit: int = 512) -> str:
    if (
        not isinstance(value, str)
        or len(value) > limit
        or any(char in value for char in "\0\r\n")
    ):
        raise ValueError(f"{name} must be a bounded single-line string")
    return value


def _relative_path(name: str, value: str) -> str:
    """Reject anything that could escape the workspace or become a flag."""
    value = _text(name, value)
    if not value.strip():
        raise ValueError(f"{name} must not be empty")
    normalised = value.replace("\\", "/")
    if (
        value.startswith("-")
        or PurePosixPath(normalised).is_absolute()
        or ".." in PurePosixPath(normalised).parts
        or re.match(r"^[A-Za-z]:", value)
    ):
        raise ValueError(f"{name} must be a relative workspace path")
    return value


def _integer(name: str, value: int, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer between {low} and {high}")
    return value


def _tool(name: str) -> tuple[str, str]:
    if name not in SCANNER_VERSIONS:
        raise ValueError(f"Unknown static-analysis scanner: {name}")
    return name, SCANNER_VERSIONS[name]


def _policy(tool: str, **options) -> dict:
    name, version = _tool(tool)
    return {
        "schema_version": 1,
        "tool": name,
        "pinned_version": version,
        **options,
    }


def vulture_policy(
    scan_path: str = ".",
    min_confidence: int = 0,
    exclude: str = "",
    whitelist_path: str = "",
    extra_paths: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """Vulture reports suspected dead code; an extra path acts as its whitelist.

    ``extra_paths`` adds further positional roots to that same command. The key
    is omitted when empty so an existing one-path policy keeps its shape.
    """
    policy = _policy(
        "vulture",
        scan_path=_relative_path("scan_path", scan_path),
        min_confidence=_integer("min_confidence", min_confidence, 0, 100),
        exclude=_text("exclude", exclude),
        whitelist_path=(
            _relative_path("whitelist_path", whitelist_path) if whitelist_path else ""
        ),
    )
    if extra_paths:
        policy["extra_paths"] = [
            _relative_path("extra_paths", item) for item in extra_paths
        ]
    return policy


def pyright_policy(
    scan_path: str = ".",
    config: str = "",
    level: str = "",
    python_path: str = "",
    python_version: str = "",
) -> dict:
    """Pyright keeps its own config discovery; only explicit inputs are added."""
    if level not in ("", "error", "warning", "information"):
        raise ValueError("level must be empty, error, warning or information")
    if python_path:
        python_path = _text("python_path", python_path)
        # Absolute is expected here: it names a path inside the check container.
        if not python_path.startswith("/") or ".." in PurePosixPath(python_path).parts:
            raise ValueError("python_path must be an absolute container path")
    return _policy(
        "pyright",
        scan_path=_relative_path("scan_path", scan_path) if scan_path != "" else "",
        config=_relative_path("config", config) if config else "",
        level=level,
        python_path=python_path,
        python_version=_text("python_version", python_version)
        if python_version
        else "",
    )


def deptry_policy(
    scan_path: str = "src",
    config: str = "",
    extend_exclude: str = "",
    per_rule_ignores: str = "",
) -> dict:
    """deptry compares declared dependencies against the imported modules."""
    return _policy(
        "deptry",
        scan_path=_relative_path("scan_path", scan_path),
        config=_relative_path("config", config) if config else "",
        extend_exclude=_text("extend_exclude", extend_exclude),
        per_rule_ignores=_text("per_rule_ignores", per_rule_ignores),
    )


def pylint_policy(
    scan_paths: list[str] | None = None,
    min_similarity_lines: int = 4,
    rcfile: str = "",
    ignore_paths: list[str] | None = None,
) -> dict:
    """Only R0801 duplicate-code is enabled; Ruff already covers the rest."""
    targets = list(scan_paths if scan_paths is not None else ["src"])
    ignored = list(ignore_paths if ignore_paths is not None else [])
    if not 1 <= len(targets) <= 32:
        raise ValueError("scan_paths must contain between 1 and 32 entries")
    if len(ignored) > 32:
        raise ValueError("ignore_paths must contain at most 32 entries")
    return _policy(
        "pylint",
        scan_paths=[_relative_path("scan_paths", item) for item in targets],
        min_similarity_lines=_integer(
            "min_similarity_lines", min_similarity_lines, 1, 100
        ),
        rcfile=_relative_path("rcfile", rcfile) if rcfile else "",
        ignore_paths=[_relative_path("ignore_paths", item) for item in ignored],
    )


def runner_prefix(tool: str, pinned_version: str) -> list[str]:
    """Run a pinned scanner in its own environment.

    uvx never touches the consumer's environment or lockfile, and the shared
    uv cache keeps repeat runs off the network.
    """
    name, version = _tool(tool)
    if pinned_version != version:
        raise ValueError(f"{name} is pinned to {version}")
    if name == "pyright":
        return [
            "uvx",
            "--from",
            f"pyright[nodejs]=={version}",
            "--with",
            f"nodejs-wheel=={PYRIGHT_NODE_VERSION}",
            name,
        ]
    return ["uvx", "--from", f"{name}=={version}", name]


def vulture_arguments(policy: dict, native_output: str = "") -> list[str]:
    args = ["--min-confidence", str(policy["min_confidence"])]
    if policy["exclude"]:
        args += ["--exclude", policy["exclude"]]
    if policy["whitelist_path"]:
        args.append(policy["whitelist_path"])
    return args + [policy["scan_path"], *policy.get("extra_paths", ())]


def pyright_arguments(policy: dict, native_output: str = "") -> list[str]:
    # --outputjson moves the native report onto stdout, so one execution still
    # yields the diagnostics, the counts and the tool's own version string.
    args = ["--outputjson"]
    if policy["config"]:
        args += ["--project", policy["config"]]
    if policy["level"] == "information":
        # Preserve the pinned native version's usage diagnostic for this value.
        args += ["--level", policy["level"]]
    if policy["python_path"]:
        args += ["--pythonpath", policy["python_path"]]
    if policy["python_version"]:
        args += ["--pythonversion", policy["python_version"]]
    # A positional path (even ".") overrides Pyright's configured include roots.
    if policy["scan_path"]:
        args.append(policy["scan_path"])
    return args


def deptry_arguments(policy: dict, native_output: str = "") -> list[str]:
    args = ["--no-ansi"]
    if policy.get("config"):
        args += ["--config", policy["config"]]
    if policy.get("extend_exclude"):
        args += ["--extend-exclude", policy["extend_exclude"]]
    if policy.get("per_rule_ignores"):
        args += ["--per-rule-ignores", policy["per_rule_ignores"]]
    if policy.get("requirements_files"):
        args += ["--requirements-files", policy["requirements_files"]]
    if policy.get("known_first_party"):
        args += ["--known-first-party", policy["known_first_party"]]
    if policy.get("package_module_name_map"):
        args += ["--package-module-name-map", policy["package_module_name_map"]]
    if native_output:
        # deptry only writes its structured report to a file; the same run
        # still produced the text diagnostics on stderr.
        args += ["--json-output", native_output]
    return args + [policy["scan_path"]]


def weaver_requirements_deptry_policy() -> dict:
    """deptry policy for the container entrypoint's own requirements file.

    The module ``[project]`` table makes deptry ignore ``--requirements-files``.
    This policy points ``--config`` at a file the check does not create, so the
    requirements file is the dependency source, and the scan root contains only
    the entrypoint. The pins stay in ``weaver-requirements.txt``.
    """
    return _policy(
        "deptry",
        scan_path=_relative_path("scan_path", ".deptry-weaver"),
        config=_relative_path("config", ".deptry-weaver/absent.toml"),
        extend_exclude="",
        per_rule_ignores="",
        requirements_files=_relative_path(
            "requirements_files", ".deptry-weaver/requirements.txt"
        ),
        known_first_party=_text("known_first_party", "weaver"),
        package_module_name_map=_text(
            "package_module_name_map",
            "PyYAML=yaml,grpcio=grpc,protobuf=google,opentelemetry-proto=opentelemetry",
        ),
    )


def pylint_arguments(policy: dict, native_output: str = "") -> list[str]:
    args = [
        "--disable=all",
        "--enable=duplicate-code",
        "--min-similarity-lines",
        str(policy["min_similarity_lines"]),
        "--persistent=no",
        # Findings without the structured report would drop the native
        # diagnostics, so the same execution must emit them as JSON.
        "--output-format=json",
    ]
    if policy["rcfile"]:
        args.append(f"--rcfile={policy['rcfile']}")
    if policy["ignore_paths"]:
        args += ["--ignore-paths", ",".join(policy["ignore_paths"])]
    return args + policy["scan_paths"]


ARGUMENTS = {
    "vulture": vulture_arguments,
    "pyright": pyright_arguments,
    "deptry": deptry_arguments,
    "pylint": pylint_arguments,
}


def _bounded_stream(text: str) -> str:
    return text if len(text) <= MAX_STREAM_CHARS else text[-MAX_STREAM_CHARS:]


def _load_native(raw: str) -> tuple[object | None, str | None]:
    if not raw.strip():
        return None, None
    if len(raw.encode("utf-8")) > MAX_NATIVE_BYTES:
        return None, "native structured output exceeds the 1 MiB report limit"
    try:
        return json.loads(raw), None
    except ValueError as exc:
        return None, f"native output is not valid JSON ({type(exc).__name__})"


def _vulture_facts(stdout: str) -> tuple[list[dict], list[str], None]:
    findings = []
    for line in stdout.splitlines():
        match = _VULTURE_LINE.match(line.strip())
        if not match:
            continue
        confidence = match.group("confidence")
        findings.append(
            {
                "rule": "unused-code",
                "path": match.group("path"),
                "line": int(match.group("line")),
                "message": match.group("message"),
                "confidence": int(confidence) if confidence else None,
            }
        )
    return findings, [], None


_PYLINT_VALID_TYPES = frozenset(
    {"fatal", "error", "warning", "refactor", "convention", "info"}
)
_PYRIGHT_VALID_SEVERITIES = frozenset({"error", "warning", "information"})


def _nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _valid_pyright_diagnostic(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    if not isinstance(item.get("file"), str):
        return False
    severity = item.get("severity")
    if not isinstance(severity, str) or severity not in _PYRIGHT_VALID_SEVERITIES:
        return False
    message = item.get("message")
    if not isinstance(message, str) or not message:
        return False
    if "range" in item:
        loc_range = item["range"]
        if not isinstance(loc_range, dict):
            return False
        start = loc_range.get("start")
        if not isinstance(start, dict) or not _nonneg_int(start.get("line")):
            return False
        if "character" in start and not _nonneg_int(start.get("character")):
            return False
    return True


def _pyright_report_valid(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    version = payload.get("version")
    if not isinstance(version, str) or not version.strip():
        return False
    diagnostics = payload.get("generalDiagnostics")
    if not isinstance(diagnostics, list) or not all(
        _valid_pyright_diagnostic(item) for item in diagnostics
    ):
        return False
    summary = payload.get("summary")
    if not isinstance(summary, dict):
        return False
    if not all(
        _nonneg_int(summary.get(key))
        for key in (
            "filesAnalyzed",
            "errorCount",
            "warningCount",
            "informationCount",
        )
    ):
        return False
    counts = Counter(item["severity"] for item in diagnostics)
    return all(
        summary[f"{severity}Count"] == counts[severity]
        for severity in _PYRIGHT_VALID_SEVERITIES
    )


def _valid_pylint_diagnostic(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    kind = item.get("type")
    if not isinstance(kind, str) or kind not in _PYLINT_VALID_TYPES:
        return False
    if not isinstance(item.get("path"), str) or not _nonneg_int(item.get("line")):
        return False
    for key in ("symbol", "message-id"):
        val = item.get(key)
        if not isinstance(val, str) or not val.strip():
            return False
    message = item.get("message")
    return isinstance(message, str) and bool(message)


def _pylint_report_valid(payload: object) -> bool:
    return isinstance(payload, list) and all(
        _valid_pylint_diagnostic(item) for item in payload
    )


def _format_finding_location(finding: dict) -> str:
    location = f"{finding.get('path') or '?'}:{finding.get('line') or '?'}"
    rule = f" [{finding['rule']}]" if finding.get("rule") else ""
    return f"{location}{rule} {finding.get('message') or ''}".rstrip()


def _pyright_facts(payload: object) -> tuple[list[dict], list[str], str | None]:
    if not isinstance(payload, dict):
        return [], [], None
    limitations, findings, integrity = [], [], []
    raw_diagnostics = payload.get("generalDiagnostics")
    for item in raw_diagnostics if isinstance(raw_diagnostics, list) else ():
        if not isinstance(item, dict):
            continue
        loc_range = item.get("range")
        start = loc_range.get("start") if isinstance(loc_range, dict) else None
        raw_line = start.get("line") if isinstance(start, dict) else None
        raw_rule = item.get("rule")
        rule = raw_rule if isinstance(raw_rule, str) else ""
        category = item.get("category")
        fallback_rule = (
            category if isinstance(category, str) and category else "diagnostic"
        )
        finding = {
            "rule": rule or fallback_rule,
            "path": item.get("file") if isinstance(item.get("file"), str) else "",
            "line": raw_line + 1 if _nonneg_int(raw_line) else None,
            "message": item.get("message")
            if isinstance(item.get("message"), str)
            else "",
            "severity": item.get("severity")
            if isinstance(item.get("severity"), str)
            else "",
        }
        findings.append(finding)
        if rule in PYRIGHT_IMPORT_RULES:
            integrity.append(_format_finding_location(finding))
    summary = payload.get("summary")
    if isinstance(summary, dict) and summary.get("filesAnalyzed") == 0:
        limitations.append(
            "pyright analyzed 0 files; the requested scope holds no applicable "
            "Python source under pyright's own exclude rules"
        )
    if integrity:
        limitations.append(
            f"{len(integrity)} import(s) did not resolve in the check environment; "
            "type results for those modules are incomplete"
        )
        limitations.extend(integrity[:MAX_INTEGRITY_LIMITATIONS])
        if len(integrity) > MAX_INTEGRITY_LIMITATIONS:
            limitations.append(
                f"{len(integrity) - MAX_INTEGRITY_LIMITATIONS} further integrity "
                "diagnostics omitted"
            )
    if not _pyright_report_valid(payload):
        limitations.append(
            "pyright native structured report is missing required fields or has invalid types"
        )
    version = payload.get("version")
    return findings, limitations, version if isinstance(version, str) else None


def _valid_deptry_diagnostic(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    module = item.get("module")
    if not isinstance(module, str) or not module.strip():
        return False
    error = item.get("error")
    if not isinstance(error, dict):
        return False
    code = error.get("code")
    message = error.get("message")
    if (
        not isinstance(code, str)
        or not code.strip()
        or not isinstance(message, str)
        or not message
    ):
        return False
    location = item.get("location")
    if not isinstance(location, dict):
        return False
    file_path = location.get("file")
    if not isinstance(file_path, str) or not file_path:
        return False
    for coord in ("line", "column"):
        val = location.get(coord)
        if val is not None and not _nonneg_int(val):
            return False
    return True


def _deptry_report_valid(payload: object) -> bool:
    return isinstance(payload, list) and all(
        _valid_deptry_diagnostic(item) for item in payload
    )


def _deptry_facts(payload: object) -> tuple[list[dict], list[str], None]:
    if payload is None:
        return [], [], None
    if not isinstance(payload, list):
        return [], ["deptry native structured report must be a JSON list"], None
    findings = []
    malformed = 0
    for item in payload:
        if not _valid_deptry_diagnostic(item):
            malformed += 1
            continue
        error = item["error"]
        location = item["location"]
        findings.append(
            {
                "rule": error["code"],
                "path": location["file"],
                "line": location.get("line"),
                "message": error["message"],
                "module": item["module"],
            }
        )
    limitations = (
        [
            (
                f"deptry native structured report contained {malformed} malformed "
                "or incomplete violation entry(ies)"
            )
        ]
        if malformed
        else []
    )
    return findings, limitations, None


def _pylint_facts(payload: object) -> tuple[list[dict], list[str], None]:
    if not isinstance(payload, list):
        return [], [], None
    findings = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        findings.append(
            {
                "rule": item.get("message-id") or "",
                "path": item.get("path") or "",
                "line": item.get("line"),
                "message": item.get("message") or "",
                "symbol": item.get("symbol") or "",
            }
        )
    limitations = (
        []
        if _pylint_report_valid(payload)
        else ["pylint native structured report is missing required fields or invalid"]
    )
    return findings, limitations, None


FACTS = {
    "vulture": _vulture_facts,
    "pyright": _pyright_facts,
    "deptry": _deptry_facts,
    "pylint": _pylint_facts,
}


def _classify_vulture(exit_code, findings, native, limitations) -> tuple[str, str]:
    if exit_code == 0:
        return "clean", "no_dead_code_found"
    if exit_code == 3:
        return "findings", "dead_code_found"
    # 1 covers an unparsable file and a missing path; neither is a finding.
    return "failure", "vulture_execution_error"


def _classify_pyright(exit_code, findings, native, limitations) -> tuple[str, str]:
    if exit_code == 0:
        if not _pyright_report_valid(native) or native["summary"]["errorCount"] != 0:
            return "failure", "pyright_report_unavailable"
        if native["summary"]["filesAnalyzed"] == 0:
            return "not_executed", "no_applicable_source"
        if limitations:
            return "failure", "pyright_analysis_incomplete"
        return "clean", "no_type_errors"
    if exit_code == 1:
        if (
            not _pyright_report_valid(native)
            or native["summary"]["errorCount"] == 0
            or not findings
        ):
            return "failure", "pyright_report_unavailable"
        return "findings", "type_errors_reported"
    return "failure", _PYRIGHT_FAILURES.get(exit_code, "pyright_execution_error")


def _classify_deptry(exit_code, findings, native, limitations) -> tuple[str, str]:
    if exit_code == 0:
        if not _deptry_report_valid(native) or native:
            return "failure", "deptry_report_unavailable"
        return "clean", "no_dependency_issues"
    if exit_code == 1:
        # deptry exits 1 both for violations and uncaught errors; only a valid
        # non-empty structured report proves dependency findings were emitted.
        if _deptry_report_valid(native) and findings:
            return "findings", "dependency_issues_found"
        if isinstance(native, list):
            return "failure", "deptry_report_unavailable"
        return "failure", "deptry_execution_error"
    if exit_code == 2:
        return "failure", "invalid_input"
    return "failure", "deptry_execution_error"


def _classify_pylint(exit_code, findings, native, limitations) -> tuple[str, str]:
    if exit_code == 0:
        if not _pylint_report_valid(native) or native:
            return "failure", "pylint_report_unavailable"
        return "clean", "no_duplicate_code"
    if exit_code & _PYLINT_FAILURE_BITS:
        return "failure", "pylint_execution_error"
    if exit_code & _PYLINT_FINDING_BITS:
        # Findings without a valid non-empty structured report would drop the
        # native diagnostics, so treat missing/corrupted output as a failure.
        if _pylint_report_valid(native) and native:
            return "findings", "duplicate_code_found"
        return "failure", "pylint_report_unavailable"
    return "failure", "unknown_pylint_exit_code"


CLASSIFIERS = {
    "vulture": _classify_vulture,
    "pyright": _classify_pyright,
    "deptry": _classify_deptry,
    "pylint": _classify_pylint,
}


def static_report(
    policy: dict,
    exit_code: int,
    stdout: str = "",
    stderr: str = "",
    native_raw: str = "",
) -> dict:
    """Normalise one finished scan. Nothing here starts a second execution."""
    if type(exit_code) is not int or not 0 <= exit_code <= 255:
        raise ValueError("Invalid original scanner exit code")
    tool = policy["tool"]
    if tool not in CLASSIFIERS:
        raise ValueError(f"Unknown static-analysis scanner: {tool}")
    structured_raw = native_raw or (stdout if tool in STDOUT_JSON_TOOLS else "")
    native, native_note = _load_native(structured_raw)
    findings, limitations, observed = FACTS[tool](
        native if tool != "vulture" else stdout
    )
    if native_note:
        limitations.append(native_note)
    if tool == "pyright":
        # The native loader can ignore a configured path or setting and still
        # return 0; keep each such diagnostic so the run is not called clean.
        config_lines = [
            line
            for raw_line in stderr.splitlines()
            if _PYRIGHT_CONFIG_DIAGNOSTIC.match(line := raw_line.strip())
        ]
        limitations.extend(config_lines[:MAX_CONFIG_LIMITATIONS])
        if len(config_lines) > MAX_CONFIG_LIMITATIONS:
            limitations.append(
                f"{len(config_lines) - MAX_CONFIG_LIMITATIONS} further pyright "
                "configuration diagnostics omitted"
            )
    outcome, reason = CLASSIFIERS[tool](exit_code, findings, native, limitations)
    # Project the findings after the full diagnostics have decided completeness.
    if tool == "pyright":
        if severities := _PYRIGHT_FINDING_LEVELS.get(policy.get("level")):
            findings = [
                finding for finding in findings if finding["severity"] in severities
            ]
        findings.sort(
            key=lambda finding: _PYRIGHT_SEVERITY_ORDER.get(finding["severity"], 3)
        )
    truncated = len(structured_raw.encode("utf-8")) > MAX_NATIVE_BYTES
    return {
        "schema_version": 1,
        "tool": tool,
        "pinned_version": policy["pinned_version"],
        "observed_version": observed,
        "policy": {
            key: value
            for key, value in policy.items()
            if key not in {"schema_version", "tool", "pinned_version"}
        },
        "exit_code": exit_code,
        "outcome": outcome,
        "reason": reason,
        "finding_count": len(findings),
        "findings": findings[:MAX_FINDINGS],
        "omitted_findings": max(0, len(findings) - MAX_FINDINGS),
        "limitations": limitations,
        "native_json_available": native is not None,
        "native_json": None if truncated else native,
        "native_truncated": truncated,
        "stdout": _bounded_stream(stdout),
        "stderr": _bounded_stream(stderr),
    }


def same_run_evidence(report: dict) -> dict:
    """Facts from one finished scan for Verify/CI to keep with that Check.

    Full native_json can exceed useful log size; the bounded findings,
    limitations and native summary still identify the same execution's
    configuration result, diagnostics and exit. Callers must emit this from
    the Check that produced the report, never from a second scan.
    """
    native = report.get("native_json")
    summary = native.get("summary") if isinstance(native, dict) else None
    return {
        "schema_version": 1,
        "kind": "static_same_run_evidence",
        "tool": report["tool"],
        "pinned_version": report["pinned_version"],
        "observed_version": report.get("observed_version"),
        "policy": report.get("policy"),
        "exit_code": report["exit_code"],
        "outcome": report["outcome"],
        "reason": report["reason"],
        "finding_count": report["finding_count"],
        "findings": report["findings"],
        "omitted_findings": report["omitted_findings"],
        "limitations": report["limitations"],
        "native_json_available": report["native_json_available"],
        "native_truncated": report["native_truncated"],
        "native_summary": summary if isinstance(summary, dict) else None,
        "stderr": report.get("stderr"),
    }


def require_clean(report: dict) -> None:
    """Raise when one finished scan is not clean. This does not start a scan."""
    if report.get("outcome") != "clean":
        raise RuntimeError(findings_summary(report))


def findings_summary(report: dict) -> str:
    """Compact explanation for a Dagger function that raises on demand."""
    lines = [
        (
            f"{report['tool']} {report['pinned_version']} exit {report['exit_code']} "
            f"({report['outcome']}): {report['reason']}"
        )
    ]
    shown = report["findings"][:MAX_SUMMARY_FINDINGS]
    for item in shown:
        lines.append(f"- {_format_finding_location(item)}")
    # The report holds at most MAX_FINDINGS entries and this summary fewer, so
    # count against what is shown here, not against what the report dropped.
    if omitted := report["finding_count"] - len(shown):
        lines.append(f"{omitted} additional findings omitted")
    lines += [f"limitation: {item}" for item in report["limitations"]]
    if not report["findings"]:
        tail = (report["stderr"] or report["stdout"] or "no diagnostics")[-1500:]
        lines.append(tail)
    return "\n".join(lines)
