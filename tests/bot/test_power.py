"""bot/power.py: DTEK's house status read together with the stored schedule (v9)."""

from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

import svitlo.bot.power as power_module
from svitlo.bot.power import (
    MAX_PIN_UNITS,
    STALE_AFTER,
    PlanNow,
    PowerKind,
    PowerStatus,
    capitalized,
    clock_text,
    pin_line,
    plan_now,
    power_status,
    status_line,
)
from svitlo.bot.render import utf16_len
from svitlo.bot.texts import RU, UK, Texts
from svitlo.emergency.dtek_house import DtekRecord, HouseState, OutageClass, Phase
from svitlo.schedule.model import DayStatus, ScheduleDay, SlotState, no_data_day
from svitlo.storage.repo import DtekMatch, DtekStatus
from svitlo.timeutil import KYIV, SLOTS_PER_DAY

TODAY = date(2026, 10, 23)
TOMORROW = date(2026, 10, 24)
NOON = datetime(2026, 10, 23, 12, 0, tzinfo=KYIV)
CATALOGS = pytest.mark.parametrize("t", [UK, RU], ids=["uk", "ru"])


def kyiv(hour: int, minute: int = 0, day: date = TODAY) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=KYIV)


def slot(hour: int, minute: int = 0) -> int:
    return (hour * 60 + minute) // 30


def make_day(
    status: DayStatus = DayStatus.SCHEDULE_APPLIES,
    day: date = TODAY,
    off: Iterable[int] = (),
    possible: Iterable[int] = (),
    fill: SlotState = SlotState.ON,
    group: str = "37.1",
) -> ScheduleDay:
    slots = [fill] * SLOTS_PER_DAY
    for i in off:
        slots[i] = SlotState.OFF
    for i in possible:
        slots[i] = SlotState.POSSIBLE
    return ScheduleDay(group, day, status, tuple(slots), "test")


# The plan of 2026-10-23: off 14:00-17:30, otherwise on.
PLAN = make_day(off=range(slot(14), slot(17, 30)))
POSSIBLE_PLAN = make_day(possible=range(slot(14), slot(17, 30)))
WAITING = make_day(DayStatus.WAITING, fill=SlotState.UNKNOWN)
EMERGENCY = make_day(DayStatus.EMERGENCY, fill=SlotState.UNKNOWN)
# The 2026-10-23 accident, and the last DTEK answer before noon with its update stamp.
START = kyiv(10, 47)
END = kyiv(14, 51)
CHECKED = kyiv(11, 59)
STAMPED = kyiv(11, 58)


def record(
    outage_class: OutageClass = OutageClass.ACCIDENT,
    start: datetime = START,
    end: datetime | None = END,
) -> DtekRecord:
    type_ = "1" if outage_class is OutageClass.PLANNED else "2"
    return DtekRecord(start, end, type_, outage_class)


def dtek(
    phase: Phase = Phase.NONE,
    found: DtekRecord | None = None,
    *,
    match: DtekMatch = DtekMatch.OK,
    checked_at: datetime | None = CHECKED,
    dtek_updated_at: datetime | None = STAMPED,
) -> DtekStatus:
    state = HouseState(phase, found)
    return DtekStatus(1, match, checked_at or NOON, state, checked_at, dtek_updated_at)


def line(status: PowerStatus, t: Texts) -> str:
    return status_line(status, t)


# --- Every row of the table, in both languages ----------------------------------------


