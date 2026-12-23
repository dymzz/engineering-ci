"""Adapt retained native observations to the public Check contract.

This module neither invokes tools nor authenticates producers. Implementation
fingerprints and execution references are facts for #63 to verify, not approval.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

from . import check_contract, weaver_tool
from .evidence import report as evidence_report


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def execution_identity(*, run_ref=None, attempt_ref=None, parent_ref=None):
    if bool(run_ref) != bool(attempt_ref):
        raise ValueError("execution_run_attempt_pair_required")
    return {
        "execution_ref": "execution:" + uuid.uuid4().hex,
        "parent_execution_ref": parent_ref,
        "run_ref": run_ref or None,
        "attempt_ref": attempt_ref or None,
        "run_attempt_verification": "unverified" if run_ref else "not_supplied",
        "origin_execution_attributed": False,
    }


def implementation(identity, files):
    """Hash actual adapter sources, including this mapper and its validator."""
    paths = {
        "engineering_ci/native_producer.py": Path(__file__),
        "engineering_ci/evidence/report.py": Path(evidence_report.__file__),
        "engineering_ci/check_contract.py": Path(check_contract.__file__),
        "engineering_ci/weaver_tool.py": Path(weaver_tool.__file__),
        **files,
    }
    hashes = {
        name: hashlib.sha256(Path(path).read_bytes()).hexdigest()
        for name, path in sorted(paths.items())
    }
    ref = {
        "implementation_id": identity,
        "implementation_version": "1",
        "implementation_sha256": digest(hashes),
    }
    return ref, hashes


def read_test_implementation(read, *args):
    try:
        return read(*args)
    except OSError:
        return None, {}


def retain_test_implementation(item, before, after):
    """Attribute a native result only when both implementation reads agree."""
    impl, hashes = before
    if impl is None or after[0] is None:
        item["implementation_observation"] = "unavailable"
    elif before != after:
        item["implementation_observation"] = "changed_during_execution"
    else:
        item["implementation_sources"] = hashes
        return impl
    return None


def source_reference(
    plan=None, *, actual: str = "dagger_directory"
) -> check_contract.SourceRef:
    """Retain target identity, without claiming #66 input-closure proof."""
    git = (plan or {}).get("git") or {}
    return check_contract.source_ref(
        str(git.get("snapshot") or "worktree"),
        declared_target_tree=git.get("execution_tree") or git.get("tree"),
        head_commit=git.get("head_commit"),
        index_tree=git.get("index_tree"),
        actual_execution_source=actual,
    )


_attach = evidence_report._attach
test_check = evidence_report.test_check
weaver_check = evidence_report.weaver_check
