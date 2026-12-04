# /// script
# requires-python = ">=3.11"
# dependencies = ["jsonschema==4.26.0"]
# ///
"""Opt-in review experiment consumer; not an ECI check or approval gate."""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from jsonschema import Draft202012Validator

VIEWS = {"specification": "S", "structure": "T", "behavior": "B", "verification": "V"}
POLICY = Path(__file__).resolve().parents[2] / "architecture"


def read_json(path):
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_pairs)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_policy_files(policy_dir):
    """Bind local contracts through the already identified entry digest."""
    entry = policy_dir / "eci-review-requirements.md"
    raw = entry.read_bytes()
    commitments = re.findall(
        rb"^Policy manifest SHA-256: `([0-9a-f]{64})`$", raw, re.MULTILINE
    )
    manifest_path = policy_dir / "review" / "policy-manifest.json"
    if len(commitments) != 1 or digest(manifest_path) != commitments[0].decode("ascii"):
        raise ValueError("review policy manifest commitment mismatch")
    manifest = read_json(manifest_path)
    expected = {
        "A0-baseline.md",
        "A1-specification.md",
        "A2-structure.md",
        "A3-behavior.md",
        "A4-verification.md",
        "A5-reconciliation.md",
        "delivery.md",
        "result-format.md",
    }
    if not isinstance(manifest, dict) or set(manifest) != {"files"}:
        raise ValueError("review policy manifest invalid")
    files = manifest["files"]
    if not isinstance(files, dict) or set(files) != expected:
        raise ValueError("review policy manifest file set mismatch")
    for name, sha in sorted(files.items()):
        if not isinstance(sha, str) or digest(manifest_path.parent / name) != sha:
            raise ValueError(f"review policy file digest mismatch: {name}")
    return hashlib.sha256(raw).hexdigest()


def validate_shape_and_binding(
    result, schema, policy, subject, head, base, views, task_kind
):
    """Check result against independently selected scope and exact policy bytes."""
    errors = [
        f"{error.json_path}: {error.message}"
        for error in Draft202012Validator(schema).iter_errors(result)
    ]
    if errors:
        return errors
    actual = result["baseline"]
    if (actual["subject"], actual["head"], actual["base"]) != (subject, head, base):
        errors.append("baseline differs from actual request")
    if actual["task_kind"] != task_kind:
        errors.append("task kind differs from actual request")
    if result["policy"] != policy:
        errors.append("policy digest differs from loaded policy")
    if set(result["requested_viewpoints"]) != views:
        errors.append("requested viewpoints differ from actual request")
    active = set(result["centers"])
    complete = result["result_kind"] in {"complete_request", "aggregate"}
    if not active <= views or (complete and active != views):
        errors.append("center coverage differs from requested scope")

    def index(records, label):
        by_id = {}
        for record in records:
            key = record["id"]
            if key in by_id:
                errors.append(f"duplicate {label} id: {key}")
            by_id[key] = record
        return by_id

    evidence = index(result["evidence"], "evidence")
    findings = index(result["findings"], "finding")
    cited_findings = set()
    incomplete = []
    active_rules = set()

    def check_refs(refs, registry, label):
        for key in set(refs) - registry.keys():
            errors.append(f"{label}: unresolved reference {key}")

    for view, rules in result["centers"].items():
        expected = {f"ECI-{VIEWS[view]}{i:02}" for i in range(1, 9)}
        if complete and rules.keys() != expected:
            errors.append(f"{view}: missing rule families")
        for key, rule in rules.items():
            active_rules.add(key)
            check_refs(rule["evidence_refs"], evidence, key)
            if rule["coverage"] not in {"reviewed", "not_applicable"} or rule[
                "discovery"
            ] not in {"bounded_complete", "not_applicable"}:
                incomplete.append(key)
            for check in rule["checks"]:
                check_refs(check["evidence_refs"], evidence, key)
                check_refs(check["finding_refs"], findings, key)
                cited_findings.update(check["finding_refs"])
                if check["assessment"] == "violated" and not any(
                    findings.get(f, {}).get("status") in {"blocking", "nonblocking"}
                    for f in check["finding_refs"]
                ):
                    errors.append(f"{key}: violation requires an open finding")
                if check["assessment"] == "unknown":
                    incomplete.append(key)
    for item in result["unresolved"]:
        if item["rule_id"] not in active_rules:
            errors.append(f"unresolved item outside reported rules: {item['rule_id']}")
    for key, finding in findings.items():
        check_refs(finding["evidence_refs"], evidence, key)
        if key not in cited_findings:
            errors.append(f"finding not linked to a rule check: {key}")
    if result["disposition"]["recommendation"] == "accept" and (
        not complete
        or incomplete
        or result["unresolved"]
        or any(f["status"] == "blocking" for f in findings.values())
    ):
        errors.append("accept requires complete requested coverage without blockers")
    return errors