@pytest.mark.parametrize(
    ("outage_class", "uk_reason", "ru_reason"),
    [
        (OutageClass.ACCIDENT, "аварія", "авария"),
        (OutageClass.PLANNED, "планові роботи", "плановые работы"),
        (OutageClass.EMERGENCY_CITY, "екстрені відключення", "экстренные отключения"),
        (OutageClass.OTHER, "відключення", "отключение"),
    ],
)
def test_an_open_record_says_there_is_no_power(
    outage_class: OutageClass, uk_reason: str, ru_reason: str
) -> None:
    status = power_status(dtek(Phase.OPEN, record(outage_class)), PLAN, None, NOON)
    assert status.kind is PowerKind.OUTAGE
    assert line(status, UK) == (
        f"🔴 Світла немає — {uk_reason}, з 10:47, орієнтовно до 14:51 (ДТЕК, 11:58)"
    )
    assert line(status, RU) == (
        f"🔴 Света нет — {ru_reason}, с 10:47, ориентировочно до 14:51 (ДТЭК, 11:58)"
    )
    capital_uk, capital_ru = uk_reason.capitalize(), ru_reason.capitalize()
    assert pin_line(status, UK) == f"🔴 {capital_uk} (ДТЕК): світла немає, орієнтовно до 14:51"
    assert pin_line(status, RU) == f"🔴 {capital_ru} (ДТЭК): света нет, ориентировочно до 14:51"


def test_an_open_stabilization_record_confirms_the_schedule() -> None:
    found = record(OutageClass.STABILIZATION, kyiv(8, 13), kyiv(10, 30))
    status = power_status(dtek(Phase.OPEN, found), PLAN, None, kyiv(9))
    assert status.kind is PowerKind.STABILIZATION
    assert line(status, UK) == (
        "⚫ ДТЕК підтверджує: відключення за графіком, орієнтовно до 10:30 (ДТЕК, 11:58)"
    )
    assert line(status, RU) == (
        "⚫ ДТЭК подтверждает: отключение по графику, ориентировочно до 10:30 (ДТЭК, 11:58)"
    )
    assert pin_line(status, UK) is None
    assert pin_line(status, RU) is None


def test_an_expired_record_is_unclear() -> None:
    now = kyiv(15)
    status = power_status(
        dtek(Phase.EXPIRED_UNCLEAR, record(), checked_at=kyiv(14, 58), dtek_updated_at=None),
        PLAN,
        None,
        now,
    )
    assert status.kind is PowerKind.EXPIRED
    assert line(status, UK) == (
        "❔ Орієнтовний час (14:51) минув, закінчення ще не підтверджено (ДТЕК, 14:58)"
    )
    assert line(status, RU) == (
        "❔ Ориентировочное время (14:51) истекло, окончание пока не подтверждено (ДТЭК, 14:58)"
    )
    assert pin_line(status, UK) == (
        "❔ Аварія (ДТЕК): орієнтовний час (14:51) минув, закінчення ще не підтверджено"
    )
    assert pin_line(status, RU) == (
        "❔ Авария (ДТЭК): ориентировочное время (14:51) истекло, окончание пока не подтверждено"
    )


@pytest.mark.parametrize("phase", [Phase.NONE, Phase.CLOSED])
def test_no_record_and_the_plan_on_say_there_is_power(phase: Phase) -> None:
    found = record() if phase is Phase.CLOSED else None
    status = power_status(dtek(phase, found), PLAN, None, NOON)
    assert status.kind is PowerKind.ON
    assert status.plan == PlanNow(SlotState.ON, kyiv(14))
    assert line(status, UK) == "🟢 Світло є (ДТЕК, 11:58)"
    assert line(status, RU) == "🟢 Свет есть (ДТЭК, 11:58)"
    assert pin_line(status, RU) is None


def test_no_record_and_the_plan_off_say_the_schedule() -> None:
    status = power_status(dtek(checked_at=kyiv(14, 50)), PLAN, None, kyiv(15))
    assert status.kind is PowerKind.PLAN_OFF
    assert line(status, UK) == "⚫ За графіком світла немає до 17:30 (ДТЕК, 11:58)"
    assert line(status, RU) == "⚫ По графику света нет до 17:30 (ДТЭК, 11:58)"
    assert pin_line(status, RU) is None


def test_no_record_and_a_possible_outage() -> None:
    status = power_status(dtek(checked_at=kyiv(14, 50)), POSSIBLE_PLAN, None, kyiv(15))
    assert status.kind is PowerKind.PLAN_POSSIBLE
    assert line(status, UK) == (
        "❔ За графіком можливе відключення до 17:30; аварій за адресою немає (ДТЕК, 11:58)"
    )
    assert line(status, RU) == (
        "❔ По графику возможно отключение до 17:30; аварий по адресу нет (ДТЭК, 11:58)"
    )


