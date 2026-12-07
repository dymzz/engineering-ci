"""Wire properties and compatibility at the actual evidence readers."""

import hashlib
import json

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from engineering_ci import (
    admission,
    check_contract,
    expected_checks,
    hooks,
    local_actions_handoff,
    reconciliation,
    required_assessment,
    required_assessment_check,
    required_assessment_publish,
    verify_report,
)
from engineering_ci.identity import wire

_json_scalar = (
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text()
)
_json_value = st.recursive(
    _json_scalar,
    lambda children: (
        st.lists(children, max_size=4)
        | st.dictionaries(st.text(), children, max_size=4)
    ),
    max_leaves=20,
)


@settings(max_examples=200, database=None)
@given(payload=st.dictionaries(st.text(), _json_value, max_size=6))
@example(payload={"β": ["雪", {"": None}]})
def test_document_retains_payload_and_each_observed_byte_digest(payload):
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    spaced = (
        json.dumps(payload, ensure_ascii=True, sort_keys=True, indent=2).encode()
        + b"\n"
    )
    parsed = wire.decode_document(compact, max_bytes=len(compact))
    alternative = wire.decode_document(spaced, max_bytes=len(spaced))
    assert parsed.payload == alternative.payload == payload
    assert parsed.raw_sha256 == hashlib.sha256(compact).hexdigest()
    assert alternative.raw_sha256 == hashlib.sha256(spaced).hexdigest()
    assert parsed.raw_sha256 != alternative.raw_sha256


@settings(max_examples=200, database=None)
@given(key=st.text())
@example(key="雪")
def test_duplicate_keys_are_rejected_in_the_original_nested_json(key):
    encoded = json.dumps(key).encode()
    raw = b'{"nested":{' + encoded + b":0," + encoded + b":1}}"
    with pytest.raises(wire.WireError, match="document_duplicate_key"):
        wire.decode_document(raw, max_bytes=len(raw))


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b'{"x":NaN}', "document_nonfinite_number"),
        (b'{"x":[1e999]}', "document_nonfinite_number"),
        (b'{"kind":"other","schema_version":1}', "document_kind_unknown"),
        (b'{"kind":"example","schema_version":true}', "wire_version_invalid"),
        (b'{"kind":"example","schema_version":1.0}', "wire_version_invalid"),
        (b'{"kind":"example","schema_version":2}', "document_version_unsupported"),
        (b'{"x":"\xff"}', "document_json_invalid"),
        (b"[]", "document_shape_invalid"),
    ],
)
def test_invalid_document_preserves_the_boundary_error(raw, reason):
    with pytest.raises(wire.WireError, match=reason):
        wire.decode_document(raw, "example", 1, max_bytes=len(raw))


def test_document_size_limit_is_measured_on_observed_bytes():
    raw = '{"name":"雪"}'.encode()
    assert wire.decode_document(raw, max_bytes=len(raw)).payload == {"name": "雪"}
    with pytest.raises(wire.WireError, match="document_size_exceeded"):
        wire.decode_document(raw, max_bytes=len(raw) - 1)


@settings(max_examples=200, database=None)
@given(
    name=st.text(st.characters(blacklist_characters="\0\r\n"), min_size=1, max_size=40),
    version=st.integers() | st.text(min_size=1, max_size=40),
    digest=st.binary(min_size=32, max_size=32).map(bytes.hex),
    explicit_null=st.booleans(),
)
def test_legacy_readers_preserve_existing_reference_wire(
    name, version, digest, explicit_null
):
    raw = {"name": name, "version": version, "sha256": digest}
    if explicit_null:
        raw["path"] = None
    assert (
        wire.parse_evidence_ref(raw, wire.EvidenceReferenceKind.BARE).version == version
    )
    assert admission._evidence_ref(raw, "invalid") == raw
    assert reconciliation._evidence_ref(raw, "invalid") == raw
    assert required_assessment._evidence_ref(raw, "invalid") == raw
    prefixed = {**raw, "sha256": "sha256:" + digest}
    assert (
        required_assessment._evidence_ref(prefixed, "invalid", allow_prefix=True)
        == prefixed
    )
    with pytest.raises(required_assessment.RequiredAssessmentError, match="invalid"):
        required_assessment._evidence_ref(prefixed, "invalid")


@settings(max_examples=200, database=None)
@given(
    name=st.text(max_size=25).map(lambda tail: "证据 " + tail),
    version=st.text(max_size=20).map(lambda tail: "v" + tail),
    digest=st.binary(min_size=32, max_size=32).map(bytes.hex),
)
def test_legacy_publisher_readers_keep_their_normalized_representation(
    name, version, digest
):
    raw = {"name": name, "version": version, "sha256": digest.upper(), "path": None}
    expected = {"name": name, "version": version, "sha256": digest}
    assert expected_checks._phase_evidence_ref(raw, "invalid") == expected
    assert local_actions_handoff._evidence_ref(raw, "invalid") == expected
    assert required_assessment_check._evidence_ref(raw, "invalid") == expected
    assert required_assessment_publish._evidence_ref(raw, "invalid") == expected


@pytest.mark.parametrize("value", [True, False, 1.0, 2.0])
def test_versions_cannot_alias_integers_in_actual_readers(value):
    raw = {"name": "test", "version": value, "sha256": "f" * 64}
    with pytest.raises(admission.AdmissionError, match="invalid"):
        admission._evidence_ref(raw, "invalid")
    with pytest.raises(reconciliation.ReconciliationError, match="invalid"):
        reconciliation._evidence_ref(raw, "invalid")
    with pytest.raises(
        check_contract.CheckContractError, match="result_check_version_mismatch"
    ):
        check_contract._registered_definition("eci/hygiene/whitespace", value)


