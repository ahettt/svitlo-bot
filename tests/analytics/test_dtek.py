"""The DTEK per-house block of the admin report (v8): days and totals.

Every row here is synthetic and built by hand with the engine's key constants and the
value spaces of the history builders (Task 5's ``phase``, ``class``, ``plan_at_start``).
Times are compared in UTC; the 2026-10-25 clock change is covered.
"""

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from svitlo.analytics.dtek import (
    DTEK_HOUSE_SOURCE,
    NO_PLAN,
    OUTAGE_FIELDS,
    PLAN_STATES,
    POLL_GAUGES,
    POLL_SUMS,
    DtekCounts,
    DtekDay,
    dtek_days,
    dtek_totals,
)
from svitlo.emergency.dtek_house import MAX_SUB_TYPE_CHARS, Change, OutageClass
from svitlo.schedule.model import DayStatus, SlotState
from svitlo.storage.repo import HistoryEvent, HistoryKind, StoredEvent
from svitlo.timeutil import KYIV

FIRST, LAST = date(2026, 10, 14), date(2026, 10, 20)
D = date(2026, 10, 18)
NEXT = D + timedelta(days=1)
REF = "0123456789abcdef"


def kyiv(day: date, hour: int, minute: int = 0, *, fold: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=KYIV).replace(fold=fold)


def stored(event: HistoryEvent) -> StoredEvent:
    return StoredEvent(event, event.at)


def poll(at: datetime, source: str = DTEK_HOUSE_SOURCE, **values: Any) -> StoredEvent:
    """An hourly ``dtek_poll`` row whose window starts at `at`; every counter 0 unless
    given."""
    from svitlo.engine.dtek_history import POLL_KEYS

    payload: dict[str, Any] = dict.fromkeys(POLL_KEYS, 0)
    payload["window_end"] = (at + timedelta(hours=1)).isoformat()
    payload.update(values)
    key = f"dtekpoll:{at.astimezone(UTC).isoformat()}"
    return stored(HistoryEvent(HistoryKind.DTEK_POLL, at, source, None, None, payload, key))


def outage(
    at: datetime,
    phase: object,
    outage_class: object = "accident",
    *,
    start: datetime | str | None = None,
    plan: object = "off",
    sub_type: object = None,
    source: str = DTEK_HOUSE_SOURCE,
    **values: Any,
) -> StoredEvent:
    """A ``dtek_outage`` row seen at `at`; the record started at `start` (default `at`)."""
    from svitlo.engine.dtek_history import OUTAGE_KEYS

    begun = start if start is not None else at
    payload: dict[str, Any] = dict.fromkeys(OUTAGE_KEYS)
    payload.update(
        {
            "phase": phase,
            "class": outage_class,
            "type": "2",
            "start": begun.isoformat() if isinstance(begun, datetime) else begun,
            "groups": ["57.1"],
            "plan_at_start": plan,
            "street_houses": 7,
            "street_houses_with_record": 1,
            "sub_type_raw": sub_type,
        }
    )
    payload.update(values)
    event = HistoryEvent(HistoryKind.DTEK_OUTAGE, at, source, "57.1", REF, payload)
    return stored(event)


def coverage(at: datetime) -> StoredEvent:
    payload = {"houses_by_group": {"57.1": 2}, "houses": 2, "streets": 1, "unmatched": 0}
    key = f"dtekcov:{at.astimezone(KYIV).date().isoformat()}"
    event = HistoryEvent(HistoryKind.DTEK_COVERAGE, at, DTEK_HOUSE_SOURCE, None, None, payload, key)
    return stored(event)


def days(events: list[StoredEvent], outages=(), *, first=FIRST, last=LAST) -> dict[date, DtekDay]:
    return dtek_days(events, list(outages), first=first, last=last)


def totals(events: list[StoredEvent], outages=(), *, first=FIRST, last=LAST):
    return dtek_totals(events, list(outages), first=first, last=last)


# --- the contract with the engine ------------------------------------------------------


def test_the_source_and_every_key_read_match_the_engine() -> None:
    from svitlo.engine import jobs
    from svitlo.engine.dtek_history import OUTAGE_KEYS, POLL_KEYS, SOURCE

    assert DTEK_HOUSE_SOURCE == SOURCE == jobs.DTEK_HOUSE_SOURCE
    assert set(POLL_SUMS) | set(POLL_GAUGES) <= set(POLL_KEYS)
    assert not set(POLL_SUMS) & set(POLL_GAUGES)
    assert set(OUTAGE_FIELDS) <= set(OUTAGE_KEYS)