@pytest.mark.parametrize(
    "today",
    [WAITING, make_day(DayStatus.UNKNOWN, fill=SlotState.UNKNOWN), no_data_day("37.1", TODAY)],
    ids=["waiting", "unknown", "nothing stored"],
)
def test_no_record_and_no_plan(today: ScheduleDay) -> None:
    status = power_status(dtek(), today, None, NOON)
    assert status.kind is PowerKind.PLAN_UNKNOWN
    assert line(status, UK) == (
        "❔ ДТЕК не реєструє аварій за адресою, але даних про графік немає (ДТЕК, 11:58)"
    )
    assert line(status, RU) == (
        "❔ ДТЭК не регистрирует аварий по адресу, но данных о графике нет (ДТЭК, 11:58)"
    )


@pytest.mark.parametrize("planned", [None, PLAN], ids=["no plan", "planned on"])
def test_no_record_on_an_emergency_day(planned: ScheduleDay | None) -> None:
    status = power_status(dtek(), EMERGENCY, planned, NOON)
    assert status.kind is PowerKind.EMERGENCY
    assert status.plan.emergency
    assert line(status, UK) == (
        "⚠️ Екстрені відключення: графік не діє; ДТЕК за адресою відключення не показує "
        "(ДТЕК, 11:58)"
    )
    assert line(status, RU) == (
        "⚠️ Экстренные отключения: график не действует; ДТЭК по адресу отключения не показывает "
        "(ДТЭК, 11:58)"
    )


@pytest.mark.parametrize("match", [DtekMatch.NO_STREET, DtekMatch.NO_HOUSE, DtekMatch.AMBIGUOUS])
def test_a_house_dtek_does_not_know_shows_the_plan(match: DtekMatch) -> None:
    status = power_status(dtek(match=match), PLAN, None, NOON)
    assert status.kind is PowerKind.UNKNOWN_HOUSE
    assert (
        line(status, UK)
        == "❔ ДТЕК не знає цього будинку\n📅 За графіком відключень немає до 14:00"
    )
    assert line(status, RU) == "❔ ДТЭК не знает этот дом\n📅 По графику отключений нет до 14:00"


def test_a_house_dtek_does_not_watch_shows_the_plan() -> None:
    status = power_status(dtek(match=DtekMatch.NOT_WATCHED), PLAN, None, kyiv(15))
    assert status.kind is PowerKind.NOT_WATCHED
    assert line(status, UK) == (
        "❔ ДТЕК не показує стан цього будинку (ОСББ/ЖЕК)\n📅 За графіком світла немає до 17:30"
    )
    assert line(status, RU) == (
        "❔ ДТЭК не ведёт статус этого дома (ОСББ/ЖЭК)\n📅 По графику света нет до 17:30"
    )


def test_no_row_shows_the_plan() -> None:
    """No row: the house was never polled, or the kill switch is off."""
    status = power_status(None, POSSIBLE_PLAN, None, kyiv(15))
    assert status.kind is PowerKind.NO_DATA
    assert line(status, UK) == "❔ Немає даних ДТЕК\n📅 За графіком можливе відключення до 17:30"
    assert line(status, RU) == "❔ Нет данных ДТЭК\n📅 По графику возможно отключение до 17:30"


@pytest.mark.parametrize(
    ("today", "planned", "uk", "ru"),
    [
        (WAITING, None, "📅 Немає даних про графік", "📅 Нет данных о графике"),
        (
            EMERGENCY,
            PLAN,
            "📅 Екстрені відключення: графік не діє",
            "📅 Экстренные отключения: график не действует",
        ),
    ],
    ids=["no plan", "emergency"],
)
def test_stale_data_shows_the_plan(
    today: ScheduleDay, planned: ScheduleDay | None, uk: str, ru: str
) -> None:
    old = dtek(Phase.OPEN, record(), checked_at=kyiv(11), dtek_updated_at=kyiv(10, 58))
    status = power_status(old, today, planned, NOON)
    assert status.kind is PowerKind.STALE
    assert line(status, UK) == f"❔ Немає свіжих даних ДТЕК (останні — о 10:58)\n{uk}"
    assert line(status, RU) == f"❔ Нет свежих данных ДТЭК (последние — в 10:58)\n{ru}"
    assert pin_line(status, RU) is None  # never from stale data, even an open record


