"""History rows of the silent DTEK per-house collection (`engine.dtek_history`): the keyed
house ref, the outage and coverage builders and the plan at a record's start.

Pure: no DB, no clock, no network. Times across the DST change of 2026-10-25 are built
with an explicit fold or in UTC.
"""

import hashlib
import hmac
import re
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from svitlo.emergency.dtek_house import Change, DtekRecord, OutageClass, Transition
from svitlo.engine import jobs
from svitlo.engine.dtek_history import (
    COVERAGE_KEYS,
    OUTAGE_KEYS,
    SOURCE,
    coverage_event,
    house_ref,
    outage_event,
    plan_at,
)
from svitlo.geo.dtek_address import AddressMap, StreetMatch, TrackedHouse
from svitlo.geo.normalize import house_key
from svitlo.schedule.model import DayStatus, ScheduleDay, SlotState
from svitlo.storage.repo import HistoryEvent, HistoryKind, ScheduleVersion
from svitlo.timeutil import KYIV, SLOTS_PER_DAY

KEY = b"zq-history-ref-key"
STREET = "вул.  Погребський шлях"  # DTEK's own label, two spaces kept
HOUSE = TrackedHouse(STREET, house_key("21А"), "37.1", "21А")
REF = house_ref(KEY, HOUSE)
DAY = date(2026, 10, 20)
SEEN = datetime(2026, 10, 20, 14, 12, 22, tzinfo=KYIV)  # the poll that saw the change
START = datetime(2026, 10, 20, 10, 46, tzinfo=KYIV)  # slot 21, 10:30-11:00
END = datetime(2026, 10, 20, 14, 46, tzinfo=KYIV)
ACCIDENT = DtekRecord(START, END, "2", OutageClass.ACCIDENT)
STAMP = "14:09 20.10.2026"
START_ISO = "2026-10-20T10:46:00+03:00"
END_ISO = "2026-10-20T14:46:00+03:00"


def kyiv(hour: int, minute: int = 0, *, day: date = DAY, fold: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=KYIV, fold=fold)


def outage(
    change: Change,
    record: DtekRecord = ACCIDENT,
    *,
    end_prev: datetime | None = None,
    groups: tuple[str, ...] = ("37.1",),
    stamp: str | None = STAMP,
    plan: str | None = "off",
) -> HistoryEvent:
    return outage_event(
        Transition(change, record, SEEN, end_prev, groups),
        HOUSE,
        REF,
        street_houses=7,
        street_houses_with_record=1,
        stamp=stamp,
        plan_at_start=plan,
    )


def version(
    seen_at: datetime,
    *,
    off: range | tuple[int, ...] = (),
    possible: range | tuple[int, ...] = (),
    status: DayStatus = DayStatus.SCHEDULE_APPLIES,
    day: date = DAY,
) -> ScheduleVersion:
    """A YASNO version of group 37.1: power on but for the `off` and `possible` slots."""
    slots = tuple(
        SlotState.OFF if i in off else SlotState.POSSIBLE if i in possible else SlotState.ON
        for i in range(SLOTS_PER_DAY)
    )
    if status is DayStatus.EMERGENCY:
        slots = (SlotState.UNKNOWN,) * SLOTS_PER_DAY
    return ScheduleVersion(
        ScheduleDay("37.1", day, status, slots, "yasno"), "h", seen_at, None, "live"
    )


def test_the_source_is_the_poll_jobs_source() -> None:
    assert SOURCE == jobs.DTEK_HOUSE_SOURCE


# --- house_ref ----------------------------------------------------------------------------


def test_a_house_ref_is_16_hex_characters_stable_for_one_key_and_house() -> None:
    assert re.fullmatch(r"[0-9a-f]{16}", REF)
    assert house_ref(KEY, HOUSE) == REF  # the same after a restart with the same key
    assert house_ref(KEY, TrackedHouse(STREET, house_key("21/А"), "37.1", "21/А")) == REF
    assert house_ref(KEY, replace(HOUSE, label="21 а")) == REF  # the label takes no part


def test_another_key_group_or_street_gives_another_ref() -> None:
    assert house_ref(b"zq-another-key", HOUSE) != REF
    assert house_ref(KEY, replace(HOUSE, group_key="45.1")) != REF
    assert house_ref(KEY, replace(HOUSE, street="вул. Погребський шлях")) != REF  # one space
    assert house_ref(KEY, replace(HOUSE, house_key=house_key("21Б"))) != REF


