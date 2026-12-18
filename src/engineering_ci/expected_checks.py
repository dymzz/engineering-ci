"""Versioned Expected Check projection facade for #66-B.

Schema v1 (``projection_source="check_scope"``) derives a partial projection
from local Selection/CheckScope inputs and intentionally never claims Profile
completeness.

Schema v2 (``projection_source="effective_profile"``) accepts an authoritative
``EffectiveProfile``, preserves M:N Obligation <-> Check mappings and non-check
obligations, detects local Hygiene-vs-Profile conflicts without silent drop,
and evaluates expected-enumeration completeness independently of post-execution
observed input closure.

Core derivation, EffectiveProfile parsing and independent verification live in
:mod:`engineering_ci.planning` without importing ``selection``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import hygiene
from ._io import ReadContract, observe_bytes
from .authority import records as authority_records
from .identity import wire
from .planning import projection as planning_projection
from .planning import scope as planning_scope
from .planning import verification as planning_verification
from .planning import view as planning_view

EXPECTED_VERSION = planning_view.EXPECTED_VERSION
EXPECTED_V2 = planning_view.EXPECTED_V2
EXPECTED_VERSIONS = planning_view.EXPECTED_VERSIONS
EXPECTED_KIND = planning_view.EXPECTED_KIND
SELECTION_RULE_VERSION = planning_projection.SELECTION_RULE_VERSION
STATUSES = planning_view.EXPECTED_STATUSES
PROJECTION_SOURCES = planning_projection.PROJECTION_SOURCES
OBSERVED_CLOSURE_STATUSES = planning_projection.OBSERVED_CLOSURE_STATUSES
AUTHORITATIVE_APPROVAL_SOURCES = planning_scope.AUTHORITATIVE_APPROVAL_SOURCES
_HYGIENE_MANAGED = planning_projection.HYGIENE_MANAGED
_WORKFLOW_SCRIPT_MANAGED = planning_projection.WORKFLOW_SCRIPT_MANAGED
_TEST_FRAMEWORKS = planning_projection.TEST_FRAMEWORKS


class ExpectedError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _file_digest(path):
    return planning_projection._file_digest(path)


def _canon_key(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _scope_input_refs(name, inputs):
    return planning_projection.scope_input_refs(name, inputs)


def _scope_input_paths(entry):
    return planning_projection.scope_input_paths(entry)


def _event_ref(changeset):
    return planning_projection.event_ref_for_changeset(changeset)


def _source_ref(changeset, content_binding=None):
    return planning_projection.source_ref_for_changeset(changeset, content_binding)


def _selection_rule_ref(config_digest):
    return planning_projection.selection_rule_ref(config_digest)


def _baseline_ref_for_changes(changeset):
    return planning_view.baseline_ref_for_changes(changeset)


def entry_identity(entry):
    return planning_view.entry_identity(entry)


def set_identity(checks, non_check_obligations=(), *, schema_version=EXPECTED_VERSION):
    return planning_view.set_identity(
        checks,
        non_check_obligations,
        schema_version=schema_version,
        error_type=ExpectedError,
    )


def _approval_digest(profile):
    """Canonical digest over the governance-approved definition and domain fields."""
    return planning_scope.approval_digest(profile)


def profile_digest(profile):
    """Canonical digest over all EffectiveProfile authority, completeness, and evaluation fields."""
    return planning_scope.profile_digest(profile)


def governed_domain_rules(
    root,
    *,
    config_path=None,
    hygiene_identity=None,
    sources_identity=None,
):
    """Compute governed repository rule identities for EffectiveProfile domain binding."""
    from engineering_ci import sources as _sources

    root = Path(root)
    sel_path = (
        Path(config_path) if config_path is not None else (root / "ci-selection.toml")
    )
    if not sel_path.is_absolute():
        sel_path = root / sel_path
    selection_rule = _selection_rule_ref(_file_digest(sel_path))
    if hygiene_identity is None:
        hyg_path = root / "ci-hygiene.toml"
        if hyg_path.is_file():
            hyg_cfg = hygiene.load_config(hyg_path)
            hygiene_identity = hygiene.config_identity(hyg_path, hyg_cfg, root=root)
    if sources_identity is None:
        src_path = root / "ci-sources.toml"
        if src_path.is_file():
            src_cfg = _sources.load_config(src_path)
            sources_identity = _sources.config_identity(src_path, src_cfg, root=root)
    return {
        "selection_rule_ref": selection_rule,
        "hygiene_rule_ref": (hygiene_identity or {}).get("effective_check_config_ref"),
        "sources_rule_ref": (sources_identity or {}).get("effective_check_config_ref"),
    }


def build_effective_profile(
    *,
    profile_ref,
    profile_revision,
    approval_source,
    effective_at,
    evaluated_at,
    context,
    action,
    target,
    targets=None,
    valid_from=None,
    valid_until=None,
    required_obligations=(),
    advisory_checks=(),
    phase=None,
    allowed_inapplicability=(),
    declared_checks=None,
    domain_complete=False,
    authority_verified=False,
    governed_rules=None,
):
    """Construct an EffectiveProfile carrying verifiable authority binding and digest."""
    profile = {
        "profile_ref": dict(profile_ref),
        "profile_revision": profile_revision,
        "approval_source": approval_source,
        "authority_verified": bool(authority_verified),
        "effective_at": effective_at,
        "evaluated_at": evaluated_at,
        "context": context,
        "action": action,
        "target": target,
        "required_obligations": list(required_obligations),
        "advisory_checks": list(advisory_checks),
        "allowed_inapplicability": list(allowed_inapplicability),
        "domain_complete": bool(domain_complete),
    }
    if phase is not None:
        if not isinstance(phase, str) or not phase:
            raise ExpectedError("effective_profile_phase_invalid")
        profile["phase"] = phase
    if targets is not None:
        profile["targets"] = list(targets)
    if valid_from is not None:
        profile["valid_from"] = valid_from
    if valid_until is not None:
        profile["valid_until"] = valid_until
    if declared_checks is not None:
        profile["declared_checks"] = list(declared_checks)
    if governed_rules is not None:
        profile["governed_rules"] = dict(governed_rules)
    target_scope = {
        "context": context,
        "action": action,
        "target": target,
    }
    if phase is not None:
        target_scope["phase"] = phase
    if targets is not None:
        target_scope["targets"] = list(targets)
    effective_window = {"effective_at": effective_at}
    if valid_from is not None:
        effective_window["valid_from"] = valid_from
    if valid_until is not None:
        effective_window["valid_until"] = valid_until
    declared_domain = {"domain_complete": bool(domain_complete)}
    if declared_checks is not None:
        declared_domain["declared_checks"] = list(declared_checks)
    if governed_rules is not None:
        declared_domain["governed_rules"] = dict(governed_rules)
    profile["approval_binding"] = {
        "approval_source": approval_source,
        "profile_revision": profile_revision,
        "target_scope": target_scope,
        "effective_window": effective_window,
        "declared_domain": declared_domain,
        "approval_digest": _approval_digest(profile),
    }
    profile["profile_sha256"] = profile_digest(profile)
    return profile


def _observe_effective_profile(path):
    observed = observe_bytes(Path(path), ReadContract(follow_symlinks=True))
    if observed.status == "changed":
        raise ExpectedError("effective_profile_changed_during_read")
    if observed.status != "observed":
        raise ExpectedError("effective_profile_missing")
    return observed


def _decode_effective_profile(path, raw, *, git=None):
    return planning_scope.decode_effective_profile(
        path, raw, git=git, error_type=ExpectedError
    )


def load_effective_profile(path, *, git=None):
    """Load and validate an authoritative EffectiveProfile from JSON or TOML."""
    resolved = Path(path)
    observed = _observe_effective_profile(resolved)
    return _decode_effective_profile(resolved, observed.require_bytes(), git=git)


def effective_profile_identity(
    path=None,
    profile=None,
    *,
    root=None,
    raw_sha256=None,
    policy_scope=None,
):
    """Bind an EffectiveProfile and optional on-disk source into Plan inputs."""
    raw_sha = raw_sha256
    stored_path = None
    resolved_scope = policy_scope or "event_external"
    if path is not None:
        raw_path = Path(path)
        if not raw_path.is_absolute() and root is not None:
            resolved = (Path(root) / raw_path).resolve()
        else:
            resolved = raw_path.resolve()
        stored_path = str(resolved)
        if root is not None:
            base = Path(root).resolve()
            if resolved.is_relative_to(base):
                stored_path = resolved.relative_to(base).as_posix()
                if policy_scope is None:
                    resolved_scope = "repo_target_tree"
        if raw_sha is None or profile is None:
            observed = _observe_effective_profile(resolved)
            raw_sha = observed.sha256
            if profile is None:
                profile = _decode_effective_profile(resolved, observed.require_bytes())
    if not isinstance(profile, dict):
        raise ExpectedError("effective_profile_invalid")
    validate_effective_profile(profile)
    identity = {
        "effective_profile_ref": {
            "name": profile["profile_ref"]["name"],
            "version": profile["profile_ref"]["version"],
            "sha256": profile["profile_sha256"],
        },
        "profile_sha256": profile["profile_sha256"],
        "approval_digest": profile["approval_binding"]["approval_digest"],
        "profile_ref": dict(profile["profile_ref"]),
        "profile_revision": profile["profile_revision"],
        "approval_source": profile["approval_source"],
        "effective_at": profile["effective_at"],
        "evaluated_at": profile["evaluated_at"],
        "context": profile["context"],
        "action": profile["action"],
        "target": profile["target"],
        "policy_scope": resolved_scope,
        "domain_complete": bool(profile.get("domain_complete", False)),
        "authority_verified": bool(profile.get("authority_verified", False)),
    }
    if "phase" in profile:
        identity["phase"] = profile["phase"]
    if "declared_checks" in profile:
        identity["declared_checks"] = list(profile["declared_checks"])
    if "targets" in profile:
        identity["targets"] = list(profile["targets"])
    if "governed_rules" in profile and profile["governed_rules"] is not None:
        identity["governed_rules"] = dict(profile["governed_rules"])
    if stored_path is not None:
        identity["path"] = stored_path
        identity["sha256"] = raw_sha
    return identity


def scope_identity(
    consumer,
    profile_ref,
    profile_source,
    event_ref,
    source_ref,
    selection_rule_ref=None,
    hygiene_rule_ref=None,
    sources_rule_ref=None,
    profile_sha256=None,
    evaluated_at=None,
):
    return planning_view.scope_identity(
        consumer,
        profile_ref,
        profile_source,
        event_ref,
        source_ref,
        selection_rule_ref,
        hygiene_rule_ref,
        sources_rule_ref,
        profile_sha256=profile_sha256,
        evaluated_at=evaluated_at,
    )


def _git_from_changeset(changeset):
    return planning_projection.git_from_changeset(changeset)


def validate_effective_profile(profile, *, git=None):
    """Validate an EffectiveProfile payload for Schema v2."""
    return planning_scope.parse_effective_profile(
        profile, git=git, error_type=ExpectedError
    ).raw


def _policy_approval(config_policy, approval_digest, *, phase=None):
    try:
        return authority_records.lookup_effective_profile_approval(
            config_policy,
            approval_digest,
            phase=phase,
            untrusted_code="effective_profile_authority_untrusted",
        )
    except authority_records.AuthorityError as error:
        raise ExpectedError(error.code) from None


def _verify_profile_authority(
    profile,
    *,
    selection_rule=None,
    hygiene_rule=None,
    sources_rule=None,
    config_policy=None,
    independent_approval=None,
):
    """Verify whether EffectiveProfile authority is proven against governed repository rules/policy."""
    return planning_scope.verify_profile_authority(
        profile,
        selection_rule=selection_rule,
        hygiene_rule=hygiene_rule,
        sources_rule=sources_rule,
        config_policy=config_policy,
        independent_approval=independent_approval,
        error_type=ExpectedError,
    )


def _obligation_matches_scope(item, *, target_ref=None, ref_action=None, phase=None):
    return planning_projection.obligation_matches_scope(
        item, target_ref=target_ref, ref_action=ref_action, phase=phase
    )


def _parse_profile_obligations(
    effective_profile,
    *,
    hygiene_rule=None,
    sources_rule=None,
    selection_rule=None,
    selection_check_rule=None,
    workflow_rule_by_check=None,
    weaver_rule=None,
    target_ref=None,
    ref_action=None,
    ref_scopes=None,
):
    return planning_projection.resolve_expected_rules(
        effective_profile,
        hygiene_rule=hygiene_rule,
        sources_rule=sources_rule,
        selection_rule=selection_rule,
        selection_check_rule=selection_check_rule,
        workflow_rule_by_check=workflow_rule_by_check,
        weaver_rule=weaver_rule,
        target_ref=target_ref,
        ref_action=ref_action,
        ref_scopes=ref_scopes,
    ).as_tuple()


def _phase_evidence_ref(value, code):
    try:
        return wire.parse_evidence_ref(
            value, wire.EvidenceReferenceKind.NORMALIZED
        ).as_dict()
    except wire.WireError as error:
        raise ExpectedError(code) from error


def validate_phase_proof(
    phase_proof,
    *,
    scope_id,
    expected_set_ref,
    phase,
    profile_sha256,
):
    """Validate an issued #66-B2 phase proof against exact Expected identities."""
    code = "effective_profile_phase_proof_invalid"
    if not isinstance(phase_proof, dict):
        raise ExpectedError(code)
    stored_ref = phase_proof.get("proof_ref")
    if (
        not isinstance(stored_ref, str)
        or not stored_ref.startswith("sha256:")
        or len(stored_ref) != 71
    ):
        raise ExpectedError(code)
    payload = {key: val for key, val in phase_proof.items() if key != "proof_ref"}
    if _digest(payload) != stored_ref:
        raise ExpectedError(code)
    if (
        phase_proof.get("status") != "verified"
        or phase_proof.get("scope_id") != scope_id
        or phase_proof.get("expected_set_ref") != expected_set_ref
        or phase_proof.get("phase") != phase
        or phase_proof.get("profile_sha256") != profile_sha256
    ):
        raise ExpectedError(code)
    return {
        "status": "verified",
        "scope_id": scope_id,
        "expected_set_ref": expected_set_ref,
        "phase": phase,
        "profile_sha256": profile_sha256,
        "issuer_ref": _phase_evidence_ref(phase_proof.get("issuer_ref"), code),
        "verification_ref": _phase_evidence_ref(
            phase_proof.get("verification_ref"), code
        ),
        "proof_ref": stored_ref,
    }