def test_a_matched_row_never_checked_is_stale() -> None:
    status = power_status(dtek(checked_at=None, dtek_updated_at=None), PLAN, None, NOON)
    assert status.kind is PowerKind.STALE
    # No time of the last data: never answered with a record the bot could read.
    assert (
        line(status, UK) == "❔ Немає свіжих даних ДТЕК\n📅 За графіком відключень немає до 14:00"
    )
    assert line(status, RU) == "❔ Нет свежих данных ДТЭК\n📅 По графику отключений нет до 14:00"


def test_stale_data_tells_when_the_last_data_came() -> None:
    """DTEK's stamp of the last answer, else when it came, as the freshness of a fresh line;
    a time on another day more than 12 h away carries its date, without the «в»/«о»."""
    stamped = dtek(checked_at=kyiv(11), dtek_updated_at=kyiv(10, 58))
    unstamped = dtek(checked_at=kyiv(11), dtek_updated_at=None)
    days_ago = dtek(checked_at=kyiv(22, 33, day=date(2026, 10, 21)), dtek_updated_at=None)

    def first_line(row: DtekStatus, t: Texts) -> str:
        return line(power_status(row, PLAN, None, NOON), t).split("\n")[0]

    assert first_line(stamped, RU) == "❔ Нет свежих данных ДТЭК (последние — в 10:58)"
    assert first_line(unstamped, UK) == "❔ Немає свіжих даних ДТЕК (останні — о 11:00)"
    assert first_line(days_ago, RU) == "❔ Нет свежих данных ДТЭК (последние — 21 октября в 22:33)"
    assert first_line(days_ago, UK) == "❔ Немає свіжих даних ДТЕК (останні — 21 жовтня о 22:33)"


# --- Freshness ---------------------------------------------------------------------------


def test_data_is_stale_at_exactly_30_minutes() -> None:
    assert STALE_AFTER == timedelta(minutes=30)
    fresh = power_status(
        dtek(checked_at=NOON - timedelta(minutes=29, seconds=59)), PLAN, None, NOON
    )
    stale = power_status(dtek(checked_at=NOON - STALE_AFTER), PLAN, None, NOON)
    assert fresh.kind is PowerKind.ON
    assert stale.kind is PowerKind.STALE


def test_the_clock_falls_back_to_the_check_time() -> None:
    status = power_status(dtek(dtek_updated_at=None), PLAN, None, NOON)
    assert line(status, RU) == "🟢 Свет есть (ДТЭК, 11:59)"


def test_the_match_counts_before_freshness() -> None:
    """A house DTEK does not watch stays so however old the check is."""
    status = power_status(dtek(match=DtekMatch.NOT_WATCHED, checked_at=kyiv(6)), PLAN, None, NOON)
    assert status.kind is PowerKind.NOT_WATCHED


# --- The plan now ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (kyiv(14) - timedelta(microseconds=1), PlanNow(SlotState.ON, kyiv(14))),
        (kyiv(14), PlanNow(SlotState.OFF, kyiv(17, 30))),
        (kyiv(17, 30) - timedelta(seconds=1), PlanNow(SlotState.OFF, kyiv(17, 30))),
        (kyiv(17, 30), PlanNow(SlotState.ON, None)),  # on to midnight, tomorrow unknown
    ],
    ids=["before", "at the start", "last second", "at the end"],
)
def test_the_plan_turns_at_the_edge_of_a_slot(now: datetime, expected: PlanNow) -> None:
    assert plan_now(PLAN, None, now) == expected


