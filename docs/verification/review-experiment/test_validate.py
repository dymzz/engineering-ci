# /// script
# requires-python = ">=3.11"
# dependencies = ["jsonschema==4.26.0"]
# ///
"""Focused offline regressions for the opt-in review consumer, not engineering CI."""

import copy
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import validate as v

SCHEMA_PATH = v.POLICY / "eci-review-result.schema.json"
SCHEMA = v.read_json(SCHEMA_PATH)
POLICY = {
    "schema_sha256": v.digest(SCHEMA_PATH),
    "requirements_sha256": v.verify_policy_files(v.POLICY),
}
HEAD, BASE = "a" * 40, "b" * 40
VIEWS = set(v.VIEWS)


def record(*, kind="aggregate", task="implementation"):
    """Synthetic control: no real engineering claim or native evidence."""
    rule = {
        "coverage": "reviewed",
        "discovery": "bounded_complete",
        "scope": "synthetic control",
        "method": "synthetic control",
        "evidence_refs": ["E1"],
        "limitations": [],
        "checks": [
            {
                "subject_refs": ["synthetic object"],
                "property": "synthetic property",
                "assessment": "satisfied",
                "evidence_refs": ["E1"],
                "finding_refs": [],
                "reason": "synthetic control",
            }
        ],
    }
    return {
        "schema_version": "2.1",
        "baseline": {
            "subject": "synthetic",
            "head": HEAD,
            "base": BASE,
            "task_kind": task,
        },
        "policy": POLICY,
        "result_kind": kind,
        "requested_viewpoints": list(v.VIEWS),
        "centers": {
            view: {f"ECI-{letter}{i:02d}": copy.deepcopy(rule) for i in range(1, 9)}
            for view, letter in v.VIEWS.items()
        },
        "evidence": [
            {
                "id": "E1",
                "kind": "source",
                "source_ref": "synthetic-only",
                "observation": "synthetic control, not a real source",
                "scope": "synthetic",
                "reuse_basis": None,
            }
        ],
        "findings": [],
        "unresolved": [],
        "reconciliation": [],
        "disposition": {
            "recommendation": "accept" if kind == "aggregate" else "partial_review",
            "rationale": "synthetic control",
        },
    }


def make_unknown(result):
    rule = result["centers"]["specification"]["ECI-S01"]
    rule.update(
        coverage="partial",
        discovery="partial",
        limitations=["specific missing relationship"],
    )
    check = rule["checks"][0]
    check["assessment"] = "unknown"
    result["unresolved"].append(
        {
            "rule_id": "ECI-S01",
            "subject_refs": check["subject_refs"],
            "reason": "specific missing relationship",
            "check_refs": [v.check_ref("ECI-S01", check)],
        }
    )
    result["disposition"]["recommendation"] = "revise"
    return result


def make_violation(result):
    check = result["centers"]["specification"]["ECI-S02"]["checks"][0]
    check.update(assessment="violated", finding_refs=["F1"])
    finding = {
        k: "synthetic control"
        for k in (
            "title",
            "expected",
            "actual",
            "impact",
            "owner_ref",
            "repair",
            "acceptance",
            "change_basis",
        )
    }
    finding.update(
        id="F1",
        severity="P1",
        status="blocking",
        evidence_refs=["E1"],
        history="new",
        prior_refs=[],
    )
    result["findings"].append(finding)
    result["disposition"]["recommendation"] = "revise"
    return result


def stage_records(result):
    for view, rules in result["centers"].items():
        batch = copy.deepcopy(result)
        batch["centers"] = {view: copy.deepcopy(rules)}
        batch["result_kind"] = "partial_batch"
        batch["disposition"]["recommendation"] = "partial_review"
        batch["unresolved"] = [u for u in batch["unresolved"] if u["rule_id"] in rules]
        linked = {
            fid
            for rule in rules.values()
            for check in rule["checks"]
            for fid in check["finding_refs"]
        }
        batch["findings"] = [f for f in batch["findings"] if f["id"] in linked]
        batch["reconciliation"] = []
        yield view, batch


def local_errors(result):
    return v.validate_shape_and_binding(
        result,
        SCHEMA,
        POLICY,
        "synthetic",
        HEAD,
        BASE,
        VIEWS,
        result["baseline"]["task_kind"],
    ) + v.validate_obligations(result)