def fact_ref(value):
    """Content identity, not a new engineering object registry."""
    encoded = json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def check_ref(rule_id, check):
    return fact_ref([rule_id, sorted(check["subject_refs"]), check["property"]])


def rules_of(result):
    for rules in result["centers"].values():
        yield from rules.items()


def incomplete_rule(rule):
    return rule["coverage"] not in {"reviewed", "not_applicable"} or rule[
        "discovery"
    ] not in {"bounded_complete", "not_applicable"}


def validate_obligations(result):
    """Compare concrete unknown properties and incomplete rules with open work."""
    errors = []
    by_rule = {}
    for item in result["unresolved"]:
        by_rule.setdefault(item["rule_id"], []).append(item)
    for key, rule in rules_of(result):
        unknown = {}
        seen = set()
        for check in rule["checks"]:
            identity = check_ref(key, check)
            if identity in seen:
                errors.append(f"{key}: duplicate property identity {identity}")
            seen.add(identity)
            if check["assessment"] == "unknown":
                unknown[identity] = set(check["subject_refs"])
        entries = by_rule.get(key, [])
        if (incomplete_rule(rule) or unknown) and not entries:
            errors.append(
                f"{key}: incomplete coverage or unknown check requires unresolved work"
            )
        accounted = set()
        for item in entries:
            for identity in item["check_refs"]:
                if identity not in unknown:
                    errors.append(
                        f"{key}: unresolved reference is not a current unknown check: {identity}"
                    )
                elif not unknown[identity] <= set(item["subject_refs"]):
                    errors.append(f"{key}: unresolved subjects do not cover {identity}")
                else:
                    accounted.add(identity)
        for identity in sorted(unknown.keys() - accounted):
            errors.append(
                f"{key}: unknown check lacks concrete unresolved reference: {identity}"
            )
    return errors


def facts_of(result):
    """Index existing records for comparison; local evidence ID renumbering is harmless."""
    evidence = {
        item["id"]: {k: v for k, v in item.items() if k != "id"}
        for item in result["evidence"]
    }
    facts = {}

    def add(kind, rule, item):
        # Preserve actual referenced evidence content rather than trusting a reused E-number.
        normalized = dict(item)
        if "evidence_refs" in normalized:
            normalized["evidence_refs"] = sorted(
                fact_ref(evidence[k]) for k in item["evidence_refs"]
            )
        if "subject_refs" in normalized:
            normalized["subject_refs"] = sorted(normalized["subject_refs"])
        if "finding_refs" in normalized:
            normalized["finding_refs"] = sorted(normalized["finding_refs"])
        if "check_refs" in normalized:
            normalized["check_refs"] = sorted(normalized["check_refs"])
            if not normalized["check_refs"]:
                del normalized["check_refs"]
        record = {"kind": kind, "rule_id": rule, "record": normalized}
        facts[fact_ref(record)] = {**record, "record": item}
        if kind == "check":
            facts[fact_ref(record)]["check_identity"] = check_ref(rule, item)

    for key, rule in rules_of(result):
        add(
            "rule_state",
            key,
            {k: v for k, v in rule.items() if k not in {"checks", "limitations"}},
        )
        for check in rule["checks"]:
            add("check", key, check)
        for limitation in rule["limitations"]:
            add("limitation", key, {"text": limitation})
    for item in result["unresolved"]:
        add("unresolved", item["rule_id"], item)
    for item in result["findings"]:
        add("finding", None, item)
    return facts


def is_open(fact):
    kind, item = fact["kind"], fact["record"]
    return (
        kind in {"limitation", "unresolved"}
        or kind == "rule_state"
        and incomplete_rule(item)
        or kind == "check"
        and item["assessment"] != "satisfied"
        or kind == "finding"
        and item["status"] != "resolved"
    )


