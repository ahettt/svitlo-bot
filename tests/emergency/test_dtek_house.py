"""DTEK per-house records (``getHomeNum``) read as outage episodes.

Fixture ``tests/fixtures/dtek/house_lifecycle.json``: cut on 2026-10-20 from the research
capture ``raw/lifecycle.json`` (polls 2026-10-20 14:09–15:17 Kyiv, dev Mac). All 42 log
entries are kept with their own keys (``t``, ``street``, ``houses``, ``updateTimestamp``,
``nonempty``); ``nonempty`` is cut to house 60 of вул. Садова 49 (Осокорки), 7 of
пров. 4-й Франка and 4 of вул. Піхотна, and the top-level ``stubs`` counter is dropped.
Public building data only, no user data.
"""

import ast
import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

from svitlo.emergency import dtek_house
from svitlo.emergency.dtek_house import (
    MAX_SUB_TYPE_CHARS,
    NO_RECORD,
    Change,
    DtekRecord,
    HouseBook,
    HouseRead,
    HouseState,
    OutageClass,
    Phase,
    Skip,
    Transition,
    classify,
    parse_dtek_time,
    read_house,
    step,
    street_counts,
)
from svitlo.timeutil import KYIV

FIXTURES = Path(__file__).parent.parent / "fixtures"
LIFECYCLE = json.loads((FIXTURES / "dtek" / "house_lifecycle.json").read_text(encoding="utf-8"))
SADOVA = "вул. Садова 49 (Осокорки)"
FRANKA = "пров. 4-й Франка"
PIKHOTNA = "вул. Піхотна"
TRACKED = {SADOVA: "60", FRANKA: "7", PIKHOTNA: "4"}
REPLAY_DAY = date(2026, 10, 20)

ACCIDENT = "Аварійні ремонтні роботи"
CITY_MARKER = "Екстренні відключення (Аварійне без застосування графіку погодинних відключень)"
NOW = datetime(2026, 10, 20, 14, 0, tzinfo=KYIV)


def kyiv(text: str) -> datetime:
    """A DTEK wall-clock time ("HH:MM DD.MM.YYYY") as an aware Kyiv datetime, fold 0."""
    return datetime.strptime(text, "%H:%M %d.%m.%Y").replace(tzinfo=KYIV)


def entry(
    start: str = "10:10 20.10.2026",
    end: str = "14:10 20.10.2026",
    *,
    type_: object = "2",
    sub_type: str = ACCIDENT,
    groups: tuple[str, ...] = ("GPV37.1",),
    **extra: object,
) -> dict[str, object]:
    """One house value of a getHomeNum answer, shaped like the live ones."""
    return {
        "sub_type": sub_type,
        "start_date": start,
        "end_date": end,
        "type": type_,
        "sub_type_reason": list(groups),
        "voluntarily": None,
        "cek": None,
        **extra,
    }


def record(start: str = "10:10 20.10.2026", end: str | None = "14:10 20.10.2026") -> DtekRecord:
    return DtekRecord(
        start=kyiv(start),
        end_est=kyiv(end) if end is not None else None,
        type="2",
        outage_class=OutageClass.ACCIDENT,
        sub_type_raw=None,
    )


def opened(rec: DtekRecord, at: datetime = NOW, groups: tuple[str, ...] = ("37.1",)) -> HouseState:
    state, transitions = step(
        HouseState(), HouseRead(groups, rec, entries=1), at, "13:47 20.10.2026"
    )
    assert [t.change for t in transitions] == [Change.OPEN]
    return state


def seen(rec: DtekRecord, groups: tuple[str, ...] = ("37.1",)) -> HouseRead:
    return HouseRead(groups, rec, entries=1)


# --- Replay of the live lifecycle ---------------------------------------------------


def replay() -> tuple[HouseBook[tuple[str, str]], list[tuple[str, Transition]]]:
    book: HouseBook[tuple[str, str]] = HouseBook()
    found: list[tuple[str, Transition]] = []
    for item in LIFECYCLE["log"]:
        now = datetime.combine(REPLAY_DAY, time.fromisoformat(item["t"]), tzinfo=KYIV)
        house = TRACKED[item["street"]]
        read = read_house(item["nonempty"].get(house), now)
        key = (item["street"], house)
        found.extend(
            (item["street"], t) for t in book.observe(key, read, now, item["updateTimestamp"])
        )
    return book, found