def test_until_runs_past_midnight_into_tomorrow() -> None:
    today = make_day(off=range(slot(22), SLOTS_PER_DAY))
    tomorrow = make_day(day=TOMORROW, off=range(slot(2)))
    now = kyiv(23)
    plan = plan_now(today, None, now, tomorrow=tomorrow)
    assert plan == PlanNow(SlotState.OFF, kyiv(2, day=TOMORROW))
    status = power_status(dtek(checked_at=kyiv(22, 50)), today, None, now, tomorrow=tomorrow)
    assert line(status, RU) == "⚫ По графику света нет до 02:00 (ДТЭК, 11:58)"


def test_until_is_midnight_when_tomorrow_turns() -> None:
    today = make_day(off=range(slot(22), SLOTS_PER_DAY))
    tomorrow = make_day(day=TOMORROW)
    plan = plan_now(today, None, kyiv(23), tomorrow=tomorrow)
    assert plan == PlanNow(SlotState.OFF, kyiv(0, day=TOMORROW))
    assert line(power_status(None, today, None, kyiv(23), tomorrow=tomorrow), UK) == (
        "❔ Немає даних ДТЕК\n📅 За графіком світла немає до 00:00"
    )


@pytest.mark.parametrize(
    "tomorrow",
    [
        None,
        make_day(DayStatus.WAITING, day=TOMORROW, fill=SlotState.UNKNOWN),
        make_day(day=TOMORROW, fill=SlotState.OFF),  # off all day: the end is beyond it
        make_day(DayStatus.EMERGENCY, day=TOMORROW, fill=SlotState.UNKNOWN),
    ],
    ids=["not stored", "waiting", "off all day", "emergency"],
)
def test_until_is_left_out_when_the_end_is_unknown(tomorrow: ScheduleDay | None) -> None:
    today = make_day(off=range(slot(22), SLOTS_PER_DAY))
    now = kyiv(23)
    assert plan_now(today, None, now, tomorrow=tomorrow) == PlanNow(SlotState.OFF, None)
    status = power_status(dtek(checked_at=kyiv(22, 50)), today, None, now, tomorrow=tomorrow)
    assert line(status, UK) == "⚫ За графіком світла немає (ДТЕК, 11:58)"
    assert line(status, RU) == "⚫ По графику света нет (ДТЭК, 11:58)"


def test_no_outages_reads_as_power_on_all_day() -> None:
    calm = make_day(DayStatus.NO_OUTAGES, fill=SlotState.UNKNOWN)  # YASNO sent no slots
    tomorrow = make_day(day=TOMORROW, off=range(slot(4), slot(8)))
    assert plan_now(calm, None, NOON, tomorrow=tomorrow) == PlanNow(
        SlotState.ON, kyiv(4, day=TOMORROW)
    )


def test_a_time_more_than_12_hours_away_on_another_day_carries_its_date() -> None:
    calm = make_day(DayStatus.NO_OUTAGES)
    tomorrow = make_day(day=TOMORROW, off=range(slot(18), slot(20)))
    status = power_status(None, calm, None, kyiv(10), tomorrow=tomorrow)
    assert line(status, UK) == (
        "❔ Немає даних ДТЕК\n📅 За графіком відключень немає до 24 жовтня о 18:00"
    )
    assert line(status, RU) == (
        "❔ Нет данных ДТЭК\n📅 По графику отключений нет до 24 октября в 18:00"
    )


def test_an_old_start_carries_its_date_and_a_recent_one_does_not() -> None:
    old = record(start=kyiv(22, 33, day=date(2026, 10, 21)), end=kyiv(1, 30, day=TOMORROW))
    status = power_status(dtek(Phase.OPEN, old, checked_at=kyiv(23)), PLAN, None, kyiv(23, 10))
    assert line(status, RU) == (
        "🔴 Света нет — авария, с 21 октября в 22:33, ориентировочно до 01:30 (ДТЭК, 11:58)"
    )
    recent = replace(old, start=kyiv(22, 33))
    night = kyiv(1, day=TOMORROW)
    status = power_status(
        dtek(Phase.OPEN, recent, checked_at=kyiv(0, 55, day=TOMORROW)), PLAN, None, night
    )
    assert line(status, UK).startswith("🔴 Світла немає — аварія, з 22:33, орієнтовно до 01:30")