def compatible_disposition(old, target, entry):
    """Check the shape of a disposition, not whether its engineering rationale is true."""
    kind, action = old["kind"], entry["action"]
    before, after = old["record"], target["record"]
    same_rule = old["rule_id"] == target["rule_id"]
    if kind == "finding":
        if target["kind"] != "finding":
            return False
        if action == "deduplicated":
            # The explicit source fact and surviving Finding retain both identities.
            return before["id"] != after["id"] and (not is_open(old) or is_open(target))
        # Ordinary updates, closure and transfer retain the original Finding ID.
        if before["id"] != after["id"]:
            return False
        if action in {"resolved", "not_applicable"}:
            return after["status"] == "resolved"
        if action == "transferred":
            return (
                after["status"] != "resolved"
                and entry["owner_ref"] == after["owner_ref"]
            )
        if action == "updated":
            return not is_open(old) or is_open(target)
        return False
    if action == "updated":
        return (
            same_rule
            and kind == target["kind"]
            and (
                kind != "check"
                or check_ref(old["rule_id"], before)
                == check_ref(target["rule_id"], after)
            )
            and (not is_open(old) or is_open(target))
        )
    if action == "resolved":
        if kind == "rule_state":
            return (
                same_rule
                and target["kind"] == "rule_state"
                and after["coverage"] == "reviewed"
                and not incomplete_rule(after)
            )
        return (
            same_rule
            and target["kind"] == "check"
            and after["assessment"] == "satisfied"
            and (
                kind != "check"
                or check_ref(old["rule_id"], before)
                == check_ref(target["rule_id"], after)
            )
        )
    if action == "transferred":
        return same_rule and target["kind"] == "unresolved" and bool(entry["owner_ref"])
    if action == "not_applicable":
        return (
            same_rule
            and target["kind"] == "rule_state"
            and after["coverage"] == "not_applicable"
        )
    if action == "deduplicated":
        return (
            same_rule
            and kind == target["kind"]
            and (not is_open(old) or is_open(target))
        )
    return False


def reconcile(result, sources):
    """Account for known facts once, retaining every supplied source reference."""
    current = facts_of(result)
    entries, missing = {}, {}
    errors, changes = [], []
    evidence_ids = {item["id"] for item in result["evidence"]}
    for entry in result["reconciliation"]:
        key = entry["fact_ref"]
        if key in entries:
            errors.append(f"duplicate reconciliation entry for the same fact: {key}")
        entries[key] = entry
    for source in sources:
        for identity, old in facts_of(source["result"]).items():
            # Completed rule-state metadata is not an outstanding property; checks and
            # specific limitations still carry independently. Stage scope changes are visible.
            if old["kind"] == "rule_state" and not is_open(old):
                continue
            if identity in current:
                continue
            item = missing.setdefault(identity, {"original": old, "sources": []})
            item["sources"].append({"role": source["role"], "sha256": source["sha256"]})
    used = set()
    for identity, item in missing.items():
        old = item["original"]
        origins = item["sources"]
        role = origins[0]["role"]
        entry = entries.get(identity)
        change = {
            "source_sha256": origins[0]["sha256"],
            "sources": origins,
            "fact_ref": identity,
            "original": old,
            "disposition": entry,
            "state": "missing_disposition",
        }
        if entry is None:
            errors.append(
                f"{role}: lost {old['kind']} {old['rule_id'] or ''} {identity}"
            )
        else:
            used.add(identity)
            target = current.get(entry["target_ref"])
            refs = set(entry["evidence_refs"])
            target_refs = (
                set(target["record"].get("evidence_refs", [])) if target else set()
            )
            if (
                target is None
                or entry["source_sha256"] not in {o["sha256"] for o in origins}
                or not refs <= evidence_ids
                or (target_refs and not refs & target_refs)
                or not compatible_disposition(old, target, entry)
            ):
                errors.append(f"{role}: invalid disposition for {identity}")
                change["state"] = "invalid_disposition"
            else:
                change["state"] = "recorded_disposition_not_semantically_verified"
        changes.append(change)
    for key in entries.keys() - used:
        errors.append(
            f"disposition does not match a missing fact in supplied inputs: {key}"
        )
    return errors, changes


