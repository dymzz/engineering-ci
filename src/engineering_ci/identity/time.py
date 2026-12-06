"""UTC and nanosecond projections of observed time values."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Literal

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SECOND_FRACTION = re.compile(
    r"^[0-9]{4}(?:-?[0-9]{2}-?[0-9]{2}|-?W[0-9]{2}(?:-?[0-9])?)."
    r"[0-9]{2}:?[0-9]{2}:?[0-9]{2}[.,]([0-9]+)"
)


@dataclass(frozen=True, slots=True)
class TimeInstant:
    utc: datetime
    unix_ns: int
    fractional_digits: int


def parse_instant(value: str, *, assume_timezone: tzinfo | None = None) -> TimeInstant:
    """Parse an ISO timestamp, retaining native submicrosecond precision."""
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        if assume_timezone is None:
            raise ValueError("timestamp timezone is required")
        moment = moment.replace(tzinfo=assume_timezone)
    utc = moment.astimezone(UTC)
    delta = utc - _EPOCH
    unix_ns = (
        delta.days * 86_400 + delta.seconds
    ) * 1_000_000_000 + delta.microseconds * 1000
    match = _SECOND_FRACTION.match(value)
    fraction = match[1] if match else ""
    if len(fraction) > 6:
        unix_ns += int(fraction[6:9].ljust(3, "0"))
    return TimeInstant(utc, unix_ns, len(fraction))


def evaluate_time_window(
    at: datetime,
    start: datetime,
    end: datetime,
    *,
    include_end: bool,
) -> Literal["before", "within", "after"]:
    """Locate a time relative to a window with the caller's end rule."""
    if at < start:
        return "before"
    if at > end or (at == end and not include_end):
        return "after"
    return "within"
