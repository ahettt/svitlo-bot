import json
import logging
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from svitlo.schedule.model import (
    DayStatus,
    ScheduleDay,
    SlotState,
    comparable,
    day_hash,
    day_ranges,
    first_future_slot,
    from_mirror,
    from_yasno,
    future_changed,
    no_data_day,
    outage_windows,
    slot_ranges,
    without_possible,
    yasno_updated_on,
)
from svitlo.timeutil import KYIV, SLOTS_PER_DAY

FIXTURES = Path(__file__).parent.parent / "fixtures"
TODAY = date(2026, 10, 13)
TOMORROW = date(2026, 10, 14)


@pytest.fixture(scope="module")
def yasno_payload() -> dict:
    return json.loads((FIXTURES / "yasno_planned_outages.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def mirror_payload() -> dict:
    return json.loads((FIXTURES / "mirror_kyiv.json").read_text(encoding="utf-8"))


def by_key(days: list[ScheduleDay]) -> dict[tuple[str, date], ScheduleDay]:
    return {(d.group_key, d.day): d for d in days}


def make_day(slots: list[SlotState], status: DayStatus = DayStatus.SCHEDULE_APPLIES) -> ScheduleDay:
    return ScheduleDay("57.1", TODAY, status, tuple(slots), "test")


def all_on() -> list[SlotState]:
    return [SlotState.ON] * SLOTS_PER_DAY


# --- YASNO -------------------------------------------------------------------


def test_yasno_571_today_windows(yasno_payload):
    days = by_key(from_yasno(yasno_payload))
    today = days[("57.1", TODAY)]
    assert today.status is DayStatus.SCHEDULE_APPLIES
    assert today.source == "yasno"
    assert len(today.slots) == SLOTS_PER_DAY
    assert outage_windows(today) == [(540, 750)]


def test_yasno_covers_every_group_without_assuming_count(yasno_payload):
    days = from_yasno(yasno_payload)
    groups = {d.group_key for d in days}
    assert groups == set(yasno_payload)
    assert len(days) == 2 * len(groups)


def test_yasno_waiting_for_schedule_is_all_unknown(yasno_payload):
    tomorrow = by_key(from_yasno(yasno_payload))[("57.1", TOMORROW)]
    assert tomorrow.status is DayStatus.WAITING
    assert tomorrow.slots == (SlotState.UNKNOWN,) * SLOTS_PER_DAY


def _yasno_one(day: dict) -> ScheduleDay:
    (result,) = from_yasno({"9.9": {"today": day, "updatedOn": "2026-10-12T17:48:14+00:00"}})
    return result


def test_yasno_no_outages_with_empty_slots_is_all_on():
    day = _yasno_one({"slots": [], "date": "2026-10-13T00:00:00+03:00", "status": "NoOutages"})
    assert day.status is DayStatus.NO_OUTAGES
    assert day.slots == (SlotState.ON,) * SLOTS_PER_DAY
    assert day.group_key == "9.9"


def test_yasno_emergency_and_slot_types():
    day = _yasno_one(
        {
            "slots": [
                {"start": 0, "end": 60, "type": "Possible"},
                {"start": 60, "end": 90, "type": "Unknown"},
                {"start": 90, "end": 120, "type": "Definite"},
                {"start": 120, "end": 1440, "type": "NotPlanned"},
            ],
            "date": "2026-10-13T00:00:00+03:00",
            "status": "EmergencyShutdowns",
        }
    )
    assert day.status is DayStatus.EMERGENCY
    assert day.slots[:5] == (
        SlotState.POSSIBLE,
        SlotState.POSSIBLE,
        SlotState.UNKNOWN,
        SlotState.OFF,
        SlotState.ON,
    )


def test_yasno_unknown_status_and_type_are_tolerated():
    day = _yasno_one(
        {
            "slots": [{"start": 0, "end": 1440, "type": "Weird"}],
            "date": "2026-10-13T00:00:00+03:00",
            "status": "SomethingNew",
        }
    )
    assert day.status is DayStatus.UNKNOWN
    assert day.slots == (SlotState.UNKNOWN,) * SLOTS_PER_DAY


def test_yasno_slots_beyond_day_are_clipped_with_warning(caplog):
    day = _yasno_one(
        {
            "slots": [
                {"start": 0, "end": 1440, "type": "NotPlanned"},
                {"start": 1440, "end": 1500, "type": "Definite"},
            ],
            "date": "2026-10-25T00:00:00+03:00",
            "status": "ScheduleApplies",
        }
    )
    assert day.day == date(2026, 10, 25)
    assert day.slots == (SlotState.ON,) * SLOTS_PER_DAY
    assert "1440" in caplog.text


def test_yasno_days_across_the_dst_change_keep_their_own_dates(caplog):
    """Seen live on 2026-10-25: YASNO still wrote the summer offset, so tomorrow's midnight
    (2026-10-26T00:00:00+03:00) is 23:00 on 10-25 in Kyiv winter time. It is still 10-26:
    a day written as midnight is its own calendar date, whatever the offset."""
    payload = {
        "57.1": {
            "today": {"slots": [], "date": "2026-10-25T00:00:00+03:00", "status": "NoOutages"},
            "tomorrow": {
                "slots": [],
                "date": "2026-10-26T00:00:00+03:00",
                "status": "WaitingForSchedule",
            },
        }
    }
    days = {day.day: day.status for day in from_yasno(payload)}
    assert days == {
        date(2026, 10, 25): DayStatus.NO_OUTAGES,
        date(2026, 10, 26): DayStatus.WAITING,
    }
    assert "two days" not in caplog.text


def test_yasno_keeps_the_first_of_two_days_on_one_date_and_warns(caplog):
    first = {"slots": [], "date": "2026-10-25T00:00:00+02:00", "status": "NoOutages"}
    second = {"slots": [], "date": "2026-10-25T00:00:00+03:00", "status": "WaitingForSchedule"}
    (day,) = from_yasno({"57.1": {"today": first, "tomorrow": second}})
    assert day.status is DayStatus.NO_OUTAGES
    assert "two days" in caplog.text


def test_yasno_date_is_kyiv_local_even_with_other_offset():
    day = _yasno_one({"slots": [], "date": "2026-10-25T21:00:00+00:00", "status": "NoOutages"})
    assert day.day == date(2026, 10, 25)


def test_yasno_updated_on_gives_each_group_its_stamp_in_kyiv_time(yasno_payload):
    stamps = yasno_updated_on(yasno_payload)
    assert set(stamps) == set(yasno_payload)
    assert len(stamps) == 60
    for stamp in stamps.values():
        assert stamp == datetime(2026, 10, 12, 17, 48, 14, tzinfo=UTC)
        assert stamp.tzinfo is KYIV


def test_yasno_updated_on_skips_what_it_cannot_read(caplog):
    day = {"slots": [], "date": "2026-10-13T00:00:00+03:00", "status": "NoOutages"}
    payload = {
        "1.1": {"today": day, "updatedOn": "2026-10-13T09:15:00+03:00"},
        "2.1": {"today": day},  # missing
        "3.1": {"today": day, "updatedOn": "yesterday"},  # malformed
        "4.1": {"today": day, "updatedOn": "2026-10-13T09:15:00"},  # naive
        "4.2": {"today": day, "updatedOn": "9999-12-31T23:59:59+00:00"},  # overflows in Kyiv
        "5.1": {"today": day, "updatedOn": 1760348114},  # not a string
        "6.1": {"today": day, "updatedOn": None},
        "7.1": ["not", "a", "group"],
        "8.1": "neither",
    }
    with caplog.at_level(logging.DEBUG, logger="svitlo.schedule.model"):
        assert yasno_updated_on(payload) == {
            "1.1": datetime(2026, 10, 13, 9, 15, tzinfo=KYIV),
        }
    # The malformed and naive stamps are noted at debug level only
    assert not [r for r in caplog.records if r.levelno > logging.DEBUG]
    debug = " ".join(r.getMessage() for r in caplog.records)
    assert "3.1" in debug and "4.1" in debug and "4.2" in debug
    assert yasno_updated_on({}) == {}


def test_yasno_updated_on_leaves_the_days_untouched(yasno_payload):
    days = from_yasno(yasno_payload)
    yasno_updated_on(yasno_payload)
    assert from_yasno(yasno_payload) == days


# --- Mirror ------------------------------------------------------------------


def test_mirror_strips_prefix_and_uses_kyiv_date(mirror_payload):
    days = by_key(from_mirror(mirror_payload))
    assert {g for g, _ in days} == {"57.1", "53.1"}
    today = days[("57.1", TODAY)]
    assert today.source == "mirror"
    assert len(today.slots) == SLOTS_PER_DAY
    assert outage_windows(today) == [(540, 750)]


def test_mirror_cell_mapping():
    cells = {str(h): "yes" for h in range(1, 25)}
    cells.update({"1": "no", "2": "first", "3": "second", "4": "maybe", "5": "mfirst"})
    cells.update({"6": "msecond", "7": "bogus"})
    del cells["8"]
    ts = int(datetime(2026, 10, 13, tzinfo=KYIV).timestamp())
    (day,) = from_mirror({"fact": {"data": {str(ts): {"GPV1.1": cells}}}})
    on, off, pos, unk = SlotState.ON, SlotState.OFF, SlotState.POSSIBLE, SlotState.UNKNOWN
    assert day.group_key == "1.1"
    assert day.day == TODAY
    assert day.slots[:18] == (
        *(off, off),
        *(off, on),
        *(on, off),
        *(pos, pos),
        *(pos, on),
        *(on, pos),
        *(unk, unk),
        *(unk, unk),
        *(on, on),
    )


def test_yasno_and_mirror_agree_on_571(yasno_payload, mirror_payload):
    yasno = {d.day: d for d in from_yasno(yasno_payload) if d.group_key == "57.1"}
    mirror = {d.day: d for d in from_mirror(mirror_payload) if d.group_key == "57.1"}
    common = yasno.keys() & mirror.keys()
    assert common
    for day in common:
        assert yasno[day].slots == mirror[day].slots
        assert yasno[day].status == mirror[day].status
        assert day_hash(yasno[day]) == day_hash(mirror[day])


# --- Helpers -----------------------------------------------------------------


def test_outage_windows_merges_runs():
    slots = all_on()
    slots[0] = slots[1] = SlotState.OFF
    slots[10] = SlotState.OFF
    slots[47] = SlotState.OFF
    assert outage_windows(make_day(slots)) == [(0, 60), (300, 330), (1410, 1440)]
    assert outage_windows(make_day(all_on())) == []


def test_day_ranges_covers_every_run_in_order():
    slots = all_on()
    slots[0] = slots[1] = SlotState.OFF
    slots[2] = SlotState.POSSIBLE
    slots[10] = slots[11] = SlotState.UNKNOWN
    slots[47] = SlotState.OFF
    assert day_ranges(make_day(slots)) == [
        (SlotState.OFF, 0, 60),
        (SlotState.POSSIBLE, 60, 90),
        (SlotState.ON, 90, 300),
        (SlotState.UNKNOWN, 300, 360),
        (SlotState.ON, 360, 1410),
        (SlotState.OFF, 1410, 1440),
    ]
    assert day_ranges(make_day(all_on())) == [(SlotState.ON, 0, 1440)]


def test_slot_ranges_merges_any_slot_sequence():
    slots = all_on()
    slots[3] = SlotState.OFF
    assert slot_ranges(slots) == [
        (SlotState.ON, 0, 90),
        (SlotState.OFF, 90, 120),
        (SlotState.ON, 120, 1440),
    ]
    assert slot_ranges(slots) == day_ranges(make_day(slots))
    two_days = slots + [SlotState.OFF] * SLOTS_PER_DAY  # e.g. today and tomorrow joined
    assert slot_ranges(two_days)[-1] == (SlotState.OFF, 1440, 2880)
    assert slot_ranges([]) == []


def test_without_possible_reads_possible_slots_as_power_on():
    slots = all_on()
    slots[0] = slots[3] = SlotState.POSSIBLE
    slots[1] = SlotState.OFF
    slots[2] = SlotState.UNKNOWN
    day = replace(make_day(slots), source="mirror")
    plain = without_possible(day)
    on, off, unknown = SlotState.ON, SlotState.OFF, SlotState.UNKNOWN
    assert plain.slots[:5] == (on, off, unknown, on, on)
    assert SlotState.POSSIBLE not in plain.slots
    assert plain == replace(day, slots=plain.slots)  # group, date, status and source kept


def test_without_possible_keeps_a_day_without_possible_slots():
    slots = all_on()
    slots[5] = SlotState.OFF
    day = make_day(slots, DayStatus.EMERGENCY)
    assert without_possible(day) == day


def test_no_data_day_is_an_unknown_day():
    day = no_data_day("57.1", TOMORROW)
    assert day == ScheduleDay(
        "57.1", TOMORROW, DayStatus.UNKNOWN, (SlotState.UNKNOWN,) * SLOTS_PER_DAY, "none"
    )


def test_day_hash_ignores_source_and_tracks_content():
    a = make_day(all_on())
    assert day_hash(a) == day_hash(replace(a, source="other"))
    slots = all_on()
    slots[3] = SlotState.OFF
    assert day_hash(a) != day_hash(make_day(slots))
    assert day_hash(a) != day_hash(make_day(all_on(), DayStatus.NO_OUTAGES))


def test_day_hash_stable_across_processes():
    code = (
        "from datetime import date\n"
        "from svitlo.schedule.model import ScheduleDay, DayStatus, SlotState, day_hash\n"
        "d = ScheduleDay('57.1', date(2026, 10, 13), DayStatus.SCHEDULE_APPLIES,"
        " (SlotState.ON,) * 48, 'yasno')\n"
        "print(day_hash(d))\n"
    )
    runs = {
        subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        ).stdout.strip()
        for seed in ("1", "2")
    }
    assert len(runs) == 1
    assert runs == {day_hash(make_day(all_on()))}


NOON = datetime(2026, 10, 13, 12, 0, tzinfo=KYIV)


def test_future_changed_ignores_past_slots():
    old = make_day(all_on())
    slots = all_on()
    slots[20] = SlotState.OFF  # 10:00-10:30, already over at 12:00
    assert future_changed(old, make_day(slots), NOON) is False


def test_future_changed_slot_ending_now_is_past():
    old = make_day(all_on())
    slots = all_on()
    slots[23] = SlotState.OFF  # 11:30-12:00 ends exactly at noon
    assert future_changed(old, make_day(slots), NOON) is False


def test_future_changed_current_and_future_slots():
    old = make_day(all_on())
    current = all_on()
    current[24] = SlotState.OFF  # 12:00-12:30, still running
    assert future_changed(old, make_day(current), NOON) is True
    later = all_on()
    later[40] = SlotState.OFF
    assert future_changed(old, make_day(later), NOON) is True


def test_future_changed_status_change():
    old = make_day(all_on())
    new = make_day(all_on(), DayStatus.EMERGENCY)
    assert future_changed(old, new, NOON) is True


def test_future_changed_future_day_compares_all_slots():
    slots = all_on()
    slots[0] = SlotState.OFF
    old = replace(make_day(all_on()), day=TOMORROW)
    new = replace(make_day(slots), day=TOMORROW)
    assert future_changed(old, new, NOON) is True


def test_future_changed_identical_and_missing_old():
    day = make_day(all_on())
    assert future_changed(day, day, NOON) is False
    assert future_changed(None, day, NOON) is True


def test_first_future_slot_mid_slot():
    # 12:10 lies in slot 24 (12:00-12:30), which is still running
    assert first_future_slot(TODAY, datetime(2026, 10, 13, 12, 10, 59, tzinfo=KYIV)) == 24
    assert first_future_slot(TODAY, datetime(2026, 10, 13, 0, 0, 1, tzinfo=KYIV)) == 0
    assert first_future_slot(TODAY, datetime(2026, 10, 13, 23, 59, 59, tzinfo=KYIV)) == 47


def test_first_future_slot_on_a_boundary_the_slot_ending_now_is_past():
    # slot 23 (11:30-12:00) ends exactly at noon, so the first future slot is 24
    assert first_future_slot(TODAY, NOON) == 24
    assert first_future_slot(TODAY, datetime(2026, 10, 13, 0, 0, tzinfo=KYIV)) == 0


def test_first_future_slot_of_other_days():
    assert first_future_slot(TOMORROW, NOON) == 0
    assert first_future_slot(date(2026, 10, 12), NOON) == SLOTS_PER_DAY


def test_first_future_slot_reads_the_kyiv_wall_clock():
    # 21:10 UTC on Oct 13 is 00:10 on Oct 14 in Kyiv
    late = datetime(2026, 10, 13, 21, 10, tzinfo=UTC)
    assert first_future_slot(TOMORROW, late) == 0
    assert first_future_slot(TODAY, late) == SLOTS_PER_DAY
    assert first_future_slot(TOMORROW, late.replace(minute=40)) == 1


def test_comparable_reads_no_outages_as_a_schedule():
    no_outages = make_day(all_on(), DayStatus.NO_OUTAGES)
    assert comparable(no_outages) == make_day(all_on())
    for status in DayStatus:
        if status is not DayStatus.NO_OUTAGES:
            day = make_day(all_on(), status)
            assert comparable(day) is day


def test_schedule_day_validates_slot_count():
    with pytest.raises(ValueError):
        make_day([SlotState.ON] * 47)
