"""Kyiv wall-clock time and half-hour schedule slots.

A schedule day is 48 wall-clock slots of 30 minutes, keyed by the Kyiv local date.
"""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")
SLOT_MINUTES = 30
MINUTES_PER_DAY = 24 * 60
SLOTS_PER_DAY = MINUTES_PER_DAY // SLOT_MINUTES


def now_kyiv() -> datetime:
    """Current time as an aware datetime in Europe/Kyiv."""
    return datetime.now(KYIV)


def elapsed(start: datetime, end: datetime) -> timedelta:
    """Real time from `start` to `end` (both aware).

    Subtracting two Kyiv datetimes directly gives wall-clock time, which is an hour off
    across a DST change: Python ignores the offsets when both share one tzinfo.
    """
    return end.astimezone(UTC) - start.astimezone(UTC)


def slot_index(minute: int) -> int:
    """Slot index (0..47) containing the given minute of the day (0..1439)."""
    if not 0 <= minute < MINUTES_PER_DAY:
        raise ValueError(f"minute out of range: {minute}")
    return minute // SLOT_MINUTES


def slot_bounds(i: int) -> tuple[int, int]:
    """Start and end minute of slot `i`; the end is exclusive (up to 1440)."""
    if not 0 <= i < SLOTS_PER_DAY:
        raise ValueError(f"slot index out of range: {i}")
    start = i * SLOT_MINUTES
    return start, start + SLOT_MINUTES


def slot_start_dt(day: date, i: int) -> datetime:
    """Aware Kyiv datetime at which slot `i` of `day` starts.

    Ambiguous wall-clock times (the repeated hour when DST ends) resolve to the
    first occurrence (`fold=0`).
    """
    start, _ = slot_bounds(i)
    hour, minute = divmod(start, 60)
    return datetime.combine(day, time(hour, minute), tzinfo=KYIV).replace(fold=0)