def _hm(moment: datetime | None) -> str | None:
    return None if moment is None else moment.strftime("%H:%M")


def test_the_live_lifecycle_gives_exactly_nine_transitions() -> None:
    _, found = replay()
    rows = [
        (
            street,
            t.change,
            t.at.strftime("%H:%M:%S"),
            t.record.start.strftime("%H:%M %d.%m"),
            _hm(t.record.end_est),
            _hm(t.end_prev),
        )
        for street, t in found
    ]
    assert rows == [
        (SADOVA, Change.OPEN, "14:09:02", "10:10 20.10", "14:10", None),
        (FRANKA, Change.OPEN, "14:10:42", "16:42 19.10", "15:00", None),
        (PIKHOTNA, Change.OPEN, "14:12:22", "10:46 20.10", "14:46", None),
        (SADOVA, Change.EXPIRED, "14:14:02", "10:10 20.10", "14:10", None),
        (SADOVA, Change.CLOSED, "14:34:04", "10:10 20.10", "14:10", None),
        (PIKHOTNA, Change.EXPIRED, "14:47:26", "10:46 20.10", "14:46", None),
        (PIKHOTNA, Change.REOPENED, "14:52:27", "10:46 20.10", "18:35", "14:46"),
        (FRANKA, Change.EXPIRED, "15:00:48", "16:42 19.10", "15:00", None),
        (FRANKA, Change.REOPENED, "15:05:48", "16:42 19.10", "18:45", "15:00"),
    ]


def test_the_live_lifecycle_records_are_accidents_with_their_groups() -> None:
    _, found = replay()
    assert {t.record.outage_class for _, t in found} == {OutageClass.ACCIDENT}
    assert {t.record.type for _, t in found} == {"2"}
    assert {street: t.groups for street, t in found if t.change is Change.OPEN} == {
        SADOVA: ("37.1",),
        FRANKA: ("44.1",),
        PIKHOTNA: (),
    }


def test_the_live_lifecycle_ends_closed_open_open() -> None:
    book, _ = replay()
    phases = {street: book.states[(street, house)].phase for street, house in TRACKED.items()}
    assert phases == {SADOVA: Phase.CLOSED, FRANKA: Phase.OPEN, PIKHOTNA: Phase.OPEN}


def test_the_house_left_data_when_its_record_lapsed() -> None:
    (lapsed,) = [i for i in LIFECYCLE["log"] if i["street"] == PIKHOTNA and i["t"] == "14:47:26"]
    assert lapsed["houses"] == 6
    assert lapsed["nonempty"] == {}


def test_an_empty_record_reads_like_an_absent_house_with_its_groups() -> None:
    raw = {
        "sub_type": "",
        "start_date": "",
        "end_date": "",
        "type": "",
        "sub_type_reason": ["GPV11.1", "GPV44.1"],
        "voluntarily": None,
        "cek": None,
    }
    read = read_house(raw, NOW)
    assert read.record is None
    assert read.skip is None
    assert read.groups == ("11.1", "44.1")
    state = opened(record(end="14:05 20.10.2026"))
    _, transitions = step(state, read, NOW + timedelta(minutes=2), "14:02 20.10.2026")
    assert [t.change for t in transitions] == [Change.EXPIRED]


# --- No data never closes anything --------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ["<html><body>Incapsula incident</body></html>", 5, [{"type": "2"}, "x"], True, ("a",)],
)
def test_anything_but_a_dict_or_a_list_of_dicts_is_unreadable(raw: object) -> None:
    assert read_house(raw, NOW) == HouseRead(skip=Skip.UNREADABLE)


def test_unreadable_reads_and_silence_leave_an_open_record_open() -> None:
    book: HouseBook[str] = HouseBook()
    assert [t.change for t in book.observe("h", seen(record()), NOW, "13:47 20.10.2026")] == [
        Change.OPEN
    ]
    stub = read_house("<html>…</html>", NOW)
    for minutes in (1, 2, 3):
        assert book.observe("h", stub, NOW + timedelta(minutes=minutes), None) == []
    # Two hours later (long past the ETA) with no observation in between, still a stub.
    assert book.observe("h", stub, NOW + timedelta(hours=2), "15:47 20.10.2026") == []
    assert book.states["h"].phase is Phase.OPEN