def test_the_hot_and_on_demand_asks_are_summed() -> None:
    assert {"hot", "on_demand"} <= set(POLL_SUMS)


def test_the_plan_states_are_the_slot_states_and_the_emergency_day() -> None:
    assert PLAN_STATES == ("on", "off", "possible", "unknown", "emergency")
    assert {*PLAN_STATES} == {*(s.value for s in SlotState), DayStatus.EMERGENCY.value}
    assert NO_PLAN not in PLAN_STATES


# --- dtek_poll: sums and gauges ----------------------------------------------------------


def test_poll_rows_sum_per_day_and_the_gauges_come_from_the_days_last_row() -> None:
    later = poll(
        kyiv(D, 11),
        requests=9,
        stub=1,
        forbidden=1,
        bad_request=1,
        unknown_street=2,
        failed=1,
        discarded=3,
        unreadable=1,
        hot=4,
        on_demand=2,
        houses=5,
        unmatched=2,
        ambiguous_houses=1,
        never_seen=1,
        group_mismatch=1,
    )
    earlier = poll(kyiv(D, 10), requests=6, stub=2, houses=4, unmatched=9, ok=4, hot=1)
    nxt = poll(kyiv(NEXT, 10), requests=4, houses=6)

    found = days([later, earlier, nxt])  # the later window was written first

    assert found[D].counts == DtekCounts(
        requests=15,
        stub=3,
        forbidden=1,
        bad_request=1,
        unknown_street=2,
        failed=1,
        discarded=3,
        unreadable=1,
        hot=5,
        on_demand=2,
        houses=5,
        unmatched=2,
        ambiguous_houses=1,
        never_seen=1,
        group_mismatch=1,
    )
    assert found[D].rows == 2
    assert (found[NEXT].counts.requests, found[NEXT].counts.houses) == (4, 6)


def test_a_day_without_a_poll_row_has_no_gauges() -> None:
    found = days([outage(kyiv(D, 10), Change.OPEN), coverage(kyiv(D, 10))])

    counts = found[D].counts
    assert (counts.houses, counts.unmatched, counts.ambiguous_houses) == (None, None, None)
    assert (counts.never_seen, counts.group_mismatch) == (None, None)
    assert found[D].rows == 2 and not found[D].empty


# --- dtek_outage: phases, classes, the plan, sub_types --------------------------------


def outage_rows() -> list[StoredEvent]:
    other = "Позапланові   роботи"
    return [
        outage(kyiv(D, 9), Change.OPEN, plan="off"),
        outage(kyiv(D, 9, 30), Change.CHANGED),
        outage(kyiv(D, 10), Change.OPEN, "other", plan="on", sub_type=other),
        outage(kyiv(D, 11), Change.EXPIRED, "other", sub_type=" ".join(other.split())),
        outage(kyiv(D, 11, 5), Change.REOPENED, "other", sub_type=other),
        outage(kyiv(D, 12), Change.CLOSED),
        outage(kyiv(D, 13), Change.OPEN, "planned", plan=None),  # no YASNO version: none
        outage(kyiv(D, 14), Change.OPEN, "stabilization", plan="emergency"),
        outage(kyiv(NEXT, 9), Change.OPEN, "other", plan="possible", sub_type="Нове"),
    ]


def test_phases_are_counted_per_day() -> None:
    found = days(outage_rows())

    counts = found[D].counts
    phases = (counts.opened, counts.changed, counts.expired, counts.reopened, counts.closed)
    assert phases == (4, 1, 1, 1, 1)
    assert found[NEXT].counts.opened == 1


def test_the_totals_count_opened_records_by_class_and_plan_and_list_sub_types() -> None:
    found = totals(outage_rows())

    assert found is not None
    assert dict(found.by_class) == {
        OutageClass.ACCIDENT: 1,
        OutageClass.PLANNED: 1,
        OutageClass.EMERGENCY_CITY: 0,
        OutageClass.STABILIZATION: 1,
        OutageClass.OTHER: 2,
    }
    assert [c for c, _ in found.by_class] == list(OutageClass)
    assert found.by_plan == (
        ("on", 1),
        ("off", 1),
        ("possible", 1),
        ("unknown", 0),
        ("emergency", 1),
        (NO_PLAN, 1),
    )
    counts = found.counts
    assert (counts.opened, counts.changed, counts.expired, counts.reopened, counts.closed) == (
        5,
        1,
        1,
        1,
        1,
    )
    # Distinct, whitespace collapsed, in the order first seen; only class other keeps one.
    assert found.sub_types == ("Позапланові роботи", "Нове")