def test_other_messages_format_their_times_with_clock_text() -> None:
    """The DTEK notices (`engine.notifier`) show times as the «💡» lines do."""
    assert clock_text(kyiv(14, 51), NOON, RU) == "14:51"
    assert clock_text(kyiv(1, 30, day=TOMORROW), kyiv(23), UK) == "01:30"
    assert clock_text(kyiv(18, day=TOMORROW), kyiv(10), UK) == "24 жовтня о 18:00"
    assert clock_text(kyiv(18, day=TOMORROW), kyiv(10), RU) == "24 октября в 18:00"
    assert not hasattr(power_module, "when")  # a name callers' locals would shadow


def test_capitalized_raises_only_the_first_letter() -> None:
    """Reasons start a line in the pin and the DTEK notices; str.capitalize would also
    lower «ДТЕК» further on."""
    assert capitalized("аварія") == "Аварія"
    assert capitalized("екстрені відключення ДТЕК") == "Екстрені відключення ДТЕК"
    assert capitalized("") == ""


def test_on_an_emergency_day_the_planned_schedule_is_flagged() -> None:
    assert plan_now(EMERGENCY, PLAN, kyiv(15)) == PlanNow(SlotState.OFF, kyiv(17, 30), True)
    assert plan_now(EMERGENCY, None, kyiv(15)) == PlanNow(emergency=True)
    other_day = replace(PLAN, day=TOMORROW)
    assert plan_now(EMERGENCY, other_day, kyiv(15)) == PlanNow(emergency=True)


def test_the_plan_of_an_unpublished_day_is_unknown() -> None:
    waiting = make_day(DayStatus.WAITING, off=range(slot(14), slot(17, 30)))  # slots aside
    assert plan_now(waiting, None, kyiv(15)) == PlanNow()
    partial = make_day(fill=SlotState.UNKNOWN, off=range(slot(14), slot(17, 30)))
    assert plan_now(partial, None, NOON) == PlanNow()
    assert plan_now(partial, None, kyiv(15)) == PlanNow(SlotState.OFF, kyiv(17, 30))


def test_the_stored_day_must_be_the_day_of_now() -> None:
    """Just after midnight a caller may still hold yesterday's days: tomorrow is today."""
    tomorrow = make_day(day=TOMORROW, off=range(slot(0), slot(2)))
    assert plan_now(PLAN, None, kyiv(0, 30, day=TOMORROW), tomorrow=tomorrow) == PlanNow(
        SlotState.OFF, kyiv(2, day=TOMORROW)
    )
    assert plan_now(PLAN, None, kyiv(0, 30, day=TOMORROW)) == PlanNow()


# --- 2026-10-24 04:30-08:00: scheduled off and no DTEK record ------------------------


@CATALOGS
def test_a_scheduled_outage_without_a_record_is_never_power(t: Texts) -> None:
    day = date(2026, 10, 24)
    plan = make_day(day=day, off=range(slot(4, 30), slot(8)))
    now = datetime(2026, 10, 24, 5, 0, tzinfo=KYIV)
    status = power_status(dtek(checked_at=now - timedelta(minutes=4)), plan, None, now)
    assert status.kind is PowerKind.PLAN_OFF
    shown = line(status, t)
    assert not shown.startswith("🟢")
    assert shown.startswith(
        {"uk": "⚫ За графіком світла немає до 08:00", "ru": "⚫ По графику света нет до 08:00"}[
            t.lang
        ]
    )


# --- DST: 2026-10-25, 03:00-03:59 twice ----------------------------------------------

DST_DAY = date(2026, 10, 25)
DST_PLAN = make_day(day=DST_DAY, off=range(slot(3), slot(4)))


def utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 10, 25, hour, minute, tzinfo=UTC)