def test_a_house_ref_is_keyed_never_a_plain_hash_of_the_labels() -> None:
    text = f"dtek|{STREET}|{HOUSE.house_key}|{HOUSE.group_key}".encode()

    assert REF == hmac.new(KEY, text, hashlib.sha256).hexdigest()[:16]
    assert REF != hashlib.sha256(text).hexdigest()[:16]
    assert REF != hashlib.sha256(f"{STREET}|{HOUSE.label}".encode()).hexdigest()[:16]


# --- outage_event -------------------------------------------------------------------------


def test_the_row_of_an_opened_record() -> None:
    row = outage(Change.OPEN)

    assert (row.kind, row.source, row.scope, row.ref, row.at) == (
        HistoryKind.DTEK_OUTAGE,
        "dtek_house",
        "37.1",  # the tracked house's YASNO group
        REF,
        SEEN,  # the poll that saw it, so the lag after the start stays measurable
    )
    assert row.payload == {
        "phase": "open",
        "class": "accident",
        "type": "2",
        "start": START_ISO,
        "end_est": END_ISO,
        "end_prev": None,
        "groups": ["37.1"],
        "plan_at_start": "off",
        "street_houses": 7,
        "street_houses_with_record": 1,
        "dtek_updated_at": "2026-10-20T14:09:00+03:00",
        "sub_type_raw": None,
    }
    assert row.key == f"dtek:{REF}:{START_ISO}:open"


@pytest.mark.parametrize("change", list(Change))
def test_every_phase_carries_exactly_the_outage_keys(change: Change) -> None:
    row = outage(change, end_prev=END)

    assert tuple(row.payload) == OUTAGE_KEYS  # the contract with the /report reader
    assert row.payload["phase"] == change.value


def test_the_key_of_each_phase() -> None:
    assert outage(Change.OPEN).key == f"dtek:{REF}:{START_ISO}:open"
    assert outage(Change.CLOSED).key == f"dtek:{REF}:{START_ISO}:closed"
    assert outage(Change.EXPIRED).key == f"dtek:{REF}:{START_ISO}:expired:{END_ISO}"
    assert outage(Change.REOPENED).key == f"dtek:{REF}:{START_ISO}:reopened:{END_ISO}"
    assert outage(Change.CHANGED).key == f"dtek:{REF}:{START_ISO}:changed:{END_ISO}:accident"
    no_eta = replace(ACCIDENT, end_est=None)
    assert outage(Change.EXPIRED, no_eta).key == f"dtek:{REF}:{START_ISO}:expired:"
    assert outage(Change.CHANGED, no_eta).key == f"dtek:{REF}:{START_ISO}:changed::accident"


def test_a_class_change_with_the_same_eta_gets_its_own_key() -> None:
    marker = replace(ACCIDENT, outage_class=OutageClass.EMERGENCY_CITY)

    to_marker = outage(Change.CHANGED, marker, end_prev=END)
    back = outage(Change.CHANGED, ACCIDENT, end_prev=END)

    assert to_marker.key != back.key
    assert to_marker.payload["class"] == "emergency_city"


def test_the_eta_before_a_change_the_groups_and_the_type() -> None:
    later = replace(ACCIDENT, end_est=kyiv(18, 35))

    row = outage(Change.REOPENED, later, end_prev=END, groups=("44.1", "11.1"))

    assert (row.payload["end_est"], row.payload["end_prev"]) == (
        "2026-10-20T18:35:00+03:00",
        END_ISO,
    )
    assert row.payload["groups"] == ["11.1", "44.1"]  # sorted
    assert outage(Change.OPEN, replace(ACCIDENT, type="1")).payload["type"] == "1"
    assert outage(Change.OPEN, replace(ACCIDENT, type="")).payload["type"] is None
    assert outage(Change.OPEN, groups=()).payload["groups"] == []


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        (STAMP, "2026-10-20T14:09:00+03:00"),
        ("03:30 25.10.2026", "2026-10-25T03:30:00+03:00"),  # the first 03:30 (fold 0)
        (None, None),
        ("2026-10-20 14:09", None),
    ],
)
def test_dtek_updated_at_is_dteks_stamp_parsed(stamp: str | None, expected: str | None) -> None:
    assert outage(Change.OPEN, stamp=stamp).payload["dtek_updated_at"] == expected


def test_times_keep_the_kyiv_offset_across_the_dst_change() -> None:
    winter = DtekRecord(
        datetime(2026, 10, 25, 1, 30, tzinfo=UTC).astimezone(KYIV),  # 03:30 EET (fold 1)
        datetime(2026, 10, 25, 9, 0, tzinfo=KYIV),
        "2",
        OutageClass.ACCIDENT,
    )

    row = outage(Change.OPEN, winter)

    assert (row.payload["start"], row.payload["end_est"]) == (
        "2026-10-25T03:30:00+02:00",
        "2026-10-25T09:00:00+02:00",
    )
    assert row.key == f"dtek:{REF}:2026-10-25T03:30:00+02:00:open"