def test_a_sub_type_is_cut_and_only_class_other_counts() -> None:
    long_text = "Щ" * 200
    rows = [
        outage(kyiv(D, 9), Change.OPEN, "other", sub_type=long_text),
        outage(kyiv(D, 10), Change.OPEN, "accident", sub_type="Аварійні ремонтні роботи"),
        outage(kyiv(D, 11), Change.OPEN, "other", sub_type="   "),
    ]

    found = totals(rows)

    assert found is not None
    assert found.sub_types == ("Щ" * MAX_SUB_TYPE_CHARS,)


# --- the emergency marker ----------------------------------------------------------------


def test_marker_times_are_the_distinct_starts_of_seen_emergency_city_records() -> None:
    start = kyiv(D, 13, 40)
    rows = [
        outage(kyiv(D, 14, 2), Change.OPEN, "emergency_city", start=start),  # one house
        outage(kyiv(D, 14, 6), Change.OPEN, "emergency_city", start=start),  # another
        outage(kyiv(D, 15), Change.CHANGED, "emergency_city", start=kyiv(D, 14, 50)),
        outage(kyiv(D, 16), Change.EXPIRED, "emergency_city", start=kyiv(D, 11)),  # not seen
        outage(kyiv(D, 17), Change.OPEN, "emergency_city", start="garbage"),  # its row's time
        outage(kyiv(D, 18), Change.OPEN, "accident", start=kyiv(D, 9)),
    ]

    found = days(rows)

    assert found[D].markers == (start, kyiv(D, 14, 50), kyiv(D, 17))


def test_a_record_seen_today_that_began_yesterday_keeps_its_start() -> None:
    begun = kyiv(D, 23, 50)

    found = days([outage(kyiv(NEXT, 0, 10), Change.REOPENED, "emergency_city", start=begun)])

    assert found[NEXT].markers == (begun,)
    assert D not in found  # the row's day is the day it was seen


# --- the source's outages ----------------------------------------------------------------


def test_outages_are_counted_under_their_start_day_with_the_longest() -> None:
    spans = [
        (kyiv(D, 10), kyiv(D, 10, 45)),
        (kyiv(D, 20), kyiv(NEXT, 1)),  # 5 h, listed under the day it began
        (kyiv(FIRST - timedelta(days=1), 23), kyiv(FIRST, 0, 30)),  # before the window
        (kyiv(NEXT, 5), kyiv(NEXT, 4)),  # an end before its start counts 0
    ]

    found = days([], spans)
    found_totals = totals([], spans)

    assert (found[D].counts.outages, found[D].counts.longest) == (2, timedelta(hours=5))
    assert (found[FIRST].counts.outages, found[FIRST].counts.longest) == (
        1,
        timedelta(minutes=90),
    )
    assert (found[NEXT].counts.outages, found[NEXT].counts.longest) == (1, timedelta(0))
    assert found_totals is not None
    assert (found_totals.counts.outages, found_totals.counts.longest) == (4, timedelta(hours=5))
    assert not found[D].empty and found[D].rows == 0


def test_without_outages_the_longest_is_none() -> None:
    found = days([poll(kyiv(D, 10))])

    assert (found[D].counts.outages, found[D].counts.longest) == (0, None)


# --- what is left out ----------------------------------------------------------------------


def test_other_sources_and_kinds_are_ignored() -> None:
    rows = [
        poll(kyiv(D, 10), source="zz", requests=50),
        outage(kyiv(D, 10), Change.OPEN, source="zz"),
        stored(HistoryEvent(HistoryKind.SOURCE_DOWN, kyiv(D, 11), DTEK_HOUSE_SOURCE)),
        stored(HistoryEvent(HistoryKind.TG_POST, kyiv(D, 12), "tg", "kyiv", "dtek_ua/1")),
        stored(HistoryEvent(HistoryKind.BOT_START, kyiv(D, 13), "bot")),
    ]

    assert days(rows) == {}
    assert totals(rows) is None


def test_rows_outside_the_window_are_left_out() -> None:
    before = poll(kyiv(FIRST - timedelta(days=1), 23), requests=7)  # the day before `first`
    inside = poll(kyiv(D, 10), requests=3)

    found = days([before, inside])
    found_totals = totals([before, inside])

    assert min(found) == D
    assert found_totals is not None and found_totals.counts.requests == 3


def test_days_before_the_first_dtek_day_are_left_out_and_later_ones_are_empty() -> None:
    found = days([poll(kyiv(D, 10))])

    assert list(found) == [D + timedelta(days=n) for n in range((LAST - D).days + 1)]
    assert not found[D].empty
    assert found[NEXT] == DtekDay(NEXT)
    assert found[NEXT].empty and found[LAST].empty