@pytest.mark.parametrize("now", [utc(0, 10), utc(1, 10)], ids=["first 03:10", "second 03:10"])
def test_the_repeated_hour_reads_the_same_wall_clock_slot(now: datetime) -> None:
    assert now.astimezone(KYIV).strftime("%H:%M") == "03:10"
    plan = plan_now(DST_PLAN, None, now)
    assert plan.state is SlotState.OFF
    assert plan.until is not None and plan.until.strftime("%H:%M") == "04:00"
    assert plan.until.fold == 0
    status = power_status(dtek(checked_at=now - timedelta(minutes=5)), DST_PLAN, None, now)
    assert line(status, RU).startswith("⚫ По графику света нет до 04:00")


def test_freshness_is_real_time_across_the_repeated_hour() -> None:
    now = utc(1, 10)  # the second 03:10 (EET)
    # The first 03:50 (EEST) is 20 real minutes before: fresh, though the wall clock is ahead.
    fresh = dtek(checked_at=utc(0, 50).astimezone(KYIV), dtek_updated_at=None)
    # The first 03:20 is 50 real minutes before: stale, though the wall clock says 10 minutes.
    stale = dtek(checked_at=utc(0, 20).astimezone(KYIV), dtek_updated_at=None)
    assert power_status(fresh, DST_PLAN, None, now).kind is PowerKind.PLAN_OFF
    assert power_status(stale, DST_PLAN, None, now).kind is PowerKind.STALE
    assert line(power_status(fresh, DST_PLAN, None, now), UK).endswith("(ДТЕК, 03:50)")


def test_before_the_repeated_hour_the_plan_runs_to_its_start() -> None:
    now = datetime(2026, 10, 25, 2, 50, tzinfo=KYIV)
    assert plan_now(DST_PLAN, None, now) == PlanNow(SlotState.ON, slot_start(DST_DAY, 3))


def slot_start(day: date, hour: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=KYIV)


# --- Records without an estimated end -------------------------------------------------


def test_a_record_without_an_estimated_end() -> None:
    found = record(end=None)
    status = power_status(dtek(Phase.OPEN, found), PLAN, None, NOON)
    assert line(status, UK) == "🔴 Світла немає — аварія, з 10:47 (ДТЕК, 11:58)"
    assert line(status, RU) == "🔴 Света нет — авария, с 10:47 (ДТЭК, 11:58)"
    assert pin_line(status, UK) == "🔴 Аварія (ДТЕК): світла немає"
    assert pin_line(status, RU) == "🔴 Авария (ДТЭК): света нет"

    stabilization = power_status(
        dtek(Phase.OPEN, record(OutageClass.STABILIZATION, end=None)), PLAN, None, NOON
    )
    assert line(stabilization, RU) == ("⚫ ДТЭК подтверждает: отключение по графику (ДТЭК, 11:58)")

    expired = power_status(dtek(Phase.EXPIRED_UNCLEAR, found), PLAN, None, NOON)
    assert line(expired, UK) == (
        "❔ Запис про відключення зник, закінчення ще не підтверджено (ДТЕК, 11:58)"
    )
    assert line(expired, RU) == (
        "❔ Запись об отключении пропала, окончание пока не подтверждено (ДТЭК, 11:58)"
    )
    assert pin_line(expired, RU) == (
        "❔ Авария (ДТЭК): запись об отключении пропала, окончание пока не подтверждено"
    )


# --- The pin line ---------------------------------------------------------------------


def test_the_pin_line_is_only_for_a_real_outage() -> None:
    stabilization = record(OutageClass.STABILIZATION, kyiv(8, 13), kyiv(10, 30))
    cases = [
        dtek(Phase.EXPIRED_UNCLEAR, stabilization),
        dtek(Phase.CLOSED, record()),
        dtek(),
        dtek(Phase.OPEN, record(), match=DtekMatch.AMBIGUOUS),
        None,
    ]
    for row in cases:
        status = power_status(row, PLAN, None, NOON)
        assert pin_line(status, UK) is None, row
        assert pin_line(status, RU) is None, row


