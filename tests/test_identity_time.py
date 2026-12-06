from datetime import UTC, datetime, timedelta

import pytest

from engineering_ci import cicd_telemetry, github_receiver
from engineering_ci.identity.time import evaluate_time_window, parse_instant


@pytest.mark.parametrize(
    "value",
    [
        "2020-01-01T00:00:00.123456789Z",
        "2020-01-01T08:00:00.123456789+08:00",
        "20200101T000000.123456789+0000",
    ],
)
def test_existing_native_time_consumers_preserve_nanosecond_precision(value):
    expected_ns = 1_577_836_800_123_456_789
    instant = parse_instant(value)

    assert instant.unix_ns == expected_ns
    assert instant.utc == datetime(2020, 1, 1, 0, 0, 0, 123456, tzinfo=UTC)
    assert instant.fractional_digits == 9
    assert github_receiver._parse_timestamp_ns(value, "time_invalid") == expected_ns
    assert cicd_telemetry.parse_time_ns(value) == expected_ns


def test_only_the_legacy_telemetry_reader_assigns_utc_to_naive_text():
    value = "2020-01-01T00:00:00.000000001"
    with pytest.raises(ValueError, match="timezone"):
        parse_instant(value)
    assert cicd_telemetry.parse_time_ns(value) == 1_577_836_800_000_000_001


def test_time_window_end_obeys_the_callers_boundary():
    start = datetime(2020, 1, 1, tzinfo=UTC)
    end = start + timedelta(seconds=1)

    assert evaluate_time_window(start, start, end, include_end=False) == "within"
    assert evaluate_time_window(end, start, end, include_end=True) == "within"
    assert evaluate_time_window(end, start, end, include_end=False) == "after"