def authenticate_phase_projection(
    projection,
    *,
    phase_authority,
    evaluated_at=None,
):
    """Authenticate a phase-bearing #66-B2 Expected v2 projection via a Phase Issuer.

    Only promotes ``status`` to ``complete`` when phase verification was the sole
    blocking gap; coexisting domain, authority, conflict, rule or multi-ref gaps
    are never cleared.
    """
    if (
        not isinstance(projection, dict)
        or projection.get("kind") != EXPECTED_KIND
        or type(projection.get("schema_version")) is not int
        or projection.get("schema_version") != EXPECTED_V2
        or projection.get("projection_source") != "effective_profile"
    ):
        raise ExpectedError("expected_projection_invalid")
    profile = validate_effective_profile(projection.get("effective_profile"))
    phase = profile.get("phase")
    if not isinstance(phase, str) or not phase or projection.get("phase") != phase:
        raise ExpectedError("effective_profile_phase_missing")
    if not callable(phase_authority):
        raise ExpectedError("phase_authority_verifier_required")
    scope_id = projection.get("scope_id")
    expected_set_ref = projection.get("expected_set_ref")
    profile_sha256 = profile["profile_sha256"]
    context = {
        "scope_id": scope_id,
        "expected_set_ref": expected_set_ref,
        "phase": phase,
        "profile_sha256": profile_sha256,
        "effective_profile": json.loads(json.dumps(profile)),
        "event_ref": json.loads(json.dumps(projection.get("event_ref"))),
        "source_ref": json.loads(json.dumps(projection.get("source_ref"))),
        "evaluated_at": evaluated_at or profile.get("evaluated_at"),
    }
    try:
        decision = phase_authority(context)
    except (KeyError, RuntimeError, TypeError, ValueError):
        raise ExpectedError("phase_authority_verifier_error") from None
    if not isinstance(decision, dict) or (
        decision.get("status") != "verified"
        or decision.get("scope_id") != scope_id
        or decision.get("expected_set_ref") != expected_set_ref
        or decision.get("phase") != phase
        or decision.get("profile_sha256") != profile_sha256
    ):
        raise ExpectedError("phase_authority_unverified")
    code = "phase_authority_unverified"
    proof = {
        "status": "verified",
        "scope_id": scope_id,
        "expected_set_ref": expected_set_ref,
        "phase": phase,
        "profile_sha256": profile_sha256,
        "issuer_ref": _phase_evidence_ref(decision.get("issuer_ref"), code),
        "verification_ref": _phase_evidence_ref(decision.get("verification_ref"), code),
    }
    proof["proof_ref"] = _digest(proof)

    updated = json.loads(json.dumps(projection))
    updated["phase_status"] = "verified"
    updated["phase_proof"] = proof
    checks = updated.get("checks") or []
    unresolved_rules = any(
        c.get("rule_status") != "resolved"
        for c in checks
        if c.get("required_by_obligations")
    )
    can_complete = (
        updated.get("reason") == "effective_profile_phase_unverified"
        and not updated.get("conflicts")
        and updated.get("authority_status") == "verified"
        and updated.get("per_ref") is None
        and bool(profile.get("domain_complete", False))
        and isinstance(profile.get("declared_checks"), list)
        and not updated.get("missing")
        and not unresolved_rules
        and updated.get("definitions_status") == "domain_complete"
        and updated.get("applicability_status") == "domain_complete"
    )
    if can_complete:
        updated["status"] = "complete"
        updated["reason"] = (
            "domain_complete_empty" if not checks else "expected_domain_complete"
        )
        updated["consumer_completeness"] = "expected_domain_complete"
    return updated


