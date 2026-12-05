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