def test_seeing_the_same_record_again_changes_nothing() -> None:
    state = opened(record())
    later = NOW + timedelta(minutes=5)
    new, transitions = step(state, seen(record()), later, "13:47 20.10.2026")
    assert transitions == []
    assert new.phase is Phase.OPEN
    assert new.last_seen == later
    assert new.first_seen == NOW


def test_no_record_on_a_house_without_one_changes_nothing() -> None:
    assert step(HouseState(), NO_RECORD, NOW, "13:47 20.10.2026") == (HouseState(), [])


# --- Expiry -------------------------------------------------------------------------


def test_a_record_gone_well_before_its_eta_is_closed_at_once() -> None:
    rec = record(end="18:00 20.10.2026")
    state = opened(rec)
    later = NOW + timedelta(minutes=5)
    new, transitions = step(state, NO_RECORD, later, "13:47 20.10.2026")
    assert transitions == [Transition(Change.CLOSED, rec, later, groups=("37.1",))]
    assert new.phase is Phase.CLOSED


def test_a_record_gone_near_its_eta_expires_and_closes_after_two_refreshes() -> None:
    rec = record(end="14:10 20.10.2026")
    state = opened(rec, at=kyiv("14:00 20.10.2026"))
    gone = kyiv("14:01 20.10.2026")  # 9 min before the ETA
    state, transitions = step(state, NO_RECORD, gone, "13:47 20.10.2026")
    assert transitions == [Transition(Change.EXPIRED, rec, gone, groups=("37.1",))]
    assert (state.phase, state.vanished_at, state.missing_refreshes) == (
        Phase.EXPIRED_UNCLEAR,
        gone,
        0,
    )
    state, transitions = step(state, NO_RECORD, kyiv("14:06 20.10.2026"), "13:47 20.10.2026")
    assert (transitions, state.missing_refreshes) == ([], 0)
    state, transitions = step(state, NO_RECORD, kyiv("14:11 20.10.2026"), "14:02 20.10.2026")
    assert (transitions, state.missing_refreshes) == ([], 1)
    closing = kyiv("14:26 20.10.2026")
    state, transitions = step(state, NO_RECORD, closing, "14:17 20.10.2026")
    assert transitions == [Transition(Change.CLOSED, rec, closing, groups=("37.1",))]
    assert state.phase is Phase.CLOSED


def test_a_record_without_an_eta_expires_when_it_vanishes() -> None:
    rec = record(end=None)
    _, transitions = step(opened(rec), NO_RECORD, NOW + timedelta(hours=1), None)
    assert [t.change for t in transitions] == [Change.EXPIRED]


def test_a_vanish_found_long_after_the_eta_still_expires() -> None:
    rec = record(end="14:10 20.10.2026")
    _, transitions = step(opened(rec), NO_RECORD, kyiv("17:00 20.10.2026"), "16:47 20.10.2026")
    assert [t.change for t in transitions] == [Change.EXPIRED]


def test_without_a_stamp_an_expired_record_closes_only_after_30_minutes() -> None:
    rec = record(end="14:10 20.10.2026")
    gone = kyiv("14:12 20.10.2026")
    state, _ = step(opened(rec), NO_RECORD, gone, None)
    assert state.phase is Phase.EXPIRED_UNCLEAR
    almost = gone + timedelta(minutes=29, seconds=59)
    state, transitions = step(state, NO_RECORD, almost, None)
    assert (transitions, state.phase) == ([], Phase.EXPIRED_UNCLEAR)
    closing = gone + timedelta(minutes=30)
    state, transitions = step(state, NO_RECORD, closing, None)
    assert transitions == [Transition(Change.CLOSED, rec, closing, groups=("37.1",))]
    assert state.phase is Phase.CLOSED


def test_the_first_stamp_after_a_vanish_without_one_is_only_the_baseline() -> None:
    gone = kyiv("14:12 20.10.2026")
    state, _ = step(opened(record()), NO_RECORD, gone, None)
    state, _ = step(state, NO_RECORD, gone + timedelta(minutes=5), "14:17 20.10.2026")
    assert (state.phase, state.missing_refreshes) == (Phase.EXPIRED_UNCLEAR, 0)
    state, _ = step(state, NO_RECORD, gone + timedelta(minutes=20), "14:33 20.10.2026")
    assert (state.phase, state.missing_refreshes) == (Phase.EXPIRED_UNCLEAR, 1)
    state, transitions = step(state, NO_RECORD, gone + timedelta(minutes=35), "14:48 20.10.2026")
    assert [t.change for t in transitions] == [Change.CLOSED]