def derive_expected_checks(
    changeset,
    check_scope,
    *,
    config_path,
    consumer=None,
    profile_ref=None,
    profile_source=None,
    content_binding=None,
    hygiene_config=None,
    hygiene_identity=None,
    sources_config=None,
    sources_identity=None,
    effective_profile=None,
    code_prefixes=None,
    source_prefixes=None,
    weaver_prefixes=None,
    selection_config=None,
    selection_binding=None,
    per_ref_scopes=None,
    per_ref_selections=None,
    per_ref_effective_profiles=None,
    root=None,
    workflow_config_digests=None,
    independent_approval=None,
):
    """Derive Expected Checks projection (Schema v1 partial, or Schema v2 with EffectiveProfile)."""
    return planning_projection.derive_expected_checks(
        changeset,
        check_scope,
        config_path=config_path,
        consumer=consumer,
        profile_ref=profile_ref,
        profile_source=profile_source,
        content_binding=content_binding,
        hygiene_config=hygiene_config,
        hygiene_identity=hygiene_identity,
        sources_config=sources_config,
        sources_identity=sources_identity,
        effective_profile=effective_profile,
        code_prefixes=code_prefixes,
        source_prefixes=source_prefixes,
        weaver_prefixes=weaver_prefixes,
        selection_config=selection_config,
        selection_binding=selection_binding,
        per_ref_scopes=per_ref_scopes,
        per_ref_selections=per_ref_selections,
        per_ref_effective_profiles=per_ref_effective_profiles,
        root=root,
        workflow_config_digests=workflow_config_digests,
        independent_approval=independent_approval,
        error_type=ExpectedError,
    )


def verify_per_ref_source_handoff(plan, *, root=None, materialized_sources=None):
    """Assess non-ODB vs ODB per-Ref Source-bound verification for a multi-ref Plan."""
    return planning_verification.verify_per_ref_source_handoff(
        plan,
        root=root,
        materialized_sources=materialized_sources,
        error_type=ExpectedError,
    )


def validate_projection(
    expected,
    git,
    check_scope=None,
    *,
    plan=None,
    root=None,
    materialized_sources=None,
):
    """Recompute identities and cross-check the projection against Plan git."""
    return planning_verification.validate_projection(
        expected,
        git,
        check_scope,
        plan=plan,
        root=root,
        materialized_sources=materialized_sources,
        error_type=ExpectedError,
    )
