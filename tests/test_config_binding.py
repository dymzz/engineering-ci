from dataclasses import replace

import pytest

from engineering_ci import execution, expected_checks, hygiene, selection, sources
from engineering_ci.configuration import binding
from engineering_ci.configuration import wire as config_wire


def test_execution_reuses_bound_config_and_detects_a_later_edit(tmp_path, monkeypatch):
    path = tmp_path / "ci-hygiene.toml"
    path.write_text('schema_version = 1\nchecks = ["whitespace"]\n', encoding="utf-8")
    declared = hygiene.config_identity(path, root=tmp_path)
    plan = {"inputs": {"hygiene": declared}}
    observations = []
    real_observe = binding.observe_bytes

    def observe(*args, **kwargs):
        observations.append(args[0])
        return real_observe(*args, **kwargs)

    monkeypatch.setattr(binding, "observe_bytes", observe)
    config_bindings = {}
    kwargs = {"key": "hygiene", "config_bindings": config_bindings}
    first, error = execution._load_verified_config(plan, tmp_path, None, **kwargs)
    assert error is None
    second, error = execution._load_verified_config(plan, tmp_path, path, **kwargs)
    assert error is None
    assert second is first
    assert observations == [path]

    path.write_text(
        'schema_version = 1\nchecks = ["whitespace", "docs"]\n', encoding="utf-8"
    )
    assert execution._load_verified_config(plan, tmp_path, None, **kwargs) == (
        None,
        "hygiene_config_changed_during_read",
    )
    assert observations == [path]


def test_binding_detects_replacement_between_parse_and_identity(tmp_path):
    path = tmp_path / "ci-hygiene.toml"
    path.write_text('schema_version = 1\nchecks = ["whitespace"]\n', encoding="utf-8")
    replacement = tmp_path / "replacement.toml"
    replacement.write_text('schema_version = 1\nchecks = ["docs"]\n', encoding="utf-8")

    def parse(raw):
        model = hygiene._CONFIG_CODEC.parse(raw)
        replacement.replace(path)
        return model

    codec = replace(hygiene._CONFIG_CODEC, parse=parse)
    with pytest.raises(hygiene.HygieneError, match="config_changed_during_read"):
        binding.bind_config(binding.ConfigLocation.resolve(path, root=tmp_path), codec)


def test_declared_identity_does_not_equate_boolean_and_integer_versions(tmp_path):
    path = tmp_path / "ci-hygiene.toml"
    path.write_text('schema_version = 1\nchecks = ["whitespace"]\n', encoding="utf-8")
    identity = hygiene.config_identity(path, root=tmp_path)
    identity["normalized"]["schema_version"] = True
    assert execution._load_verified_config(
        {"inputs": {"hygiene": identity}}, tmp_path, None, key="hygiene"
    ) == (None, "hygiene_config_identity_mismatch")


def test_custom_selection_path_drives_execution_scope(tmp_path):
    (tmp_path / "ci-selection.toml").write_text("different input", encoding="utf-8")
    custom = tmp_path / "selection with spaces.toml"
    custom.write_text(
        "schema_version = 1\n[check_scope]\ncode_prefixes = []\n", encoding="utf-8"
    )
    observed = selection.bind_config(custom.name, root=tmp_path)
    plan = {
        "generator": {"config_sha256": observed.identity["sha256"]},
        "inputs": {"config": observed.identity},
        "selection": {"code_prefixes": ["wrong/"]},
    }
    assert execution._resolved_code_prefixes(plan, tmp_path) == (
        None,
        "selection_code_prefixes_mismatch",
    )
    plan["selection"]["code_prefixes"] = []
    assert execution._resolved_code_prefixes(plan, tmp_path) == ((), None)
    assert (
        selection.config_from_identity(observed.identity).check_scope.code_prefixes
        == ()
    )