def projection(result, errors, changes, input_summary, sources):
    """Render recorded facts without a second free-form summary or a conformance claim."""
    from collections import Counter

    rules = dict(rules_of(result))
    expected = {
        f"ECI-{VIEWS[view]}{i:02d}"
        for view in result["requested_viewpoints"]
        for i in range(1, 9)
    }
    absent = sorted(expected - rules.keys())
    partial = sorted(key for key, rule in rules.items() if incomplete_rule(rule))
    checks = [(key, c) for key, rule in rules.items() for c in rule["checks"]]
    counts = Counter(c["assessment"] for _, c in checks)
    findings = Counter(f["status"] for f in result["findings"])
    # All limitations and all evidence are shown, including untyped adverse observations.
    summary = {
        "recorded_rule_families": len(rules),
        "requested_rule_families": len(expected),
        "unrepresented_rules": absent,
        "incomplete_rules": partial,
        "recorded_coverage": dict(Counter(r["coverage"] for r in rules.values())),
        "recorded_discovery": dict(Counter(r["discovery"] for r in rules.values())),
        "recorded_assessments": {
            k: counts[k] for k in ("satisfied", "violated", "unknown")
        },
        "recorded_findings": {
            k: findings[k] for k in ("blocking", "nonblocking", "resolved")
        },
        "unresolved_records": len(result["unresolved"]),
        "review_fulfillment": "not_established_by_machine_validation",
        "engineering_conformity": "not_inferred_from_validation",
        "recommendation_as_recorded": result["disposition"]["recommendation"],
        "authorization": "not_established_by_this_consumer",
    }
    lines = [
        "# Review record disclosure",
        "",
        "Artifact validation: "
        + ("FAILED" if errors else "structural and supplied-input checks passed"),
        "",
        "Recorded recommendation (not approval): "
        + result["disposition"]["recommendation"],
        "",
        (
            f"Blocking Findings: {findings['blocking']}; nonblocking Findings: {findings['nonblocking']}; "
            f"violated properties: {counts['violated']}; unknown properties: {counts['unknown']}; "
            f"unresolved records: {len(result['unresolved'])}."
        ),
        "",
        (
            f"Recorded rule families: {len(rules)}/{len(expected)}; incomplete: {len(partial)}; "
            f"unrepresented: {len(absent)}. Counts are recorded facts, not an exhaustive discovery denominator."
        ),
        "",
        "Actual review fulfillment, independent reasoning, source truth and authorization are not established by this validator.",
        "",
    ]

    def section(title, value):
        lines.extend([f"## {title}", ""])
        # Indented JSON prevents arbitrary Markdown in candidate claims from altering headings.
        lines.extend(
            "    " + line
            for line in json.dumps(value, ensure_ascii=False, indent=2).splitlines()
        )
        lines.append("")

    section("Validation errors", errors)
    section(
        "Missing and incomplete rule coverage",
        {"unrepresented": absent, "incomplete": partial},
    )
    section(
        "Open Findings", [f for f in result["findings"] if f["status"] != "resolved"]
    )
    section(
        "Violated and unknown properties",
        [{"rule_id": key, **c} for key, c in checks if c["assessment"] != "satisfied"],
    )
    section("Unresolved obligations", result["unresolved"])
    section(
        "All rule limitations and recorded scope",
        [
            {"rule_id": key, **{k: v for k, v in rule.items() if k != "checks"}}
            for key, rule in rules.items()
        ],
    )
    section("Lost or disposed source facts", changes)
    section(
        "Resolved Findings (recorded, not independently proven)",
        [f for f in result["findings"] if f["status"] == "resolved"],
    )
    section(
        "Original evidence references and observations (not independently authenticated)",
        result["evidence"],
    )
    current_evidence = {
        fact_ref({k: v for k, v in e.items() if k != "id"}) for e in result["evidence"]
    }
    # Evidence has no reliable failure/positive flag in 2.1. Do not silently filter
    # omitted observations, or force a duplicate current evidence ledger.
    omitted = {}
    for source in sources:
        for evidence in source["result"]["evidence"]:
            key = fact_ref({k: v for k, v in evidence.items() if k != "id"})
            if key not in current_evidence:
                item = omitted.setdefault(key, {"observation": evidence, "sources": []})
                item["sources"].append(
                    {"sha256": source["sha256"], "id": evidence["id"]}
                )
    section(
        "Other observations from supplied originals (historical or stage scope, not current proof)",
        list(omitted.values()),
    )
    section(
        "Request, supplied artifacts and stated rationale",
        {
            "baseline": result["baseline"],
            "policy": result["policy"],
            "inputs": input_summary,
            "disposition": result["disposition"],
        },
    )
    return summary, "\n".join(lines) + "\n"


def load_policy():
    schema_path = POLICY / "eci-review-result.schema.json"
    schema = read_json(schema_path)
    Draft202012Validator.check_schema(schema)
    return schema, {
        "requirements_sha256": verify_policy_files(POLICY),
        "schema_sha256": digest(schema_path),
    }