class ReviewConsumerTests(unittest.TestCase):
    def test_local_policy_binding_rejects_changed_or_missing_files(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "architecture"
            shutil.copytree(v.POLICY, target)
            self.assertEqual(
                v.verify_policy_files(target), POLICY["requirements_sha256"]
            )
            stage = target / "review" / "A2-structure.md"
            original = stage.read_bytes()
            stage.write_bytes(original + b"\nchanged\n")
            with self.assertRaisesRegex(ValueError, "file digest mismatch"):
                v.verify_policy_files(target)
            stage.unlink()
            with self.assertRaises(FileNotFoundError):
                v.verify_policy_files(target)
            stage.write_bytes(original)
            manifest = target / "review" / "policy-manifest.json"
            manifest.write_bytes(manifest.read_bytes() + b" ")
            with self.assertRaisesRegex(ValueError, "manifest commitment mismatch"):
                v.verify_policy_files(target)

    def test_policy_info_before_review_result(self):
        run = subprocess.run(
            [sys.executable, str(Path(v.__file__)), "--policy-info"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            json.loads(run.stdout),
            {"policy": POLICY, "scope": "policy bytes and schema only"},
        )

    def test_schema_and_legitimate_partial(self):
        v.Draft202012Validator.check_schema(SCHEMA)
        r = make_unknown(record(kind="partial_batch"))
        r["centers"] = {"specification": r["centers"]["specification"]}
        self.assertEqual(local_errors(r), [])

    def test_rule_and_concrete_unknown_reverse_coverage(self):
        r = make_unknown(record())
        r["unresolved"] = []
        self.assertTrue(any("requires unresolved" in e for e in local_errors(r)))
        r = make_unknown(record())
        r["unresolved"][0]["check_refs"] = []
        self.assertTrue(any("lacks concrete" in e for e in local_errors(r)))
        r = make_unknown(record())
        r["unresolved"][0]["subject_refs"] = ["different object"]
        self.assertTrue(any("do not cover" in e for e in local_errors(r)))

    def test_unknown_cannot_be_accepted(self):
        r = make_unknown(record())
        r["disposition"]["recommendation"] = "accept"
        self.assertTrue(local_errors(r))

    def test_stage_loss_and_evidence_renumbering(self):
        original = make_violation(make_unknown(record()))
        current = copy.deepcopy(original)
        source = {"role": "stage", "sha256": "c" * 64, "result": original}
        self.assertEqual(v.reconcile(current, [source]), ([], []))
        current["evidence"][0]["id"] = "RENAMED"
        for _, rule in v.rules_of(current):
            rule["evidence_refs"] = ["RENAMED"]
            for c in rule["checks"]:
                c["evidence_refs"] = ["RENAMED"]
        current["findings"][0]["evidence_refs"] = ["RENAMED"]
        self.assertEqual(v.reconcile(current, [source]), ([], []))
        current["centers"]["specification"]["ECI-S01"]["limitations"] = [
            "generic limitation"
        ]
        self.assertTrue(
            any("lost limitation" in e for e in v.reconcile(current, [source])[0])
        )
        current["evidence"][0]["observation"] = (
            "changed observation under the same evidence ID"
        )
        self.assertTrue(
            any("lost check" in e for e in v.reconcile(current, [source])[0])
        )

    def test_explicit_resolution_and_invalid_transfer(self):
        original = make_violation(record())
        current = copy.deepcopy(original)
        current["findings"][0].update(
            status="resolved", history="resolved", prior_refs=["original F1"]
        )
        current["centers"]["specification"]["ECI-S02"]["checks"][0]["assessment"] = (
            "satisfied"
        )
        source = {"role": "prior", "sha256": "c" * 64, "result": original}
        old, new = v.facts_of(original), v.facts_of(current)
        for identity, fact in old.items():
            if identity in new:
                continue
            target = next(
                k
                for k, f in new.items()
                if f["kind"] == fact["kind"] and f["rule_id"] == fact["rule_id"]
            )
            current["reconciliation"].append(
                {
                    "source_sha256": source["sha256"],
                    "fact_ref": identity,
                    "action": "resolved",
                    "target_ref": target,
                    "reason": "synthetic changed proof",
                    "evidence_refs": ["E1"],
                    "owner_ref": None,
                }
            )
        self.assertEqual(local_errors(current), [])
        errors, changes = v.reconcile(current, [source])
        self.assertEqual(errors, [])
        self.assertEqual(len(changes), 2)
        self.assertTrue(
            all(
                x["state"] == "recorded_disposition_not_semantically_verified"
                for x in changes
            )
        )
        repeated = {**source, "role": "stage", "sha256": "d" * 64}
        errors, changes = v.reconcile(current, [source, repeated])
        self.assertEqual(errors, [])
        self.assertEqual(len(changes), 2)
        self.assertTrue(all(len(c["sources"]) == 2 for c in changes))
        current["reconciliation"][0]["action"] = "transferred"
        self.assertTrue(v.reconcile(current, [source])[0])

    def test_finding_deduplication_and_transfer_preserve_original_identity(self):
        original = make_violation(record())
        old = next(f for f in v.facts_of(original).values() if f["kind"] == "finding")
        new = copy.deepcopy(old)
        new["record"]["id"] = "F2"
        self.assertTrue(v.compatible_disposition(old, new, {"action": "deduplicated"}))
        new["record"]["status"] = "resolved"
        self.assertFalse(v.compatible_disposition(old, new, {"action": "deduplicated"}))
        new = copy.deepcopy(old)
        new["record"]["owner_ref"] = "synthetic other owner"
        self.assertTrue(
            v.compatible_disposition(
                old,
                new,
                {"action": "transferred", "owner_ref": "synthetic other owner"},
            )
        )
        self.assertFalse(
            v.compatible_disposition(
                old, new, {"action": "transferred", "owner_ref": "unrelated owner"}
            )
        )

    def invoke(self, result, stages, *, prior=None, missing_md=False, initial=True):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def save(name, value):
                path = root / name
                path.write_text(json.dumps(value), encoding="utf-8")
                return path

            args = [
                sys.executable,
                str(Path(v.__file__)),
                str(save("result.json", result)),
                "--subject",
                "synthetic",
                "--head",
                HEAD,
                "--base",
                BASE,
                "--task-kind",
                result["baseline"]["task_kind"],
            ]
            if initial:
                args.append("--initial-review")
            if not missing_md:
                md = root / "review.md"
                md.write_text("Synthetic control; not a real review.", encoding="utf-8")
                args.extend(["--review-md", str(md)])
            for i, (_, stage) in enumerate(stages):
                args.extend(["--stage", str(save(f"stage-{i}.json", stage))])
            if prior is not None:
                args.extend(["--prior", str(save("prior.json", prior))])
            report = root / "report.md"
            args.extend(["--report-out", str(report)])
            run = subprocess.run(args, capture_output=True, text=True, check=False)
            self.assertIn(run.returncode, (0, 1), run.stderr)
            output = json.loads(run.stdout)
            self.assertEqual(output["report"]["sha256"], v.digest(report))
            return run.returncode, output, report.read_text(encoding="utf-8")

    def test_cli_valid_partial_aggregate_discloses_adverse_facts(self):
        r = make_violation(make_unknown(record()))
        code, output, report = self.invoke(r, list(stage_records(r)))
        self.assertEqual(code, 0, output["errors"])
        self.assertEqual(output["summary"]["recorded_findings"]["blocking"], 1)
        self.assertEqual(output["summary"]["recorded_assessments"]["unknown"], 1)
        self.assertEqual(
            output["summary"]["review_fulfillment"],
            "not_established_by_machine_validation",
        )
        self.assertIn("specific missing relationship", report)
        self.assertIn('"id": "F1"', report)

    def test_cli_requires_all_perspective_inputs_and_md(self):
        r = record()
        stages = list(stage_records(r))
        code, output, _ = self.invoke(r, stages[:1], missing_md=True)
        self.assertEqual(code, 1)
        self.assertTrue(any("actual perspective input" in e for e in output["errors"]))
        self.assertTrue(any("continuation MD" in e for e in output["errors"]))

    def test_cli_prior_erasure_is_rejected(self):
        prior = make_violation(record())
        current = record(task="re_review")
        code, output, report = self.invoke(
            current, list(stage_records(current)), prior=prior, initial=False
        )
        self.assertEqual(code, 1)
        self.assertTrue(any("lost finding" in e for e in output["errors"]))
        self.assertIn('"id": "F1"', report)
        self.assertIn("missing_disposition", report)

    def test_cli_fabricated_consistent_input_is_not_semantic_proof(self):
        r = record()
        code, output, report = self.invoke(r, list(stage_records(r)))
        self.assertEqual(code, 0, output["errors"])
        self.assertEqual(
            output["summary"]["engineering_conformity"], "not_inferred_from_validation"
        )
        self.assertIn("not established by this validator", report)


if __name__ == "__main__":
    unittest.main(verbosity=2)
