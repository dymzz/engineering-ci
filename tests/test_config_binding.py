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
    """R4: IP04 TOML loading and wire restoration share single Draft 2020-12 schemas and generated TypedDicts."""
    import hashlib
    import json

    from engineering_ci.identity import wire as identity_wire
    from engineering_ci.identity.wire_types import (
        config_hygiene_v1_schema as hygiene_types,
    )
    from engineering_ci.identity.wire_types import (
        config_selection_v1_schema as selection_types,
    )
    from engineering_ci.identity.wire_types import (
        config_sources_v1_schema as sources_types,
    )
    from engineering_ci.identity.wire_types import (
        declared_config_hygiene_v1_schema as declared_hygiene_types,
    )
    from engineering_ci.identity.wire_types import (
        declared_config_selection_v1_schema as declared_selection_types,
    )
    from engineering_ci.identity.wire_types import (
        declared_config_sources_v1_schema as declared_sources_types,
    )

    # 1. Single structural field authority: domain key sets AND generated TypedDicts match schemas.
    assert config_wire.declared_config_fields("config.hygiene", 1) == hygiene._TOP_KEYS
    assert (
        config_wire.declared_config_fields("declared_config.hygiene", 1)
        == hygiene._TOP_KEYS
    )
    assert config_wire.declared_config_fields("config.sources", 1) == sources._KEYS
    assert (
        config_wire.declared_config_fields("declared_config.sources", 1)
        == sources._KEYS
    )
    assert (
        config_wire.declared_config_fields("config.selection", 1)
        == selection._CONFIG_KEYS
    )
    assert (
        config_wire.declared_config_fields("declared_config.selection", 1)
        == selection._CONFIG_KEYS
    )

    hyg_schema = identity_wire.bundled_schema_document("config.hygiene", 1)
    src_schema = identity_wire.bundled_schema_document("config.sources", 1)
    sel_schema = identity_wire.bundled_schema_document("config.selection", 1)
    assert set(hygiene_types.HygieneConfigWire.__annotations__) == set(
        hyg_schema["properties"]
    )
    for sub_name, td in (
        ("docs", hygiene_types.Docs),
        ("lychee", hygiene_types.Lychee),
        ("forwarding", hygiene_types.Forwarding),
        ("vulture", hygiene_types.Vulture),
        ("tach", hygiene_types.Tach),
    ):
        assert set(td.__annotations__) == set(
            hyg_schema["properties"][sub_name]["properties"]
        )
    assert set(sources_types.SourcesConfigWire.__annotations__) == set(
        src_schema["properties"]
    )
    assert set(selection_types.SelectionConfigWire.__annotations__) == set(
        sel_schema["properties"]
    )
    for sub_name, td in (
        ("check_scope", selection_types.CheckScope),
        ("workflow_checks", selection_types.WorkflowChecks),
        ("commit", selection_types.Commit),
        ("push", selection_types.Push),
    ):
        assert set(td.__annotations__) == set(
            sel_schema["properties"][sub_name]["properties"]
        )
    base_declared_props = set(
        identity_wire.default_schema_registry()._ref_registry.contents(
            "eci-schema:///common.v1.schema.json"
        )["$defs"]["declared_config_base"]["properties"]
    )
    for kind, td in (
        ("declared_config.hygiene", declared_hygiene_types.DeclaredHygieneConfigWire),
        ("declared_config.sources", declared_sources_types.DeclaredSourcesConfigWire),
        (
            "declared_config.selection",
            declared_selection_types.DeclaredSelectionConfigWire,
        ),
    ):
        schema_doc = identity_wire.bundled_schema_document(kind, 1)
        assert set(td.__annotations__) == base_declared_props | set(
            schema_doc["properties"]
        )

    # 2. Raw wire bytes decode through BASE.wire:decode_document and retain raw_sha256 + schema_id.
    hyg_path = tmp_path / "ci-hygiene.toml"
    hyg_path.write_text(
        'schema_version = 1\nchecks = ["whitespace", "vulture"]\n'
        "[vulture]\nmin_confidence = 80\nadvisory_exit_codes = [3]\n",
        encoding="utf-8",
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
        == "eci-schema:///declared_config.hygiene.v1.schema.json"
    )
    assert restored_record.model == hyg_bound.model
    assert hygiene.config_from_identity(hyg_bytes) == hyg_bound.model

    # 3. Sources & Selection declared configs roundtrip through TOML, dict wire, and raw bytes.
    src_path = tmp_path / "sources.toml"
    src_path.write_text(
        'schema_version = 1\nmanifest = "data.json"\nacquired_roots = ["data/"]\n'
        'exempt_paths = ["data/README.md"]\nrequire_text_unset = false\n',
        encoding="utf-8",
    )
    src_bound = sources.bind_config(src_path, root=tmp_path)
    src_bytes = json.dumps(src_bound.identity, sort_keys=True).encode("utf-8")
    assert sources.config_from_identity(src_bound.identity) == src_bound.model
    assert sources.config_from_identity(src_bytes) == src_bound.model

    sel_path = tmp_path / "ci-selection.toml"
    sel_path.write_text(
        'schema_version = 1\nframework = "pytest"\n'
        '[check_scope]\ncode_prefixes = ["src/"]\n'
        '[workflow_checks]\nzizmor_persona = "pedantic"\nzizmor_offline = false\n'
        "[commit]\nselect_tests = false\n"
        '[push]\nnew_ref_baseline = "origin/main"\nselect_tests = false\n'
        '[prerequisite_actions.build]\ntype = "command"\nargv = ["python", "build.py"]\n',
        encoding="utf-8",
    )
    sel_bound = selection.bind_config(sel_path, root=tmp_path)
    sel_bytes = json.dumps(sel_bound.identity, sort_keys=True).encode("utf-8")
    assert selection.config_from_identity(sel_bound.identity) == sel_bound.model
    assert selection.config_from_identity(sel_bytes) == sel_bound.model

    # 4. Selection wire identity omitting optional checks/weaver_prefixes/commit restores defaults cleanly.
    minimal_norm = {
        "schema_version": 1,
        "tach": "tach.toml",
        "tests_dir": "tests",
        "src_root": "src",
        "framework": "pytest",
        "check_scope": {"code_prefixes": ["src/"]},
    }
    minimal_sha = "a" * 64
    minimal_identity = {
        "path": "ci-selection.toml",
        "sha256": minimal_sha,
        "schema_version": 1,
        "policy_scope": "repo_target_tree",
        "normalized": minimal_norm,
        "effective_config_ref": {
            "name": "engineering-ci.selection",
            "version": "1",
            "sha256": f"sha256:{selection._config_ref_digest(minimal_sha, minimal_norm)}",
        },
    }
    minimal_cfg = selection.config_from_identity(minimal_identity)
    assert minimal_cfg.checks == ()
    assert minimal_cfg.check_scope.weaver_prefixes == ()
    assert minimal_cfg.commit.select_tests is True

    # 5. Invalid nested structures & strict domain integers are rejected identically on TOML AND wire paths.
    bad_hyg_toml = tmp_path / "bad-hygiene.toml"
    for toml_text, expected_code in (
        ('schema_version = 1\nchecks = ["bogus"]\n', "checks_invalid"),
        ('schema_version = 1\n[docs]\nsuffixes = ["md"]\n', "docs_invalid"),
        ("schema_version = 1\n[vulture]\nunknown_key = 1\n", "vulture_invalid"),
        ("schema_version = 1\n[vulture]\nmin_confidence = 101\n", "vulture_invalid"),
        ("schema_version = 1\n[vulture]\nmin_confidence = 60.0\n", "vulture_invalid"),
        (
            "schema_version = 1\n[vulture]\nadvisory_exit_codes = [3.0]\n",
            "vulture_invalid",
        ),
        (
            "schema_version = 1\n[vulture]\nadvisory_exit_codes = [true]\n",
            "vulture_invalid",
        ),
    ):
        bad_hyg_toml.write_text(toml_text, encoding="utf-8")
        with pytest.raises(hygiene.HygieneError, match=expected_code):
            hygiene.bind_config(bad_hyg_toml, root=tmp_path)

    # Wire path also enforces strict int on domain integer fields (rejects float 60.0) and schema rules.
    float_vulture_norm = {
        **hyg_bound.identity["normalized"],
        "vulture": {
            **hyg_bound.identity["normalized"]["vulture"],
            "min_confidence": 60.0,
        },
    }
    with pytest.raises(hygiene.HygieneError, match="vulture_invalid"):
        config_wire.restore_declared_config(
            {**hyg_bound.identity, "normalized": float_vulture_norm},
            verify_ref=lambda _i, _n: None,
            build_model=hygiene._config_from_values,
            error_type=hygiene.HygieneError,
            document_kind="declared_config.hygiene",
            schema_version=1,
        )

    bad_src_toml = tmp_path / "bad-sources.toml"
    for toml_text, expected_code in (
        (
            'schema_version = 1\nmanifest = "data.json"\nacquired_roots = []\n',
            "acquired_roots_invalid",
        ),
        (
            (
                'schema_version = 1\nmanifest = "data.json"\nacquired_roots = ["d/"]\n'
                'require_text_unset = "yes"\n'
            ),
            "boolean_invalid",
        ),
        (
            (
                'schema_version = 1\nmanifest = "data.json"\nacquired_roots = ["d/"]\n'
                "unexpected = 1\n"
            ),
            "config_invalid",
        ),
    ):
        bad_src_toml.write_text(toml_text, encoding="utf-8")
        with pytest.raises(sources.SourcesError, match=expected_code):
            sources.bind_config(bad_src_toml, root=tmp_path)

    bad_sel_toml = tmp_path / "bad-selection.toml"
    for toml_text, expected_code in (
        ('schema_version = 1\nframework = "nose"\n', "framework_unsupported"),
        ("schema_version = 1\n[check_scope]\nbogus = []\n", "check_scope_invalid"),
        (
            'schema_version = 1\n[workflow_checks]\nzizmor_persona = "unknown"\n',
            "workflow_checks_invalid",
        ),
        (
            'schema_version = 1\n[[non_code_rules]]\nprefix = "a/"\nexact = "a/b"\ntests = ["t"]\n',
            "non_code_rules_invalid",
        ),
    ):
        bad_sel_toml.write_text(toml_text, encoding="utf-8")
        with pytest.raises(selection.SelectionError, match=expected_code):
            selection.bind_config(bad_sel_toml, root=tmp_path)

    # 6. Dynamic map keys literally named "schema_version" are valid config names, NOT version fields.
    dyn_sel_path = tmp_path / "dyn-selection.toml"
    dyn_sel_path.write_text(
        "schema_version = 1\n"
        "[module_tests]\n"
        'schema_version = ["tests.test_versions"]\n'
        "[prerequisites]\n"
        'schema_version = ["tests.test_versions"]\n'
        "[prerequisite_actions.schema_version]\n"
        'type = "command"\n'
        'argv = ["python", "-V"]\n'
        "[push.target_baselines]\n"
        'schema_version = "origin/main"\n',
        encoding="utf-8",
    )
    dyn_bound = selection.bind_config(dyn_sel_path, root=tmp_path)
    assert dyn_bound.model.module_tests == {"schema_version": ("tests.test_versions",)}
    assert dyn_bound.model.prerequisites == {"schema_version": ("tests.test_versions",)}
    assert dyn_bound.model.prerequisite_actions["schema_version"]["type"] == "command"
    assert dyn_bound.model.push.target_baselines == {"schema_version": "origin/main"}
    dyn_bytes = json.dumps(dyn_bound.identity, sort_keys=True).encode("utf-8")
    assert selection.config_from_identity(dyn_bound.identity) == dyn_bound.model
    assert selection.config_from_identity(dyn_bytes) == dyn_bound.model

    bad_dyn_sel = tmp_path / "bad-dyn-selection.toml"
    bad_dyn_sel.write_text(
        "schema_version = 1\n[module_tests]\nschema_version = 123\n",
        encoding="utf-8",
    )
    with pytest.raises(selection.SelectionError, match="module_tests_invalid"):
        selection.bind_config(bad_dyn_sel, root=tmp_path)

    # 7. Trailing LF / CR / NUL are rejected by common.v1.schema.json on real TOML and wire paths.
    lf_hyg = tmp_path / "lf-hygiene.toml"
    lf_hyg.write_text(
        'schema_version = 1\n[docs]\nsuffixes = [".md\\n"]\n', encoding="utf-8"
    )
    with pytest.raises(hygiene.HygieneError, match="docs_invalid"):
        hygiene.bind_config(lf_hyg, root=tmp_path)

    lf_src = tmp_path / "lf-sources.toml"
    lf_src.write_text(
        'schema_version = 1\nmanifest = "data.json\\n"\nacquired_roots = ["data/"]\n',
        encoding="utf-8",
    )
    with pytest.raises(sources.SourcesError, match="manifest_invalid"):
        sources.bind_config(lf_src, root=tmp_path)

    lf_sel = tmp_path / "lf-selection.toml"
    lf_sel.write_text(
        'schema_version = 1\n[workflow_checks]\nactionlint_config = "\\n"\n',
        encoding="utf-8",
    )
    with pytest.raises(selection.SelectionError, match="workflow_checks_invalid"):
        selection.bind_config(lf_sel, root=tmp_path)

    # Trailing LF in persisted wire sha256 and normalized bounded_text is rejected.
    with pytest.raises(hygiene.HygieneError, match="config_identity_invalid"):
        hygiene.config_from_identity(
            {**hyg_bound.identity, "sha256": f"{hyg_bound.identity['sha256']}\n"}
        )
    with pytest.raises(hygiene.HygieneError, match="config_identity_invalid"):
        hygiene.config_from_identity(
            {
                **hyg_bound.identity,
                "effective_check_config_ref": {
                    **hyg_bound.identity["effective_check_config_ref"],
                    "sha256": f"{hyg_bound.identity['effective_check_config_ref']['sha256']}\n",
                },
            }
        )

    # 8. Schema + shared restoration boundary reject unknown fields, non-int schema_version (top-level & normalized),
    # and float/bool config_ref.version while preserving real string ("1") and positive int (1) ref versions.
    with pytest.raises(hygiene.HygieneError, match="config_identity_invalid"):
        hygiene.config_from_identity({**hyg_bound.identity, "unexpected_envelope": 1})

    with pytest.raises(hygiene.HygieneError, match="config_identity_invalid"):
        hygiene.config_from_identity(
            {
                **hyg_bound.identity,
                "normalized": {**hyg_bound.identity["normalized"], "bogus": True},
            }
        )

    for bad_ver in (True, False, 1.0, "1", 0, 2):
        # Top-level declared_config envelope version rejected.
        with pytest.raises(hygiene.HygieneError, match="config_identity_invalid"):
            hygiene.config_from_identity(
                {**hyg_bound.identity, "schema_version": bad_ver}
            )
        # Inner normalized.schema_version rejected across all 3 real consumers.
        with pytest.raises(hygiene.HygieneError, match="config_identity_invalid"):
            hygiene.config_from_identity(
                {
                    **hyg_bound.identity,
                    "normalized": {
                        **hyg_bound.identity["normalized"],
                        "schema_version": bad_ver,
                    },
                }
            )
        with pytest.raises(sources.SourcesError, match="config_invalid"):
            sources.config_from_identity(
                {
                    **src_bound.identity,
                    "normalized": {
                        **src_bound.identity["normalized"],
                        "schema_version": bad_ver,
                    },
                }
            )
        with pytest.raises(selection.SelectionError, match="config_identity_invalid"):
            selection.config_from_identity(
                {
                    **sel_bound.identity,
                    "normalized": {
                        **sel_bound.identity["normalized"],
                        "schema_version": bad_ver,
                    },
                }
            )

    # Reference identity domain (config_ref.version): accepts real string "1" and positive int 1,
    # rejects float 1.0 masquerading as int, bool, 0, and empty string.
    int_ref_hyg = {
        **hyg_bound.identity,
        "effective_check_config_ref": {
            **hyg_bound.identity["effective_check_config_ref"],
            "version": 1,
        },
    }
    assert hygiene.config_from_identity(int_ref_hyg) == hyg_bound.model
    int_ref_sel = {
        **sel_bound.identity,
        "effective_config_ref": {
            **sel_bound.identity["effective_config_ref"],
            "version": 1,
        },
        "effective_check_config_ref": {
            **sel_bound.identity["effective_check_config_ref"],
            "version": 1,
        },
    }
    assert selection.config_from_identity(int_ref_sel) == sel_bound.model

    for bad_ref_ver in (1.0, True, False, 0, -1, ""):
        with pytest.raises(hygiene.HygieneError, match="config_identity_invalid"):
            hygiene.config_from_identity(
                {
                    **hyg_bound.identity,
                    "effective_check_config_ref": {
                        **hyg_bound.identity["effective_check_config_ref"],
                        "version": bad_ref_ver,
                    },
                }
            )
        with pytest.raises(sources.SourcesError, match="config_invalid"):
            sources.config_from_identity(
                {
                    **src_bound.identity,
                    "effective_check_config_ref": {
                        **src_bound.identity["effective_check_config_ref"],
                        "version": bad_ref_ver,
                    },
                }
            )
        with pytest.raises(selection.SelectionError, match="config_identity_invalid"):
            selection.config_from_identity(
                {
                    **sel_bound.identity,
                    "effective_config_ref": {
                        **sel_bound.identity["effective_config_ref"],
                        "version": bad_ref_ver,
                    },
                }
            )

    # Duplicate keys in raw wire bytes are rejected fail-closed before model restoration.
    with pytest.raises(hygiene.HygieneError, match="config_identity_invalid"):
        hygiene.config_from_identity(
            b'{"normalized":{"schema_version":1,"schema_version":1}}'
        )