def test_a_closed_record_seen_again_with_its_start_is_reopened() -> None:
    rec = record(end="18:00 20.10.2026")
    state, _ = step(opened(rec), NO_RECORD, NOW + timedelta(minutes=5), "13:47 20.10.2026")
    assert state.phase is Phase.CLOSED
    back = NOW + timedelta(minutes=20)
    state, transitions = step(state, seen(rec), back, "14:02 20.10.2026")
    assert transitions == [
        Transition(Change.REOPENED, rec, back, end_prev=rec.end_est, groups=("37.1",))
    ]
    assert state.phase is Phase.OPEN
    assert state.first_seen == NOW
    assert state.vanished_at is None


# --- Changes ------------------------------------------------------------------------


def test_a_new_eta_for_the_same_start_is_a_change() -> None:
    first = record(end="16:00 20.10.2026")
    later = record(end="18:00 20.10.2026")
    at = NOW + timedelta(minutes=15)
    state, transitions = step(opened(first), seen(later), at, "14:02 20.10.2026")
    assert transitions == [
        Transition(Change.CHANGED, later, at, end_prev=kyiv("16:00 20.10.2026"), groups=("37.1",))
    ]
    assert state.record == later


def test_a_new_class_for_the_same_start_is_a_change() -> None:
    first = record(end="16:00 20.10.2026")
    marker = DtekRecord(first.start, first.end_est, "2", OutageClass.EMERGENCY_CITY, None)
    at = NOW + timedelta(minutes=15)
    _, transitions = step(opened(first), seen(marker), at, "14:02 20.10.2026")
    assert transitions == [
        Transition(Change.CHANGED, marker, at, end_prev=first.end_est, groups=("37.1",))
    ]


def test_a_new_start_closes_the_held_record_and_opens_the_new_one() -> None:
    first = record(start="10:10 20.10.2026")
    second = record(start="13:30 20.10.2026", end="17:30 20.10.2026")
    at = NOW + timedelta(minutes=15)
    state, transitions = step(opened(first), seen(second, ("45.1",)), at, "14:02 20.10.2026")
    assert transitions == [
        Transition(Change.CLOSED, first, at, groups=("37.1",)),
        Transition(Change.OPEN, second, at, groups=("45.1",)),
    ]
    assert (state.phase, state.record, state.first_seen) == (Phase.OPEN, second, at)


def test_a_new_start_after_an_expiry_closes_the_expired_record() -> None:
    first = record(end="14:10 20.10.2026")
    state, _ = step(opened(first), NO_RECORD, kyiv("14:12 20.10.2026"), "14:02 20.10.2026")
    second = record(start="14:20 20.10.2026", end="18:20 20.10.2026")
    _, transitions = step(state, seen(second), kyiv("14:25 20.10.2026"), "14:17 20.10.2026")
    assert [(t.change, t.record) for t in transitions] == [
        (Change.CLOSED, first),
        (Change.OPEN, second),
    ]


# --- DST 2026-10-25 -----------------------------------------------------------------


def test_dtek_times_in_the_repeated_hour_take_the_first_occurrence() -> None:
    parsed = parse_dtek_time("03:30 25.10.2026")
    assert parsed is not None
    assert parsed.utcoffset() == timedelta(hours=3)
    assert parsed.fold == 0


def test_the_expiry_window_is_real_time_across_the_dst_change() -> None:
    rec = record(start="23:50 24.10.2026", end="03:50 25.10.2026")
    state = opened(rec, at=datetime(2026, 10, 25, 0, 40, tzinfo=UTC).astimezone(KYIV))
    # 03:05 EET: 15 min after the end in real time, 45 min before it on the wall clock.
    gone = datetime(2026, 10, 25, 1, 5, tzinfo=UTC).astimezone(KYIV)
    state, transitions = step(state, NO_RECORD, gone, "03:47 25.10.2026")
    assert [t.change for t in transitions] == [Change.EXPIRED]
    # DTEK's naive 03:02 (EET) comes after 03:47 (EEST): a new stamp, one refresh.
    state, transitions = step(
        state,
        NO_RECORD,
        datetime(2026, 10, 25, 1, 20, tzinfo=UTC).astimezone(KYIV),
        "03:02 25.10.2026",
    )
    assert (transitions, state.phase, state.missing_refreshes) == (
        [],
        Phase.EXPIRED_UNCLEAR,
        1,
    )
    state, transitions = step(
        state,
        NO_RECORD,
        datetime(2026, 10, 25, 1, 35, tzinfo=UTC).astimezone(KYIV),
        "03:17 25.10.2026",
    )
    assert [t.change for t in transitions] == [Change.CLOSED]