@pytest.mark.parametrize("raw", [b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":Infinity}'])
def test_verify_report_and_hooks_reject_duplicate_or_nonfinite_json(tmp_path, raw):
    report_path = tmp_path / "report.json"
    report_path.write_bytes(raw)
    loaded = verify_report._load_bounded_json(report_path)
    assert loaded["status"] == "invalid"

    digest = hashlib.sha256(raw).hexdigest()
    event_path = tmp_path / f"{digest}.json"
    event_path.write_bytes(raw)
    with pytest.raises(hooks.HookEventError, match="event_payload_invalid"):
        hooks.load_event(event_path)


def test_r4_versioned_schema_registry_reuses_compiled_validators_and_local_refs():
    """R4: Versioned schemas compile/reuse validators with controlled local URN $ref only."""
    reg = wire.default_schema_registry()
    v1_a = reg.validator_for("declared_config.hygiene", 1)
    v1_b = reg.validator_for("declared_config.hygiene", 1)
    assert v1_a is v1_b
    assert (
        reg.schema_id("declared_config.hygiene", 1)
        == "urn:engineering-ci:schema:declared_config.hygiene:v1"
    )

    custom = wire.SchemaRegistry(
        resources_by_uri={
            "urn:test:common:v1": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "$id": "urn:test:common:v1",
                "$defs": {
                    "token": {"type": "string", "minLength": 1},
                },
            }
        },
        schemas={
            ("demo", 1): {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "$id": "urn:test:demo:v1",
                "type": "object",
                "required": ["kind", "schema_version", "value"],
                "additionalProperties": False,
                "properties": {
                    "kind": {"const": "demo"},
                    "schema_version": {"type": "integer", "const": 1},
                    "value": {"$ref": "urn:test:common:v1#/$defs/token"},
                    "count": {"type": "integer", "minimum": 0},
                },
            },
            ("demo", 2): {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "$id": "urn:test:demo:v2",
                "type": "object",
                "required": ["kind", "schema_version", "value", "v2_flag"],
                "additionalProperties": False,
                "properties": {
                    "kind": {"const": "demo"},
                    "schema_version": {"type": "integer", "const": 2},
                    "value": {"$ref": "urn:test:common:v1#/$defs/token"},
                    "v2_flag": {"type": "boolean"},
                },
            },
        },
    )

    raw_v1 = b'{"kind":"demo","schema_version":1,"value":"ok","count":3}'
    dec_v1 = wire.decode_document(
        raw_v1, "demo", 1, max_bytes=len(raw_v1), registry=custom
    )
    assert dec_v1.raw_sha256 == hashlib.sha256(raw_v1).hexdigest()
    assert dec_v1.schema_id == "urn:test:demo:v1"
    assert dec_v1.schema_version == 1

    raw_v2 = b'{"kind":"demo","schema_version":2,"value":"ok","v2_flag":true}'
    dec_v2 = wire.decode_document(
        raw_v2, "demo", max_bytes=len(raw_v2), registry=custom
    )
    assert dec_v2.schema_id == "urn:test:demo:v2"
    assert dec_v2.schema_version == 2

    # Strict Python int check rejects float (1.0) and bool (True) even inside JSON Schema integer fields.
    for bad_int in (
        b'{"kind":"demo","schema_version":1,"value":"ok","count":1.0}',
        b'{"kind":"demo","schema_version":1,"value":"ok","count":true}',
    ):
        with pytest.raises(wire.WireError, match="document_shape_invalid"):
            wire.decode_document(
                bad_int, "demo", 1, max_bytes=len(bad_int), registry=custom
            )

    # Distinct unknown kind / unsupported version / invalid shape error codes.
    with pytest.raises(wire.WireError, match="document_kind_unknown"):
        wire.decode_document(
            b'{"kind":"unregistered","schema_version":1}',
            "unregistered",
            1,
            max_bytes=1024,
            registry=custom,
        )
    with pytest.raises(wire.WireError, match="document_version_unsupported"):
        wire.decode_document(
            b'{"kind":"demo","schema_version":3,"value":"ok"}',
            "demo",
            max_bytes=1024,
            registry=custom,
        )
    with pytest.raises(wire.WireError, match="document_shape_invalid"):
        wire.decode_document(
            b'{"kind":"demo","schema_version":1,"value":"","extra":1}',
            "demo",
            1,
            max_bytes=1024,
            registry=custom,
        )


@pytest.mark.parametrize(
    "bad_ref",
    [
        "https://example.invalid/schema.json",
        "http://127.0.0.1/schema.json",
        "file:///etc/passwd",
        "../common.v1.schema.json",
        "urn:test:unregistered:v1#/$defs/missing",
    ],
)
def test_r4_external_or_unregistered_schema_refs_are_refused(bad_ref):
    """R4: Controlled local URN registry never resolves external, relative, or unregistered $ref."""
    with pytest.raises(wire.WireError, match="document_schema_ref_disallowed"):
        wire.SchemaRegistry(
            schemas={
                ("blocked", 1): {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "$id": "urn:test:blocked:v1",
                    "$ref": bad_ref,
                }
            }
        )