def test_sub_type_raw_only_for_class_other_collapsed_and_cut_to_80() -> None:
    long = "Зq  нова " + "категорія " * 20  # 200+ characters with a double space
    other = replace(ACCIDENT, outage_class=OutageClass.OTHER, sub_type_raw=long)

    raw = outage(Change.OPEN, other).payload["sub_type_raw"]

    assert raw == " ".join(long.split())[:80]
    assert len(raw) == 80
    assert outage(Change.OPEN).payload["sub_type_raw"] is None
    stray = replace(ACCIDENT, sub_type_raw="Аварійні ремонтні роботи")  # not class other
    assert outage(Change.OPEN, stray).payload["sub_type_raw"] is None
    assert outage(Change.OPEN, replace(other, sub_type_raw=None)).payload["sub_type_raw"] is None


# --- plan_at ------------------------------------------------------------------------------


def test_the_plan_is_the_version_seen_last_before_the_start() -> None:
    off_then_on = [version(kyiv(9), off=range(20, 24)), version(kyiv(10))]
    on_then_off = [version(kyiv(9)), version(kyiv(10), off=range(20, 24))]

    assert plan_at(off_then_on, START) == "on"
    assert plan_at(on_then_off, START) == "off"
    assert plan_at([version(kyiv(10), possible=(21,))], START) == "possible"
    assert plan_at([version(START, off=(21,))], START) == "off"  # seen at the start itself


def test_a_version_seen_after_the_start_is_ignored() -> None:
    versions = [version(kyiv(9)), version(kyiv(10, 47), off=range(20, 24))]

    assert plan_at(versions, START) == "on"  # the rewrite a minute later never counts
    assert plan_at([version(kyiv(10, 47), off=range(20, 24))], START) is None


def test_an_emergency_day_and_no_version() -> None:
    assert plan_at([version(kyiv(9), status=DayStatus.EMERGENCY)], START) == "emergency"
    assert plan_at([], START) is None
    assert plan_at([version(kyiv(9), off=(21,), day=date(2026, 10, 21))], START) is None


@pytest.mark.parametrize(("fold", "expected"), [(0, "off"), (1, "on")])
def test_the_plan_is_found_in_real_time_across_the_repeated_hour(fold: int, expected: str) -> None:
    dst = date(2026, 10, 25)
    early = version(kyiv(3, 20, day=dst), off=(7,), day=dst)  # 00:20 UTC: 03:30 off
    late = version(kyiv(3, 45, day=dst), day=dst)  # 00:45 UTC, after the wall clock's 03:30

    start = kyiv(3, 30, day=dst, fold=fold)  # 00:30 UTC, or 01:30 UTC an hour later

    assert plan_at([early, late], start) == expected


# --- coverage_event -----------------------------------------------------------------------


def test_the_coverage_row_counts_the_tracked_houses_per_group() -> None:
    houses = {
        HOUSE: (1, 2),  # two chats in one building
        TrackedHouse(STREET, house_key("3"), "37.1", "3"): (3,),
        TrackedHouse("вул. Хрещатик", house_key("1"), "57.1", "1"): (4,),
    }
    address_map = AddressMap(houses, {StreetMatch.AMBIGUOUS: 1, StreetMatch.UNMATCHED: 2})
    night = datetime(2026, 10, 20, 23, 30, tzinfo=UTC)  # 02:30 on the 21st in Kyiv

    row = coverage_event(address_map, night)

    assert (row.kind, row.source, row.scope, row.ref, row.at) == (
        HistoryKind.DTEK_COVERAGE,
        "dtek_house",
        None,
        None,
        night,
    )
    assert row.key == "dtekcov:2026-10-21"  # the Kyiv date
    assert row.payload == {
        "houses_by_group": {"37.1": 2, "57.1": 1},
        "houses": 3,
        "streets": 2,
        "unmatched": 3,
    }
    assert tuple(row.payload) == COVERAGE_KEYS


def test_the_coverage_row_of_an_empty_map() -> None:
    row = coverage_event(AddressMap({}, {}), SEEN)

    assert row.payload == {"houses_by_group": {}, "houses": 0, "streets": 0, "unmatched": 0}
    assert row.key == "dtekcov:2026-10-20"