def test_the_no_stamp_fallback_is_real_time_across_the_dst_change() -> None:
    rec = record(start="23:50 24.10.2026", end="03:50 25.10.2026")
    state = opened(rec, at=datetime(2026, 10, 25, 0, 40, tzinfo=UTC).astimezone(KYIV))
    gone = datetime(2026, 10, 25, 0, 45, tzinfo=UTC).astimezone(KYIV)  # 03:45 EEST
    state, _ = step(state, NO_RECORD, gone, None)
    # 03:14 EET is 29 min later in real time (and 31 min earlier on the wall clock).
    almost = datetime(2026, 10, 25, 1, 14, tzinfo=UTC).astimezone(KYIV)
    state, transitions = step(state, NO_RECORD, almost, None)
    assert (transitions, state.phase) == ([], Phase.EXPIRED_UNCLEAR)
    closing = datetime(2026, 10, 25, 1, 15, tzinfo=UTC).astimezone(KYIV)
    _, transitions = step(state, NO_RECORD, closing, None)
    assert [t.change for t in transitions] == [Change.CLOSED]


# --- parse_dtek_time ----------------------------------------------------------------


def test_parse_dtek_time_reads_the_kyiv_wall_clock() -> None:
    assert parse_dtek_time(" 10:10 20.10.2026 ") == datetime(2026, 10, 20, 10, 10, tzinfo=KYIV)


@pytest.mark.parametrize(
    "raw", ["", "   ", None, 5, "25:00 20.10.2026", "2026-10-20 10:10", "10:10 31.02.2026"]
)
def test_parse_dtek_time_gives_none_for_anything_else(raw: object) -> None:
    assert parse_dtek_time(raw) is None


# --- classify -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("type_", "sub_type", "expected"),
    [
        ("2", CITY_MARKER, OutageClass.EMERGENCY_CITY),
        ("2", ACCIDENT, OutageClass.ACCIDENT),
        ("2", "  Аварійні   ремонтні роботи ", OutageClass.ACCIDENT),
        ("1", "", OutageClass.PLANNED),
        ("1", "Планові ремонтні роботи", OutageClass.PLANNED),
        ("2", "Стабілізаційні відключення", OutageClass.STABILIZATION),
        ("2", "Позапланові роботи", OutageClass.OTHER),
        ("2", "", OutageClass.OTHER),
        ("", "", OutageClass.OTHER),
    ],
)
def test_classify(type_: str, sub_type: str, expected: OutageClass) -> None:
    assert classify(type_, sub_type) is expected


def test_only_other_records_keep_their_sub_type() -> None:
    accident = read_house(entry(), NOW).record
    assert accident is not None
    assert accident.sub_type_raw is None
    unplanned = read_house(entry(sub_type="Позапланові   роботи"), NOW).record
    assert unplanned is not None
    assert (unplanned.outage_class, unplanned.sub_type_raw) == (
        OutageClass.OTHER,
        "Позапланові роботи",
    )


def test_an_unknown_sub_type_is_cut_to_80_characters() -> None:
    text = "Невідома причина " * 12  # 204 characters
    assert len(text) > 200
    rec = read_house(entry(sub_type=text), NOW).record
    assert rec is not None
    assert rec.outage_class is OutageClass.OTHER
    assert rec.sub_type_raw == " ".join(text.split())[:MAX_SUB_TYPE_CHARS]
    assert len(rec.sub_type_raw) == MAX_SUB_TYPE_CHARS == 80


# --- read_house ---------------------------------------------------------------------


def test_read_house_reads_a_live_record() -> None:
    read = read_house(entry(), NOW)
    assert read == HouseRead(
        groups=("37.1",),
        record=DtekRecord(
            start=kyiv("10:10 20.10.2026"),
            end_est=kyiv("14:10 20.10.2026"),
            type="2",
            outage_class=OutageClass.ACCIDENT,
            sub_type_raw=None,
        ),
        entries=1,
    )


