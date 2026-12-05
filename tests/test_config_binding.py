from dataclasses import replace

import pytest

from engineering_ci import execution, hygiene, selection, sources
from engineering_ci.configuration import binding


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
