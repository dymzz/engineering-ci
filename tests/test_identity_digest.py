import hashlib
import json

import pytest
from hypothesis import given
from hypothesis import strategies as st

from engineering_ci.identity.digest import (
    DigestDomain,
    canonical_digest,
    document_digest,
)


@given(
    st.dictionaries(
        st.text(),
        st.lists(st.one_of(st.text(), st.integers(), st.booleans(), st.none())),
    )
)
def test_legacy_digests_keep_their_exact_bytes_and_distinct_domains(value):
    reverse_order = dict(reversed(tuple(value.items())))
    registry = canonical_digest(value, DigestDomain.SEMCONV_REGISTRY, 1)
    advice = canonical_digest(reverse_order, DigestDomain.WEAVER_ADVICE, 1)
    legacy = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")

    assert registry.sha256 == advice.sha256 == hashlib.sha256(legacy).hexdigest()
    assert registry != advice
    assert document_digest(legacy) != registry


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_canonical_digest_refuses_nonfinite_values(value):
    with pytest.raises(ValueError):
        canonical_digest({"nested": [value]}, DigestDomain.WEAVER_CLOSURE, 1)


@pytest.mark.parametrize("version", [True, 1.0, 2])
def test_canonical_digest_refuses_unknown_or_inexact_versions(version):
    with pytest.raises(ValueError, match="codec"):
        canonical_digest({}, DigestDomain.SEMCONV_REGISTRY, version)