def test_an_absent_house_has_no_record() -> None:
    assert read_house(None, NOW) is NO_RECORD
    assert NO_RECORD == HouseRead((), None, None, 0)


@pytest.mark.parametrize(
    ("extra", "skip"),
    [({"cek": "1"}, Skip.CEK), ({"voluntarily": True}, Skip.VOLUNTARILY)],
)
def test_cek_and_voluntarily_houses_are_skipped(extra: dict[str, object], skip: Skip) -> None:
    read = read_house(entry(**extra), NOW)
    assert (read.record, read.skip, read.groups) == (None, skip, ("37.1",))


def test_a_record_older_than_7_days_is_stale() -> None:
    read = read_house(entry(start="10:00 02.07.2025", end="14:00 02.07.2025"), NOW)
    assert (read.record, read.skip) == (None, Skip.STALE)


def test_a_record_just_inside_7_days_is_kept() -> None:
    read = read_house(entry(start="14:00 13.10.2026", end="18:00 13.10.2026"), NOW)
    assert read.record is not None


def test_an_active_record_without_a_readable_start_is_unparsed() -> None:
    read = read_house(entry(start="2026-10-20 10:10"), NOW)
    assert (read.record, read.skip) == (None, Skip.UNPARSED)
    assert read_house({"type": "2"}, NOW).skip is Skip.UNPARSED


def test_an_int_type_reads_as_text_and_missing_keys_are_tolerated() -> None:
    read = read_house({"type": 2, "start_date": "10:10 20.10.2026"}, NOW)
    assert read.groups == ()
    assert read.skip is None
    assert read.record == DtekRecord(kyiv("10:10 20.10.2026"), None, "2", OutageClass.OTHER, None)


def test_an_unreadable_end_leaves_the_eta_unknown() -> None:
    rec = read_house(entry(end="soon"), NOW).record
    assert rec is not None
    assert rec.end_est is None


def test_a_list_of_records_keeps_the_latest_start() -> None:
    later = entry(start="12:00 20.10.2026", end="16:00 20.10.2026", groups=("GPV37.1",))
    earlier = entry(start="10:00 20.10.2026", end="18:00 20.10.2026", groups=("GPV38.1",))
    read = read_house([later, earlier], NOW)
    assert read.entries == 2
    assert read.record is not None
    assert read.record.start == kyiv("12:00 20.10.2026")
    assert read.groups == ("37.1", "38.1")
    assert read.skip is None


def test_a_usable_record_wins_over_a_stale_one() -> None:
    stale = entry(start="10:00 02.07.2025", end="14:00 02.07.2025")
    read = read_house([stale, entry()], NOW)
    assert (read.entries, read.skip) == (1, None)
    assert read.record is not None
    assert read.record.start == kyiv("10:10 20.10.2026")


@pytest.mark.parametrize(
    ("reason", "groups"),
    [
        (["GPV57.1"], ("57.1",)),
        ([], ()),
        (["GPV11.1", "GPV44.1", "GPV11.1"], ("11.1", "44.1")),
        (["GPV11.1", 5, None], ("11.1",)),
        ("GPV57.1", ()),
        (None, ()),
    ],
)
def test_groups_come_from_sub_type_reason(reason: object, groups: tuple[str, ...]) -> None:
    raw = entry()
    raw["sub_type_reason"] = reason
    assert read_house(raw, NOW).groups == groups


def test_street_counts() -> None:
    reads = {
        "1": read_house(entry(), NOW),
        "2": NO_RECORD,
        "3": read_house(entry(start="10:00 02.07.2025"), NOW),
        "4": read_house(entry(groups=("GPV1.1",), start="11:00 20.10.2026"), NOW),
    }
    assert street_counts(reads) == (2, 4)
    assert street_counts({}) == (0, 0)


# --- HouseBook ----------------------------------------------------------------------


def test_a_fresh_book_opens_an_active_record() -> None:
    book: HouseBook[str] = HouseBook()
    read = read_house(entry(), NOW)
    assert book.observe("a", read, NOW, "13:47 20.10.2026") == [
        Transition(Change.OPEN, read.record, NOW, groups=("37.1",))
    ]
    assert book.states["a"].phase is Phase.OPEN