def test_a_window_without_dtek_rows_has_neither_days_nor_totals() -> None:
    assert days([]) == {}
    assert totals([]) is None


# --- malformed payloads --------------------------------------------------------------------


def test_malformed_payload_values_count_zero_and_never_raise() -> None:
    bad_poll = poll(
        kyiv(D, 10),
        requests="5",
        stub=True,
        forbidden=None,
        failed=-1,
        discarded=2.5,
        unreadable=[1],
        houses="x",
        unmatched=False,
        never_seen=-3,
    )
    bad_poll_payload = poll(kyiv(D, 11))
    broken = HistoryEvent(HistoryKind.DTEK_POLL, kyiv(D, 11), DTEK_HOUSE_SOURCE, payload={})
    bad_outages = [
        outage(kyiv(D, 12), 5, None, plan=["on"], sub_type=7),
        outage(kyiv(D, 13), "zz", "other", sub_type="Нове"),
        outage(kyiv(D, 14), Change.OPEN, "zz", plan="zz", start="2026-10-18"),
        outage(kyiv(D, 15), Change.OPEN, "other", plan=True, sub_type={"x": 1}),
    ]
    events = [bad_poll, bad_poll_payload, stored(broken), *bad_outages]

    found = days(events)
    found_totals = totals(events)

    counts = found[D].counts
    assert (counts.requests, counts.stub, counts.forbidden, counts.failed) == (0, 0, 0, 0)
    assert (counts.discarded, counts.unreadable) == (0, 0)
    assert counts.houses is None  # the last row is the empty one at 11:00
    assert counts.opened == 2  # the rows with a known phase
    assert found[D].rows == 7
    assert found_totals is not None
    assert dict(found_totals.by_class)[OutageClass.OTHER] == 1  # «zz» is no class
    assert dict(found_totals.by_plan) == {**dict.fromkeys((*PLAN_STATES, NO_PLAN), 0)}
    assert found_totals.sub_types == ()  # a row with phase «zz» is skipped


def test_a_malformed_gauge_reads_as_none() -> None:
    found = days([poll(kyiv(D, 10), houses="x", unmatched=False, never_seen=-3)])

    counts = found[D].counts
    assert (counts.houses, counts.unmatched, counts.never_seen) == (None, None, None)
    assert counts.ambiguous_houses == 0


# --- days and the clock --------------------------------------------------------------------


def test_rows_belong_to_the_kyiv_day_of_their_time_around_midnight() -> None:
    late = poll(kyiv(D, 23, 0), requests=1)  # 20:00 UTC
    midnight = poll(kyiv(NEXT, 0, 0), requests=2)  # 21:00 UTC the day before
    in_utc = poll(datetime(2026, 10, 18, 21, 30, tzinfo=UTC), requests=4)  # 00:30 Kyiv

    found = days([late, midnight, in_utc])

    assert found[D].counts.requests == 1
    assert found[NEXT].counts.requests == 6


def test_the_repeated_hour_of_2026_10_25_is_compared_in_utc() -> None:
    dst = date(2026, 10, 25)
    second = poll(kyiv(dst, 3, 30, fold=1), requests=2, houses=8)  # 01:30 UTC
    first = poll(kyiv(dst, 3, 30, fold=0), requests=1, houses=7)  # 00:30 UTC
    before = poll(kyiv(dst, 2, 30), requests=4, houses=6)  # 23:30 UTC on 10-24

    found = days([second, first, before], first=dst, last=dst)

    assert found[dst].counts.requests == 7
    assert found[dst].counts.houses == 8  # the later window in real time


# --- totals ----------------------------------------------------------------------------------


def test_the_totals_cover_every_day_of_the_window_today_included() -> None:
    rows = [
        poll(kyiv(D, 10), requests=100, stub=1, forbidden=0, houses=4, never_seen=2),
        poll(kyiv(LAST, 12), requests=150, houses=5, unmatched=1, group_mismatch=1),
        outage(kyiv(LAST, 12, 30), Change.OPEN),
    ]

    found = totals(rows)

    assert found is not None
    counts = found.counts
    assert (counts.requests, counts.stub, counts.opened) == (250, 1, 1)
    assert counts.stub_share == 0.4
    gauges = (counts.houses, counts.unmatched, counts.never_seen, counts.group_mismatch)
    assert gauges == (5, 1, 0, 1)  # the window's last row


def test_the_stub_share_is_none_without_requests() -> None:
    assert DtekCounts().stub_share is None
    assert DtekCounts(requests=3, stub=1).stub_share == 100 / 3
