from datetime import UTC, date, datetime, timedelta

import pytest

from svitlo.timeutil import (
    KYIV,
    SLOT_MINUTES,
    SLOTS_PER_DAY,
    elapsed,
    now_kyiv,
    slot_bounds,
    slot_index,
    slot_start_dt,
)


@pytest.mark.parametrize(
    ("minute", "index", "bounds"),
    [(0, 0, (0, 30)), (750, 25, (750, 780)), (1439, 47, (1410, 1440))],
)
def test_slot_index_and_bounds_round_trip(minute: int, index: int, bounds: tuple[int, int]) -> None:
    i = slot_index(minute)
    assert i == index
    start, end = slot_bounds(i)
    assert (start, end) == bounds
    assert start <= minute < end
    assert slot_index(start) == i


def test_constants() -> None:
    assert SLOT_MINUTES == 30
    assert SLOTS_PER_DAY == 48


@pytest.mark.parametrize("minute", [-1, 1440])
def test_slot_index_out_of_range(minute: int) -> None:
    with pytest.raises(ValueError):
        slot_index(minute)


@pytest.mark.parametrize("i", [-1, 48])
def test_slot_bounds_out_of_range(i: int) -> None:
    with pytest.raises(ValueError):
        slot_bounds(i)


def test_now_kyiv_is_aware_kyiv() -> None:
    now = now_kyiv()
    assert now.tzinfo is KYIV
    assert now.utcoffset() is not None


def test_slot_start_dt_regular_day() -> None:
    dt = slot_start_dt(date(2026, 10, 13), 25)
    assert dt == datetime(2026, 10, 13, 12, 30, tzinfo=KYIV)
    assert dt.utcoffset() == timedelta(hours=3)


def test_slot_start_dt_dst_end_day_uses_fold_0() -> None:
    # 2026-10-25: clocks go 04:00 EEST -> 03:00 EET, so 03:00-03:59 happens twice.
    dt = slot_start_dt(date(2026, 10, 25), 6)  # 03:00
    assert dt.fold == 0
    assert dt.utcoffset() == timedelta(hours=3)  # first (summer-time) occurrence
    assert slot_start_dt(date(2026, 10, 25), 47).utcoffset() == timedelta(hours=2)


def test_elapsed_is_real_time_across_the_repeated_dst_hour() -> None:
    first = datetime(2026, 10, 25, 0, 58, tzinfo=UTC).astimezone(KYIV)  # 03:58 EEST
    second = datetime(2026, 10, 25, 1, 0, tzinfo=UTC).astimezone(KYIV)  # 03:00 EET
    assert second - first == timedelta(minutes=-58)  # same tzinfo: wall-clock arithmetic
    assert elapsed(first, second) == timedelta(minutes=2)
    assert elapsed(second, first) == timedelta(minutes=-2)