def test_forget_drops_houses_no_longer_tracked() -> None:
    book: HouseBook[str] = HouseBook()
    read = read_house(entry(), NOW)
    for key in ("a", "b", "c"):
        book.observe(key, read, NOW, "13:47 20.10.2026")
    book.forget(keep={"a", "c", "z"})
    assert set(book.states) == {"a", "c"}


def test_the_states_cannot_be_changed_from_outside() -> None:
    book: HouseBook[str] = HouseBook()
    book.observe("a", read_house(entry(), NOW), NOW, None)
    states = book.states
    with pytest.raises(TypeError):
        states["b"] = HouseState()  # type: ignore[index]
    assert set(book.states) == {"a"}


# --- HouseBook.restore: a state stored before a restart ------------------------------


def test_a_restored_open_record_seen_again_opens_nothing() -> None:
    book: HouseBook[str] = HouseBook()
    state = opened(record())

    assert book.restore("a", state, NOW + timedelta(hours=1))

    assert book.states["a"] == state
    later = NOW + timedelta(hours=1)
    assert book.observe("a", seen(record()), later, "14:47 20.10.2026") == []
    assert book.states["a"].first_seen == NOW  # the record's own first sighting


@pytest.mark.parametrize(
    ("gone_at", "change", "phase"),
    [
        ("12:00 20.10.2026", Change.CLOSED, Phase.CLOSED),  # hours before the ETA
        ("14:05 20.10.2026", Change.EXPIRED, Phase.EXPIRED_UNCLEAR),  # near the ETA
    ],
)
def test_a_restored_record_gone_during_the_downtime_expires_or_closes(
    gone_at: str, change: Change, phase: Phase
) -> None:
    book: HouseBook[str] = HouseBook()
    book.restore("a", opened(record(), at=kyiv("10:30 20.10.2026")), kyiv(gone_at))

    transitions = book.observe("a", NO_RECORD, kyiv(gone_at), "13:47 20.10.2026")

    assert [t.change for t in transitions] == [change]
    assert transitions[0].record == record()
    assert book.states["a"].phase is phase


def test_an_expired_record_restored_keeps_counting_dteks_refreshes() -> None:
    book: HouseBook[str] = HouseBook()
    expired, _ = step(opened(record()), NO_RECORD, kyiv("14:05 20.10.2026"), "14:02 20.10.2026")
    refreshed, _ = step(expired, NO_RECORD, kyiv("14:20 20.10.2026"), "14:17 20.10.2026")
    assert (refreshed.phase, refreshed.missing_refreshes) == (Phase.EXPIRED_UNCLEAR, 1)
    book.restore("a", refreshed, kyiv("14:30 20.10.2026"))

    transitions = book.observe("a", NO_RECORD, kyiv("14:35 20.10.2026"), "14:32 20.10.2026")

    assert [t.change for t in transitions] == [Change.CLOSED]  # the second new stamp


def test_restore_never_replaces_a_house_already_tracked() -> None:
    book: HouseBook[str] = HouseBook()
    book.observe("a", seen(record()), NOW, None)
    tracked = book.states["a"]

    assert not book.restore("a", opened(record("09:00 20.10.2026")), NOW)

    assert book.states["a"] == tracked


def test_a_restored_record_older_than_7_days_is_dropped() -> None:
    book: HouseBook[str] = HouseBook()
    state = opened(record(), at=kyiv("10:20 20.10.2026"))
    start = kyiv("10:10 20.10.2026").astimezone(UTC)  # real time: the week spans 2026-10-25

    assert book.restore("a", state, start + timedelta(days=7))  # just inside: kept
    assert not book.restore("b", state, start + timedelta(days=7, minutes=1))

    assert set(book.states) == {"a"}


# --- Purity -------------------------------------------------------------------------


IMPURE_MODULES = {"logging", "asyncio", "httpx", "time", "os", "pathlib", "random"}
CLOCK_CALLS = {"now", "today", "utcnow", "monotonic"}


def test_the_module_is_pure_and_never_subtracts_datetimes() -> None:
    nodes = list(ast.walk(ast.parse(Path(dtek_house.__file__).read_text(encoding="utf-8"))))
    imported = {a.name for n in nodes if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module or "" for n in nodes if isinstance(n, ast.ImportFrom)}
    assert {name.split(".")[0] for name in imported}.isdisjoint(IMPURE_MODULES)
    assert [n for n in nodes if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Sub)] == []
    assert [n for n in nodes if isinstance(n, ast.Attribute) and n.attr in CLOCK_CALLS] == []