def main():
    # A0 needs actual policy identities before any result exists.
    if sys.argv[1:] == ["--policy-info"]:
        try:
            _, policy = load_policy()
        except (OSError, ValueError) as error:
            print(f"review policy verification error: {error}", file=sys.stderr)
            return 2
        print(json.dumps({"policy": policy, "scope": "policy bytes and schema only"}))
        return 0
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Use --policy-info alone to bind policy bytes at A0.",
    )
    parser.add_argument("result", type=Path)
    parser.add_argument(
        "--subject", required=True, help="actual target, from review host"
    )
    parser.add_argument("--head", required=True, help="actual target revision")
    parser.add_argument("--base", help="actual base revision for PR review")
    parser.add_argument("--viewpoints", nargs="+", choices=VIEWS, default=list(VIEWS))
    parser.add_argument(
        "--task-kind",
        required=True,
        choices=["design", "implementation", "acceptance", "audit", "re_review"],
    )
    parser.add_argument(
        "--stage",
        type=Path,
        action="append",
        default=[],
        help="actual same-policy, same-baseline perspective batch; repeat per batch",
    )
    parser.add_argument(
        "--prior",
        type=Path,
        action="append",
        default=[],
        help="actual previous review record selected by the host; repeat as applicable",
    )
    parser.add_argument(
        "--initial-review",
        action="store_true",
        help="host states no earlier review is applicable; not proof of absence",
    )
    parser.add_argument(
        "--review-md",
        type=Path,
        help="actual continuation MD, not proof of stage execution",
    )
    parser.add_argument(
        "--legacy-schema",
        type=Path,
        help="original pinned 2.0 schema for historical inputs only",
    )
    parser.add_argument(
        "--report-out",
        type=Path,
        help="new file for deterministic disclosure; otherwise included in stdout JSON",
    )
    parser.add_argument(
        "--fact-index",
        action="store_true",
        help="include current and supplied fact identities for explicit reconciliation",
    )
    args = parser.parse_args()
    try:
        schema, policy = load_policy()
        views = set(args.viewpoints)
        result = read_json(args.result)
        core_errors = validate_shape_and_binding(
            result,
            schema,
            policy,
            args.subject,
            args.head,
            args.base,
            views,
            args.task_kind,
        )
        errors = list(core_errors)
        sources, changes = [], []
        input_summary = {
            "result_sha256": digest(args.result),
            "stage_inputs": [],
            "prior_inputs": [],
            "review_md": None,
            "initial_review_declared_by_host": args.initial_review,
            "input_comparison_performed": not bool(core_errors),
            "limits": "Only supplied originals checked; no proof that they exhaust history, that the MD records real actions, or that evidence supports a semantic claim.",
        }
        if args.report_out and args.report_out.exists():
            raise ValueError("report output already exists; choose a new file")
        if args.review_md:
            if not args.review_md.read_text(encoding="utf-8").strip():
                raise ValueError("continuation MD is empty")
            input_summary["review_md"] = {
                "path": str(args.review_md),
                "sha256": digest(args.review_md),
            }
        # Local shape errors prevent indexing malformed or ambiguous references. Keep errors visible.
        shape_ok = not list(Draft202012Validator(schema).iter_errors(result))
        if core_errors and (args.stage or args.prior):
            errors.append(
                "supplied-input comparison not performed because current result failed local checks"
            )
        if not core_errors:
            errors.extend(validate_obligations(result))
            aggregate = result["result_kind"] == "aggregate"
            if aggregate:
                if not args.review_md:
                    errors.append("aggregate requires the actual continuation MD")
                if not args.stage:
                    errors.append("aggregate requires actual perspective stage inputs")
                if not args.prior and not args.initial_review:
                    errors.append(
                        "aggregate requires prior inputs or host initial-review declaration"
                    )
                if args.initial_review and (
                    args.prior or args.task_kind == "re_review"
                ):
                    errors.append(
                        "initial-review declaration conflicts with prior inputs or re_review"
                    )
            elif args.initial_review:
                errors.append(
                    "initial-review declaration is for aggregate history reconciliation"
                )
            if not aggregate and args.prior:
                errors.append(
                    "prior history settlement requires aggregate; partial batch remains diagnostic"
                )
            seen = {input_summary["result_sha256"]}
            represented = set()
            legacy = None
            if args.legacy_schema:
                legacy = read_json(args.legacy_schema)
                Draft202012Validator.check_schema(legacy)
                if (
                    legacy.get("properties", {}).get("schema_version", {}).get("const")
                    != "2.0"
                ):
                    raise ValueError("legacy schema must be version 2.0")
            for role, paths in (("stage", args.stage), ("prior", args.prior)):
                for path in paths:
                    sha = digest(path)
                    meta = {"path": str(path), "sha256": sha, "status": "not_checked"}
                    input_summary[role + "_inputs"].append(meta)
                    if sha in seen:
                        errors.append(
                            f"{role}: duplicate or self-referential input {path}"
                        )
                        meta["status"] = "rejected"
                        continue
                    seen.add(sha)
                    source = read_json(path)
                    if not isinstance(source, dict):
                        errors.append(f"{role}: input must be a JSON object: {path}")
                        meta["status"] = "rejected"
                        continue
                    if role == "stage":
                        problems = validate_shape_and_binding(
                            source,
                            schema,
                            policy,
                            args.subject,
                            args.head,
                            args.base,
                            views,
                            args.task_kind,
                        )
                        if not problems:
                            problems = validate_obligations(source)
                            if (
                                source["result_kind"] != "partial_batch"
                                or len(source["centers"]) != 1
                            ):
                                problems.append(
                                    "perspective input must be a single-center partial_batch"
                                )

                    else:
                        # Previous requirements may differ. Check the supplied schema digest and
                        # local references, not independently unverified historical policy bytes.
                        old_schema = (
                            schema if source.get("schema_version") == "2.1" else legacy
                        )
                        old_digest = (
                            policy["schema_sha256"]
                            if old_schema is schema
                            else (
                                digest(args.legacy_schema)
                                if legacy is not None
                                else None
                            )
                        )
                        if (
                            old_schema is None
                            or not old_digest
                            or not isinstance(source.get("policy"), dict)
                            or source["policy"].get("schema_sha256") != old_digest
                        ):
                            problems = ["prior schema missing or digest mismatch"]
                        else:
                            problems = [
                                f"{e.json_path}: {e.message}"
                                for e in Draft202012Validator(old_schema).iter_errors(
                                    source
                                )
                            ]
                            if not problems:
                                b = source["baseline"]
                                problems = validate_shape_and_binding(
                                    source,
                                    old_schema,
                                    source["policy"],
                                    args.subject,
                                    b["head"],
                                    b["base"],
                                    set(source["requested_viewpoints"]),
                                    b["task_kind"],
                                )
                                if source["schema_version"] == "2.1":
                                    problems.extend(validate_obligations(source))
                        meta["historical_policy_bytes_verified"] = False
                    if problems:
                        meta["status"] = "rejected"
                        errors.extend(
                            f"{role} {path}: {problem}" for problem in problems
                        )
                        continue
                    meta["status"] = "local_checks_passed"
                    sources.append({"role": role, "sha256": sha, "result": source})
                    if role == "stage":
                        represented.update(key for key, _ in rules_of(source))
            if aggregate:
                expected = {
                    f"ECI-{VIEWS[view]}{i:02d}" for view in views for i in range(1, 9)
                }
                for key in sorted(expected - represented):
                    errors.append(f"aggregate lacks actual perspective input for {key}")
            continuity_errors, changes = reconcile(result, sources)
            errors.extend(continuity_errors)
        # Schema-valid adverse records remain visible even if binding or continuity fails.
        summary, report = ({}, "")
        if shape_ok:
            summary, report = projection(
                result, errors, changes, input_summary, sources
            )
        else:
            report = (
                "# Review record disclosure\n\nArtifact validation failed; engineering and fulfillment status not established. Inspect the original record and these validation errors.\n\n"
                + "\n".join("    " + e for e in errors)
                + "\n"
            )
        output = {
            "valid": not errors,
            "policy": policy,
            "errors": errors,
            "scope": "schema, request binding, local references, recorded obligations and supplied-input reconciliation only",
            "summary": summary,
            "inputs": input_summary,
        }
        if args.fact_index and not core_errors:
            output["fact_index"] = {
                "current": facts_of(result),
                "sources": [
                    {
                        "role": s["role"],
                        "sha256": s["sha256"],
                        "facts": facts_of(s["result"]),
                    }
                    for s in sources
                ],
            }
        if args.report_out:
            # Exclusive create: never overwrite inputs, prior output or native evidence.
            with args.report_out.open("x", encoding="utf-8") as stream:
                stream.write(report)
            output["report"] = {
                "path": str(args.report_out),
                "sha256": digest(args.report_out),
            }
        else:
            output["report_markdown"] = report
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return int(bool(errors))
    except (OSError, ValueError) as error:
        print(
            f"review validation error: {error}; review fulfillment not established",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