@CATALOGS
def test_the_longest_pin_line_fits_uncut(t: Texts) -> None:
    """The longest reason, with both times on other days (the date is shown) in the month
    with the longest name of each language."""
    day = date(2026, 11, 28) if t.lang == "uk" else date(2026, 9, 28)
    far = datetime(day.year, day.month, day.day, 14, 51, tzinfo=KYIV)
    found = record(OutageClass.EMERGENCY_CITY, far - timedelta(hours=4), far)
    now = far + timedelta(days=2)
    status = power_status(dtek(Phase.EXPIRED_UNCLEAR, found, checked_at=now), PLAN, None, now)
    expired = pin_line(status, t)
    assert expired is not None and not expired.endswith("…")
    assert utf16_len(expired) <= MAX_PIN_UNITS
    status = power_status(dtek(Phase.OPEN, found, checked_at=now), PLAN, None, now)
    opened = pin_line(status, t)
    assert opened is not None and utf16_len(opened) <= MAX_PIN_UNITS


def test_the_pin_line_is_cut_to_its_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    assert MAX_PIN_UNITS == 120
    monkeypatch.setattr(power_module, "MAX_PIN_UNITS", 20)
    status = power_status(dtek(Phase.OPEN, record()), PLAN, None, NOON)
    cut = pin_line(status, RU)
    assert cut is not None
    assert utf16_len(cut) <= 20
    assert cut.endswith("…")
    assert cut.startswith("🔴 Авария")


def test_the_pin_line_has_no_clock() -> None:
    """It must not change every round, so a new check time leaves it as it was."""
    one = power_status(dtek(Phase.OPEN, record()), PLAN, None, NOON)
    later = NOON + timedelta(minutes=15)
    other = power_status(
        dtek(Phase.OPEN, record(), checked_at=later, dtek_updated_at=later), PLAN, None, later
    )
    assert pin_line(one, RU) == pin_line(other, RU)


# --- «🟢 Свет есть» only when everything says so ------------------------------------------

PHASES: list[tuple[Phase, DtekRecord | None]] = [
    (Phase.NONE, None),
    (Phase.CLOSED, record()),
    (Phase.OPEN, record()),
    (Phase.OPEN, record(OutageClass.STABILIZATION)),
    (Phase.EXPIRED_UNCLEAR, record()),
    (Phase.OPEN, None),  # not built by the tracker, but never «свет есть» either
    (Phase.EXPIRED_UNCLEAR, None),
]
PLANS: list[tuple[str, ScheduleDay, ScheduleDay | None, datetime]] = [
    ("on", PLAN, None, NOON),
    ("off", PLAN, None, kyiv(15)),
    ("possible", POSSIBLE_PLAN, None, kyiv(15)),
    ("waiting", WAITING, None, NOON),
    ("nothing stored", no_data_day("37.1", TODAY), None, NOON),
    ("emergency, planned on", EMERGENCY, PLAN, NOON),
    ("emergency, no plan", EMERGENCY, None, NOON),
]


def test_power_is_said_only_for_fresh_data_no_record_and_the_plan_on() -> None:
    seen = 0
    for name, today, planned, now in PLANS:
        for fresh in (True, False):
            checked = now - (timedelta(minutes=5) if fresh else STALE_AFTER)
            rows: list[DtekStatus | None] = [None]
            for match in DtekMatch:
                for phase, found in PHASES:
                    rows.append(dtek(phase, found, match=match, checked_at=checked))
            for row in rows:
                status = power_status(row, today, planned, now)
                expected = (
                    row is not None
                    and row.match is DtekMatch.OK
                    and fresh
                    and row.state.phase in (Phase.NONE, Phase.CLOSED)
                    and name == "on"
                )
                assert (status.kind is PowerKind.ON) is expected, (name, fresh, row)
                for t in (UK, RU):
                    assert line(status, t).startswith(t.POWER_ON) is expected, (name, row)
                    assert t.POWER_ON not in (pin_line(status, t) or "")
                seen += 1
    assert seen == len(PLANS) * 2 * (1 + len(DtekMatch) * len(PHASES))