@pytest.mark.parametrize("domain", [hygiene, selection, sources])
@pytest.mark.parametrize("bad_version", ["true", "1.0"])
def test_domain_config_rejects_inexact_schema_version(tmp_path, domain, bad_version):
    path = tmp_path / "config.toml"
    path.write_text(f"schema_version = {bad_version}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="config_schema_unsupported"):
        domain.bind_config(path, root=tmp_path)


def test_sources_accepts_empty_field_names_with_consistent_wire_model(tmp_path):
    path = tmp_path / "sources.toml"
    path.write_text(
        'schema_version = 1\nmanifest = "data.json"\nacquired_roots = ["data/"]\n'
        'entries_key = ""\nsize_field = ""\nrequire_text_unset = false\n',
        encoding="utf-8",
    )
    bound = sources.bind_config(path, root=tmp_path)
    assert bound.model.entries_key == bound.model.size_field == ""
    assert bound.model.require_text_unset is False
    assert sources.config_from_identity(bound.identity) == bound.model
    path.write_text(
        'schema_version = 1\nmanifest = "data.json"\nacquired_roots = ["data/"]\n'
        "entries_key = false\n",
        encoding="utf-8",
    )
    with pytest.raises(sources.SourcesError, match="entries_key_invalid"):
        sources.bind_config(path, root=tmp_path)


def test_restore_declared_config_separates_wire_restoration_from_live_binding(tmp_path):
    path = tmp_path / "ci-hygiene.toml"
    path.write_text('schema_version = 1\nchecks = ["whitespace"]\n', encoding="utf-8")
    bound = hygiene.bind_config(path, root=tmp_path)

    # Deleting the file proves restore_declared_config does not claim live disk proof.
    path.unlink()
    restored = config_wire.restore_declared_config_record(
        bound.identity,
        verify_ref=lambda _identity, _norm: None,
        build_model=hygiene._config_from_values,
        error_type=hygiene.HygieneError,
    )
    assert restored.verified_on_disk is False
    assert restored.model == bound.model
    assert hygiene.config_from_identity(bound.identity) == bound.model

    tampered = {**bound.identity, "effective_check_config_ref": {"name": "wrong"}}
    with pytest.raises(hygiene.HygieneError, match="config_identity_invalid"):
        hygiene.config_from_identity(tampered)


def test_effective_profile_identity_reads_once_and_rejects_duplicate_keys(
    tmp_path, monkeypatch
):
    profile = expected_checks.build_effective_profile(
        profile_ref={"name": "repo-default", "version": "1.0.0"},
        profile_revision="rev-1",
        approval_source="org-governance",
        effective_at="2026-01-01T00:00:00Z",
        evaluated_at="2026-01-02T00:00:00Z",
        context="pull_request",
        action="check",
        target="pr_head",
        required_obligations=[],
    )
    profile_path = tmp_path / "ci-effective-profile.json"
    profile_path.write_text(
        expected_checks.json.dumps(profile, sort_keys=True), encoding="utf-8"
    )

    calls = []
    real_observe = expected_checks.observe_bytes

    def counting_observe(*args, **kwargs):
        calls.append(args[0])
        return real_observe(*args, **kwargs)

    monkeypatch.setattr(expected_checks, "observe_bytes", counting_observe)
    identity = expected_checks.effective_profile_identity(profile_path, root=tmp_path)
    assert calls == [profile_path.resolve()]
    assert identity["profile_sha256"] == profile["profile_sha256"]

    dup_path = tmp_path / "dup-profile.json"
    dup_path.write_bytes(b'{"profile_revision":"1","profile_revision":"2"}')
    with pytest.raises(
        expected_checks.ExpectedError, match="effective_profile_invalid"
    ):
        expected_checks.load_effective_profile(dup_path)

    nan_path = tmp_path / "nan-profile.json"
    nan_path.write_bytes(b'{"schema_version":NaN}')
    with pytest.raises(
        expected_checks.ExpectedError, match="effective_profile_invalid"
    ):
        expected_checks.load_effective_profile(nan_path)


def test_selection_verify_config_identity_reuses_declared_config_predicate(tmp_path):
    path = tmp_path / "ci-selection.toml"
    path.write_text(
        'schema_version = 1\n[check_scope]\ncode_prefixes = ["src/"]\n',
        encoding="utf-8",
    )
    identity = selection.bind_config(path, root=tmp_path).identity
    verified = selection.verify_config_identity_matches_file(
        identity, root=tmp_path, require_file=True
    )
    assert verified.check_scope.code_prefixes == ("src/",)

    drifted_scope = {**identity, "policy_scope": "different_scope"}
    with pytest.raises(selection.SelectionError, match="config_identity_file_mismatch"):
        selection.verify_config_identity_matches_file(
            drifted_scope, root=tmp_path, require_file=True
        )

    bool_schema = {
        **identity,
        "normalized": {**identity["normalized"], "schema_version": True},
    }
    with pytest.raises(selection.SelectionError):
        selection.verify_config_identity_matches_file(
            bool_schema, root=tmp_path, require_file=True
        )


def test_r4_declared_config_wire_uses_versioned_schemas_and_single_field_authority(
    tmp_path,
):
    """R4: IP04 config restoration consumes versioned Draft 2020-12 schemas from bytes and dicts."""
    import hashlib
    import json

    from engineering_ci.identity import wire as identity_wire

    # 1. Single structural field authority: domain key sets come directly from the versioned schemas.
    assert (
        config_wire.declared_config_fields("declared_config.hygiene", 1)
        == hygiene._TOP_KEYS
    )
    assert (
        config_wire.declared_config_fields("declared_config.sources", 1)
        == sources._KEYS
    )
    assert (
        config_wire.declared_config_fields("declared_config.selection", 1)
        == selection._CONFIG_KEYS
    )

    # 2. Raw wire bytes decode through BASE.wire:decode_document and retain raw_sha256 + schema_id.
    hyg_path = tmp_path / "ci-hygiene.toml"
    hyg_path.write_text(
        'schema_version = 1\nchecks = ["whitespace"]\n', encoding="utf-8"
    )
    hyg_bound = hygiene.bind_config(hyg_path, root=tmp_path)
    hyg_bytes = json.dumps(hyg_bound.identity, sort_keys=True).encode("utf-8")
    hyg_path.unlink()

    restored_record = config_wire.restore_declared_config_record(
        hyg_bytes,
        verify_ref=lambda _identity, _norm: None,
        build_model=hygiene._config_from_values,
        error_type=hygiene.HygieneError,
        document_kind="declared_config.hygiene",
        schema_version=1,
    )
    assert restored_record.verified_on_disk is False
    assert restored_record.raw_sha256 == hashlib.sha256(hyg_bytes).hexdigest()
    assert (
        restored_record.schema_id
        == "urn:engineering-ci:schema:declared_config.hygiene:v1"
    )
    assert restored_record.model == hyg_bound.model
    assert hygiene.config_from_identity(hyg_bytes) == hyg_bound.model

    # 3. Sources & Selection declared configs restore from both bytes and dict.
    src_path = tmp_path / "sources.toml"
    src_path.write_text(
        'schema_version = 1\nmanifest = "data.json"\nacquired_roots = ["data/"]\n',
        encoding="utf-8",
    )
    src_bound = sources.bind_config(src_path, root=tmp_path)
    src_bytes = json.dumps(src_bound.identity, sort_keys=True).encode("utf-8")
    assert sources.config_from_identity(src_bytes) == src_bound.model

    sel_path = tmp_path / "ci-selection.toml"
    sel_path.write_text(
        'schema_version = 1\n[check_scope]\ncode_prefixes = ["src/"]\n',
        encoding="utf-8",
    )
    sel_bound = selection.bind_config(sel_path, root=tmp_path)
    sel_bytes = json.dumps(sel_bound.identity, sort_keys=True).encode("utf-8")
    assert selection.config_from_identity(sel_bytes) == sel_bound.model

    # 4. Historical golden selection identity omitting optional checks/weaver_prefixes/commit restores cleanly.
    legacy_norm = {
        "tach": "tach.toml",
        "tests_dir": "tests",
        "src_root": "src",
        "framework": "pytest",
        "check_scope": {"code_prefixes": ["src/"]},
    }
    legacy_sha = "a" * 64
    legacy_identity = {
        "path": "ci-selection.toml",
        "sha256": legacy_sha,
        "schema_version": 1,
        "policy_scope": "repo_target_tree",
        "normalized": legacy_norm,
        "effective_config_ref": {
            "name": "engineering-ci.selection",
            "version": "1",
            "sha256": f"sha256:{selection._config_ref_digest(legacy_sha, legacy_norm)}",
        },
    }
    legacy_cfg = selection.config_from_identity(legacy_identity)
    assert legacy_cfg.checks == ()
    assert legacy_cfg.check_scope.weaver_prefixes == ()
    assert legacy_cfg.commit.select_tests is True

    # 5. Schema rejects unknown envelope fields, unknown normalized fields, and float/bool versions.
    with pytest.raises(hygiene.HygieneError, match="config_identity_invalid"):
        hygiene.config_from_identity({**hyg_bound.identity, "unexpected_envelope": 1})

    with pytest.raises(hygiene.HygieneError, match="config_identity_invalid"):
        hygiene.config_from_identity(
            {
                **hyg_bound.identity,
                "normalized": {**hyg_bound.identity["normalized"], "bogus": True},
            }
        )

    for bad_ver in (True, 1.0, 2):
        with pytest.raises(identity_wire.WireError) as wire_err:
            identity_wire.validate_document(
                {
                    **hyg_bound.identity,
                    "normalized": {
                        **hyg_bound.identity["normalized"],
                        "schema_version": bad_ver,
                    },
                },
                "declared_config.hygiene",
                1,
                require_envelope_kind=False,
                require_envelope_version=False,
            )
        expected_code = (
            "document_version_unsupported" if bad_ver == 2 else "wire_version_invalid"
        )
        assert wire_err.value.code == expected_code

    # Duplicate keys in raw wire bytes are rejected fail-closed before model restoration.
    with pytest.raises(hygiene.HygieneError, match="config_identity_invalid"):
        hygiene.config_from_identity(
            b'{"normalized":{"schema_version":1,"schema_version":1}}'
        )
