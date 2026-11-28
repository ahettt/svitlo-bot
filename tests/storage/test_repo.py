import asyncio
import inspect
import json
import logging
import re
import sqlite3
from contextlib import closing
from dataclasses import fields, replace
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from pathlib import Path

import pytest

from svitlo.emergency.dtek_house import DtekRecord, HouseState, OutageClass, Phase
from svitlo.schedule.model import DayStatus, ScheduleDay, SlotState, day_hash
from svitlo.storage import repo as repo_module
from svitlo.storage.db import SCHEMA_VERSION, Database
from svitlo.storage.repo import (
    DEFAULT_REMIND_MINUTES,
    MAX_ADDRESSES,
    MAX_DIGEST_TIMES,
    MAX_MARK_UNITS,
    REMIND_CHOICES,
    REMIND_MAX,
    REMIND_MIN,
    REMIND_PRESETS,
    Address,
    DtekMatch,
    DtekStatus,
    EmergencyRecord,
    HistoryEvent,
    HistoryKind,
    Location,
    PinRecord,
    Recipient,
    Repo,
    ScheduleMode,
    ScheduleVersion,
    SourceState,
    StoredEvent,
    StoredPlannedDay,
    TomorrowMode,
    UserSettings,
    valid_mark,
)
from svitlo.timeutil import KYIV, SLOTS_PER_DAY

DAY = date(2026, 10, 13)
NOW = datetime(2026, 10, 13, 12, 30, tzinfo=KYIV)


def make_day(group: str = "57.1", day: date = DAY, off: range = range(18, 25)) -> ScheduleDay:
    slots = tuple(SlotState.OFF if i in off else SlotState.ON for i in range(SLOTS_PER_DAY))
    return ScheduleDay(group, day, DayStatus.SCHEDULE_APPLIES, slots, "yasno")


def make_address(chat_id: int, group: str = "57.1", bank: str | None = "right") -> Address:
    return Address(
        chat_id=chat_id,
        street_label="вул. Пчілки Олени",
        house_label="1",
        yasno_street_id_hint=450,
        group_key=group,
        bank=bank,
        resolved_at=NOW,
    )


def make_location(house: str = "1", group: str = "57.1", bank: str | None = "right") -> Location:
    return Location("вул. Пчілки Олени", house, 450, group, bank, NOW)


async def add(
    repo: Repo,
    chat_id: int,
    house: str = "1",
    group: str = "57.1",
    bank: str | None = "right",
    **options: object,
) -> Address:
    """Register the chat (if new) and add an address to it."""
    await repo.add_user(chat_id, NOW)
    address = await repo.add_address(chat_id, make_location(house, group, bank), **options)
    assert address is not None
    return address


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "svitlo.db"


@pytest.fixture
async def repo(db_path: Path):
    async with Database(db_path) as db:
        yield Repo(db)


async def test_schema_created_with_wal_and_user_version(db_path: Path) -> None:
    async with Database(db_path) as db:
        assert await db.user_version() == SCHEMA_VERSION
        async with db.conn.execute("PRAGMA journal_mode") as cur:
            assert (await cur.fetchone())[0] == "wal"
        async with db.conn.execute("PRAGMA foreign_keys") as cur:
            assert (await cur.fetchone())[0] == 1


async def test_migration_runs_twice_and_reopen_keeps_data(db_path: Path) -> None:
    async with Database(db_path) as db:
        await db.migrate()  # second run on an already-migrated DB is a no-op
        address = await add(Repo(db), 1)
    async with Database(db_path) as db:
        assert await db.user_version() == SCHEMA_VERSION
        assert await Repo(db).get_address(1, address.id) == replace(make_address(1), id=1)


async def test_schedule_day_round_trip(repo: Repo) -> None:
    day = make_day()
    assert await repo.get_schedule_day("57.1", DAY) is None
    assert await repo.upsert_schedule_day(day, NOW) is True
    assert await repo.get_schedule_day("57.1", DAY) == day
    stored = await repo.get_schedule_record("57.1", DAY)
    assert stored is not None
    assert stored.day == day
    assert stored.hash == day_hash(day)
    assert stored.fetched_at == NOW
    assert stored.fetched_at.tzinfo is KYIV  # read back in Kyiv time, not a fixed offset


async def test_upsert_schedule_day_reports_changes(repo: Repo) -> None:
    assert await repo.upsert_schedule_day(make_day(), NOW) is True
    later = NOW + timedelta(minutes=2)
    assert await repo.upsert_schedule_day(make_day(), later) is False
    # fetched_at is refreshed even without a change
    stored = await repo.get_schedule_record("57.1", DAY)
    assert stored is not None and stored.fetched_at == later
    changed = make_day(off=range(30, 34))
    assert await repo.upsert_schedule_day(changed, later) is True
    assert await repo.get_schedule_day("57.1", DAY) == changed
    # other groups and days are independent
    assert await repo.get_schedule_day("53.1", DAY) is None
    assert await repo.get_schedule_day("57.1", DAY + timedelta(days=1)) is None


async def test_prune_schedule_days(repo: Repo) -> None:
    await repo.upsert_schedule_day(make_day(day=DAY - timedelta(days=3)), NOW)
    await repo.upsert_schedule_day(make_day(), NOW)
    assert await repo.prune_schedule_days(before=DAY) == 1
    assert await repo.get_schedule_day("57.1", DAY) is not None


async def test_planned_day_round_trip(repo: Repo) -> None:
    day = make_day()
    assert await repo.get_planned_day("57.1", DAY) is None
    assert await repo.get_planned_record("57.1", DAY) is None
    assert await repo.upsert_planned_day(day, "yasno", NOW) is True
    assert await repo.get_planned_day("57.1", DAY) == day
    # Same slots from another source: not a change, but source and capture time follow
    later = NOW + timedelta(minutes=5)
    assert await repo.upsert_planned_day(day, "mirror", later) is False
    stored = await repo.get_planned_record("57.1", DAY)
    assert stored == StoredPlannedDay(replace(day, source="mirror"), day_hash(day), later)
    assert stored.captured_at.tzinfo is KYIV
    changed = make_day(off=range(30, 34))
    assert await repo.upsert_planned_day(changed, "yasno", later) is True
    assert await repo.get_planned_day("57.1", DAY) == changed
    # other groups and days are independent, and so is the live schedule
    assert await repo.get_planned_day("53.1", DAY) is None
    assert await repo.get_planned_day("57.1", DAY + timedelta(days=1)) is None
    assert await repo.get_schedule_day("57.1", DAY) is None


@pytest.mark.parametrize(
    "status", [s for s in DayStatus if s is not DayStatus.SCHEDULE_APPLIES], ids=str
)
async def test_planned_day_must_be_a_schedule(repo: Repo, status: DayStatus) -> None:
    with pytest.raises(ValueError, match="schedule_applies"):
        await repo.upsert_planned_day(replace(make_day(), status=status), "yasno", NOW)
    assert await repo.get_planned_day("57.1", DAY) is None


async def test_mark_delivered_dedupes(repo: Repo) -> None:
    await repo.add_user(1, NOW)
    await repo.add_user(2, NOW)
    assert await repo.mark_delivered("today:57.1:2026-10-13:abc", 1, NOW) is True
    assert await repo.mark_delivered("today:57.1:2026-10-13:abc", 1, NOW) is False
    assert await repo.mark_delivered("today:57.1:2026-10-13:abc", 2, NOW) is True
    assert await repo.mark_delivered("today:57.1:2026-10-13:def", 1, NOW) is True


async def test_all_addresses_recipients_and_groups_in_use_ordering(repo: Repo) -> None:
    for chat_id, group, bank in [
        (2, "57.1", "left"),
        (1, "57.1", "right"),
        (3, "53.1", "left"),
        (4, "57.1", None),
    ]:
        await add(repo, chat_id, group=group, bank=bank)
    await repo.add_user(5, NOW)  # no address
    await add(repo, 1, "2", "22.1")  # chat 1's second address

    # by position, then chat: the jobs go round-robin, one address per chat at a time
    everything = await repo.all_addresses()
    assert [(a.chat_id, a.position) for a in everything] == [(1, 1), (2, 1), (3, 1), (4, 1), (1, 2)]
    assert await repo.groups_in_use() == ["22.1", "53.1", "57.1"]
    assert [r.address.chat_id for r in await repo.recipients("57.1")] == [1, 2, 4]
    assert [r.address.chat_id for r in await repo.recipients("53.1")] == [3]
    assert await repo.recipients("1.1") == []
    assert [(r.address.chat_id, r.address.position) for r in await repo.recipients()] == [
        (1, 2),
        (1, 1),  # the primary comes last in its chat
        (2, 1),
        (3, 1),
        (4, 1),
    ]


async def test_users_and_settings(repo: Repo) -> None:
    assert await repo.add_user(1, NOW) is True
    assert await repo.add_user(1, NOW) is False
    assert await repo.get_settings(1) == {}
    await repo.set_settings(1, {"remind_minutes": 15})
    assert await repo.get_settings(1) == {"remind_minutes": 15}
    assert await repo.get_settings(42) is None


async def test_add_user_stores_the_language_only_on_insert(repo: Repo) -> None:
    assert await repo.add_user(1, NOW, language="ru") is True
    assert await repo.get_settings(1) == {"language": "ru"}
    assert await repo.add_user(1, NOW, language="uk") is False  # an existing row is kept
    assert await repo.get_settings(1) == {"language": "ru"}
    assert await repo.add_user(2, NOW) is True
    assert await repo.get_settings(2) == {}  # no language: still nothing stored
    with pytest.raises(ValueError):
        await repo.add_user(3, NOW, language="de")  # type: ignore[arg-type]
    assert await repo.get_settings(3) is None  # nothing was written
    assert [chat_id for chat_id, _ in await repo.all_users()] == [1, 2]


async def test_set_language_if_unset(repo: Repo) -> None:
    # a missing chat: no row is ever created
    assert await repo.set_language_if_unset(1, "ru") is False
    assert await repo.all_users() == []
    assert await repo.get_settings(1) is None

    # an unset row gets the language
    await repo.add_user(1, NOW)
    assert await repo.set_language_if_unset(1, "ru") is True
    assert await repo.get_settings(1) == {"language": "ru"}

    # a stored language is never overwritten
    assert await repo.set_language_if_unset(1, "uk") is False
    assert await repo.get_settings(1) == {"language": "ru"}

    # an invalid stored language counts as unset; other settings are kept
    await repo.add_user(2, NOW)
    await repo.set_settings(2, {"language": "de", "remind_on": 5})
    assert await repo.set_language_if_unset(2, "uk") is True
    assert await repo.get_settings(2) == {"language": "uk", "remind_on": 5}
    assert await repo.get_user_settings(2) == UserSettings(remind_on=5, language="uk")

    # an invalid language raises and writes nothing
    await repo.add_user(3, NOW)
    with pytest.raises(ValueError):
        await repo.set_language_if_unset(3, "de")  # type: ignore[arg-type]
    assert await repo.get_settings(3) == {}
    assert [chat_id for chat_id, _ in await repo.all_users()] == [1, 2, 3]


async def test_set_language_if_unset_and_settings_updates_do_not_lose_writes(
    repo: Repo,
) -> None:
    await repo.add_user(1, NOW)
    results = await asyncio.gather(
        repo.update_user_settings(1, remind_off=15),
        repo.set_language_if_unset(1, "ru"),
        repo.modify_user_settings(1, lambda s: replace(s, quiet_start=time(23), quiet_end=time(7))),
        repo.update_user_settings(1, show_possible=False),
        repo.set_language_if_unset(1, "uk"),  # too late: the language is already stored
    )
    assert results[1] is True and results[4] is False
    assert await repo.get_user_settings(1) == UserSettings(
        remind_off=15, quiet_start=time(23), quiet_end=time(7), show_possible=False, language="ru"
    )


async def test_all_users(repo: Repo) -> None:
    assert await repo.all_users() == []
    winter = datetime(2026, 12, 1, 9, 0, tzinfo=KYIV)
    await repo.add_user(2, winter)
    await repo.add_user(1, NOW)
    await repo.add_user(3, datetime(2026, 10, 13, 9, 30, tzinfo=UTC))  # stored as +00:00
    await repo.add_address(1, make_location())  # with or without an address
    users = await repo.all_users()
    assert users == [(1, NOW), (2, winter), (3, datetime(2026, 10, 13, 12, 30, tzinfo=KYIV))]
    assert all(created.tzinfo is KYIV for _, created in users)


async def test_address_save_update_and_constraints(repo: Repo) -> None:
    with pytest.raises(sqlite3.IntegrityError):  # FK: user must exist
        await repo.add_address(1, make_location())
    await repo.add_user(1, NOW)
    saved = await repo.add_address(1, make_location())
    assert saved == replace(make_address(1), id=1)
    later = NOW + timedelta(hours=6)
    assert await repo.update_group(saved.id, "53.1", later) is True
    assert await repo.set_bank(1, saved.id, "left") is True
    addr = await repo.get_address(1, saved.id)
    assert addr is not None
    assert (addr.group_key, addr.bank, addr.resolved_at) == ("53.1", "left", later)
    # a new location is stored in place
    again = await repo.update_location(1, saved.id, make_location(bank=None))
    assert again == await repo.get_address(1, saved.id) == replace(make_address(1, bank=None), id=1)
    with pytest.raises(sqlite3.IntegrityError):  # bank CHECK constraint
        await repo.update_location(1, saved.id, make_location(bank="middle"))
    with pytest.raises(sqlite3.IntegrityError):  # also for a new address
        await repo.add_address(1, make_location(bank="middle"))
    assert await repo.addresses_of(1) == [again]
    assert await repo.addresses_of(2) == []
    assert await repo.update_group(999, "1.1", later) is False  # no such address


async def test_source_state(repo: Repo) -> None:
    empty = await repo.get_source_state("yasno")
    assert empty == SourceState("yasno")
    await repo.record_source_failure("yasno", NOW, "timeout")
    await repo.record_source_failure("yasno", NOW, "blocked")
    state = await repo.get_source_state("yasno")
    assert (state.consecutive_failures, state.last_error, state.last_ok_at) == (2, "blocked", None)
    await repo.set_source_state(
        SourceState("yasno", consecutive_failures=2, stale_alert_sent=True, last_error="x")
    )
    ok_at = NOW + timedelta(minutes=5)
    await repo.record_source_ok("yasno", ok_at, etag='W/"abc"')
    state = await repo.get_source_state("yasno")
    assert state == SourceState(
        "yasno",
        etag='W/"abc"',
        last_ok_at=ok_at,
        last_attempt_at=ok_at,
        consecutive_failures=0,
        last_error=None,
        stale_alert_sent=False,
    )
    # A 304 keeps the stored ETag when none is passed
    await repo.record_source_ok("yasno", ok_at)
    assert (await repo.get_source_state("yasno")).etag == 'W/"abc"'


async def test_emergency_state(repo: Repo) -> None:
    assert await repo.get_emergency_state("kyiv") is None
    rec = EmergencyRecord("kyiv", True, "tg", NOW, None, "dtek_ua/4600")
    await repo.set_emergency_state(rec)
    assert await repo.get_emergency_state("kyiv") == rec
    closed = EmergencyRecord("kyiv", False, "tg", NOW, NOW + timedelta(hours=3), "dtek_ua/4601")
    await repo.set_emergency_state(closed)
    await repo.set_emergency_state(EmergencyRecord("left", True, "tg", NOW, None, None))
    assert await repo.all_emergency_states() == [
        closed,
        EmergencyRecord("left", True, "tg", NOW, None, None),
    ]


async def test_tg_feed_last_post_id(repo: Repo) -> None:
    assert await repo.get_last_post_id("dtek_ua") is None
    await repo.set_last_post_id("dtek_ua", 4601)
    await repo.set_last_post_id("dtek_ua", 4602)
    assert await repo.get_last_post_id("dtek_ua") == 4602


async def test_pin_record(repo: Repo) -> None:
    address = await add(repo, 1)  # a pin belongs to an address
    assert await repo.get_pin(address.id) is None
    assert await repo.save_pin(PinRecord(address.id, 1, 100, DAY, "h1"))
    assert await repo.save_pin(PinRecord(address.id, 1, 101, DAY + timedelta(days=1), "h2"))
    latest = PinRecord(address.id, 1, 101, DAY + timedelta(days=1), "h2")
    assert await repo.get_pin(address.id) == latest
    assert await repo.chat_pins(1) == [latest]
    assert await repo.delete_pin(address.id) is True
    assert await repo.get_pin(address.id) is None


async def test_pin_heading_and_kind_round_trip(repo: Repo) -> None:
    first, second = [await add(repo, chat_id) for chat_id in (1, 2)]
    # the defaults are what rows from schema v1 get
    plain = PinRecord(first.id, 1, 100, DAY, "h1")
    assert (plain.heading, plain.kind) == ("", "schedule")
    assert await repo.save_pin(plain)
    assert await repo.get_pin(first.id) == plain
    tomorrow = PinRecord(
        second.id, 2, 200, DAY, "h2", heading="📅 <b>График на завтра</b>", kind="tomorrow"
    )
    assert await repo.save_pin(tomorrow)
    assert await repo.get_pin(second.id) == tomorrow
    assert [await repo.chat_pins(1), await repo.chat_pins(2)] == [[plain], [tomorrow]]
    assert await repo.save_pin(replace(tomorrow, heading="", kind="schedule"))
    assert await repo.get_pin(second.id) == PinRecord(second.id, 2, 200, DAY, "h2")


async def test_pin_lang_round_trip(repo: Repo) -> None:
    first, second = [await add(repo, chat_id) for chat_id in (1, 2)]
    # every pin before schema v4 was rendered in Russian
    plain = PinRecord(first.id, 1, 100, DAY, "h1")
    assert plain.lang == "ru"
    assert await repo.save_pin(plain)
    uk = PinRecord(second.id, 2, 200, DAY, "h2", heading="📅 <b>Графік</b>", lang="uk")
    assert await repo.save_pin(uk)
    assert await repo.get_pin(first.id) == plain
    assert await repo.get_pin(second.id) == uk
    assert await repo.save_pin(replace(uk, lang="ru"))
    assert await repo.get_pin(second.id) == replace(uk, lang="ru")


# --- typed user settings ------------------------------------------------------

# Every field away from its default, and the JSON it is stored as.
EVERY_FIELD = UserSettings(
    remind_off=15,
    remind_on=0,
    remind_possible=False,
    schedule_mode=ScheduleMode.SCHEDULED,
    digest_times=(time(7), time(21, 30)),
    today_changes=False,
    tomorrow_mode=TomorrowMode.DIGEST,
    show_possible=False,
    notify_emergency=False,
    notify_accident_district=False,
    notify_accident_city=False,
    quiet_start=time(23),
    quiet_end=time(7),
    quiet_emergency_sound=True,
    mark_on="🟢",
    mark_off="🔴",
    mark_possible="🟡",
    schedule_view="outages",
    durations="all",
    language="ru",
)
EVERY_FIELD_JSON = {
    "remind_off": 15,
    "remind_on": 0,
    "remind_possible": False,
    "schedule_mode": "scheduled",
    "digest_times": ["07:00", "21:30"],
    "today_changes": False,
    "tomorrow_mode": "digest",
    "show_possible": False,
    "notify_emergency": False,
    "notify_accident_district": False,
    "notify_accident_city": False,
    "quiet_start": "23:00",
    "quiet_end": "07:00",
    "quiet_emergency_sound": True,
    "mark_on": "🟢",
    "mark_off": "🔴",
    "mark_possible": "🟡",
    "schedule_view": "outages",
    "durations": "all",
    "language": "ru",
}


def test_user_settings_defaults() -> None:
    s = UserSettings()
    assert (s.remind_off, s.remind_on, s.remind_possible) == (30, 30, True)
    assert (s.schedule_mode, s.digest_times, s.today_changes) == (ScheduleMode.INSTANT, (), True)
    assert (s.tomorrow_mode, s.show_possible) == (TomorrowMode.INSTANT, True)
    assert (s.notify_emergency, s.notify_accident_district, s.notify_accident_city) == (
        True,
        True,
        True,
    )
    assert (s.quiet_start, s.quiet_end, s.quiet_emergency_sound) == (None, None, False)
    assert (s.mark_on, s.mark_off, s.mark_possible) == (None, None, None)
    assert (s.schedule_view, s.durations) == ("day", "off")
    assert s.language is None  # not known yet
    assert s.to_json() == {}  # defaults are never written
    for raw in ({}, "{}", None):
        assert UserSettings.from_json(raw) == s


def test_settings_constants() -> None:
    assert REMIND_PRESETS == (5, 10, 15, 30, 60)
    assert (REMIND_MIN, REMIND_MAX, MAX_DIGEST_TIMES, MAX_MARK_UNITS) == (3, 240, 6, 8)
    assert REMIND_CHOICES == (5, 15, 30, 60)  # v2's single-reminder choices
    assert [m.value for m in ScheduleMode] == ["instant", "scheduled", "off"]
    assert [m.value for m in TomorrowMode] == ["instant", "digest", "off"]


def test_user_settings_fields_are_keyword_only() -> None:
    with pytest.raises(TypeError):
        UserSettings(15)  # type: ignore[misc]


def test_every_field_is_stored_under_its_name_and_round_trips() -> None:
    assert [f.name for f in fields(UserSettings)] == list(EVERY_FIELD_JSON)
    assert EVERY_FIELD.to_json() == EVERY_FIELD_JSON
    assert UserSettings.from_json(EVERY_FIELD_JSON) == EVERY_FIELD
    stored = json.dumps(EVERY_FIELD.to_json(), ensure_ascii=False)
    assert UserSettings.from_json(stored) == EVERY_FIELD


def test_to_json_writes_only_non_default_values() -> None:
    assert UserSettings(remind_on=5).to_json() == {"remind_on": 5}
    assert UserSettings(remind_on=30, show_possible=True, schedule_view="day").to_json() == {}
    assert UserSettings(quiet_start=time(23), quiet_end=time(7, 30)).to_json() == {
        "quiet_start": "23:00",
        "quiet_end": "07:30",
    }
    assert UserSettings(digest_times=(time(7, 5),), mark_off="🌑").to_json() == {
        "digest_times": ["07:05"],
        "mark_off": "🌑",
    }
    assert UserSettings(language="uk").to_json() == {"language": "uk"}


@pytest.mark.parametrize(
    ("raw", "off", "on"),
    [
        ({"remind_minutes": 15}, 15, 15),
        ({"remind_minutes": 60}, 60, 60),
        ({"remind_minutes": 15, "remind_on": 5}, 15, 5),
        ({"remind_minutes": 15, "remind_off": 0}, 0, 15),
        ({"remind_minutes": 5, "remind_on": 1000}, 5, 5),  # an invalid window takes the legacy
        ({"remind_minutes": 10}, 30, 30),  # never a v2 choice
        ({"remind_minutes": "15"}, 30, 30),
        ({"remind_minutes": True}, 30, 30),
        ({"remind_minutes": None}, 30, 30),
    ],
)
def test_legacy_remind_minutes_seeds_missing_windows(raw: dict, off: int, on: int) -> None:
    settings = UserSettings.from_json(raw)
    assert (settings.remind_off, settings.remind_on) == (off, on)
    assert "remind_minutes" not in settings.to_json()


def test_the_legacy_key_is_dropped_on_the_next_write() -> None:
    assert UserSettings.from_json({"remind_minutes": 15}).to_json() == {
        "remind_off": 15,
        "remind_on": 15,
    }
    assert UserSettings.from_json({"remind_minutes": 30, "show_possible": False}).to_json() == {
        "show_possible": False
    }


def test_the_pinned_switch_from_before_plan_6_is_ignored() -> None:
    # Migration V5 copied it onto the address (Address.pin); the settings drop it.
    assert UserSettings.from_json({"pinned": False}) == UserSettings()
    assert UserSettings.from_json('{"pinned": false, "remind_on": 5}').to_json() == {"remind_on": 5}


@pytest.mark.parametrize(
    "raw",
    [
        {"remind_off": 2},
        {"remind_off": 241},
        {"remind_off": -1},
        {"remind_off": "15"},
        {"remind_off": True},
        {"remind_off": 15.0},
        {"remind_off": None},
        {"remind_possible": "no"},
        {"remind_possible": 0},
        {"schedule_mode": "later"},
        {"schedule_mode": "SCHEDULED"},
        {"schedule_mode": 1},
        {"schedule_mode": None},
        {"digest_times": "07:00"},
        {"digest_times": {"07:00": True}},
        {"digest_times": None},
        {"today_changes": "yes"},
        {"tomorrow_mode": "never"},
        {"tomorrow_mode": ["digest"]},
        {"show_possible": 1},
        {"notify_emergency": None},
        {"notify_accident_district": 0},
        {"notify_accident_city": []},
        {"quiet_start": "25:00", "quiet_end": "07:00"},
        {"quiet_start": "23:00"},
        {"quiet_start": 23, "quiet_end": 7},
        {"quiet_start": "23:00", "quiet_end": "late"},
        {"quiet_start": "23:00:00", "quiet_end": "07:00"},
        {"quiet_emergency_sound": "true"},
        {"mark_on": ""},
        {"mark_on": " "},
        {"mark_on": "a b"},
        {"mark_on": "<b>"},
        {"mark_on": "&"},
        {"mark_on": "🟢" * 5},  # 10 UTF-16 units
        {"mark_on": "\x00"},
        '{"mark_on": "\\ud83d"}',  # stored JSON with a lone surrogate
        {"mark_on": 1},
        {"mark_on": "🟢", "mark_off": "🟢"},  # duplicate marks fall back together
        {"mark_on": "🟢", "mark_off": "🔴", "mark_possible": "🟢"},
        {"schedule_view": "week"},
        {"schedule_view": None},
        {"durations": "some"},
        {"durations": True},
        {"language": "de"},
        {"language": 5},
        {"language": "RU"},
        {"language": ["ru"]},
        {"unknown": 1},
        [1, 2],
        "not json",
        "[]",
        5,
    ],
    ids=repr,
)
def test_invalid_values_fall_back_per_field(raw: object) -> None:
    assert UserSettings.from_json(raw) == UserSettings()
    if isinstance(raw, dict):  # a valid neighbour is kept
        assert UserSettings.from_json({**raw, "remind_on": 5}) == UserSettings(remind_on=5)


def test_valid_custom_marks_are_kept() -> None:
    raw = {"mark_on": "☀️", "mark_off": "👨‍👩‍👧", "durations": "outages"}
    assert UserSettings.from_json(raw) == UserSettings(
        mark_on="☀️", mark_off="👨‍👩‍👧", durations="outages"
    )


def test_stored_digest_times_are_deduped_sorted_and_capped() -> None:
    raw = ["21:00", "07:00", "07:00", "bad", "25:00", 7, None, "7:00", "12:30"]
    raw += ["06:00", "09:00", "18:00", "23:59"]
    settings = UserSettings.from_json({"digest_times": raw})
    assert settings.digest_times == (time(6), time(7), time(9), time(12, 30), time(18), time(21))


@pytest.mark.parametrize(
    "changes",
    [
        {"remind_off": 2},
        {"remind_off": 241},
        {"remind_on": -1},
        {"remind_on": True},
        {"remind_on": "5"},
        {"remind_possible": 1},
        {"schedule_mode": "instant"},  # the enum, not its value
        {"tomorrow_mode": ScheduleMode.OFF},
        {"digest_times": [time(7)]},
        {"digest_times": (time(8), time(7))},
        {"digest_times": (time(7), time(7))},
        {"digest_times": tuple(time(h) for h in range(7))},
        {"digest_times": (time(7, 0, 30),)},
        {"digest_times": (time(7, tzinfo=UTC),)},
        {"digest_times": ("07:00",)},
        {"today_changes": None},
        {"show_possible": "yes"},
        {"notify_emergency": 1},
        {"quiet_start": "23:00"},
        {"quiet_end": time(7, 0, 1)},
        {"quiet_start": time(23, tzinfo=UTC)},
        {"quiet_emergency_sound": None},
        {"mark_on": ""},
        {"mark_on": " "},
        {"mark_on": "🟢 "},
        {"mark_on": "<"},
        {"mark_off": ">"},
        {"mark_possible": "&"},
        {"mark_on": "🟢" * 5},
        {"mark_on": "\n"},
        {"mark_on": "\x07"},
        {"mark_on": 1},
        {"mark_on": "🟢", "mark_off": "🟢"},
        {"mark_off": "🔴", "mark_possible": "🔴"},
        {"schedule_view": "week"},
        {"durations": "few"},
        {"language": "en"},
        {"language": "RU"},
        {"language": ""},
    ],
    ids=repr,
)
def test_invalid_construction_raises(changes: dict) -> None:
    with pytest.raises(ValueError):
        UserSettings(**changes)


def test_boundary_values_are_valid() -> None:
    UserSettings(remind_off=0, remind_on=REMIND_MIN)
    UserSettings(remind_off=REMIND_MAX, remind_on=0)
    UserSettings(digest_times=tuple(time(h, 5) for h in range(MAX_DIGEST_TIMES)))
    UserSettings(mark_on="👨‍👩‍👧", mark_off="☀️", mark_possible="1️⃣")  # 8, 2 and 3 units
    UserSettings(quiet_start=time(23), quiet_end=time(23))  # empty: never quiet


@pytest.mark.parametrize(
    ("mark", "valid"),
    [
        ("✅", True),
        ("☀️", True),
        ("👨‍👩‍👧", True),
        ("■", True),
        ("", False),
        (" ", False),
        ("a\tb", False),
        ("<", False),
        ("&", False),
        ("👨‍👩‍👧‍👦", False),  # 11 UTF-16 units
        ("\x1b", False),
        ("\ud83d", False),  # a lone surrogate
        (None, False),
        (1, False),
    ],
)
def test_valid_mark(mark: object, valid: bool) -> None:
    assert valid_mark(mark) is valid


def test_legacy_remind_minutes_alias_sets_and_reads_both_windows() -> None:
    # v2 callers (the reminder job, the old menu) still pass and read one value
    assert UserSettings(remind_minutes=60) == UserSettings(remind_off=60, remind_on=60)
    split = UserSettings(remind_off=10, remind_on=5)
    assert split.remind_minutes == 10
    assert UserSettings().remind_minutes == DEFAULT_REMIND_MINUTES
    assert replace(split, remind_minutes=15) == UserSettings(remind_off=15, remind_on=15)
    assert replace(split, show_possible=False) == UserSettings(
        remind_off=10, remind_on=5, show_possible=False
    )
    assert replace(split, remind_on=20) == UserSettings(remind_off=10, remind_on=20)
    assert replace(split, remind_minutes=15).to_json() == {"remind_off": 15, "remind_on": 15}
    with pytest.raises(ValueError):
        UserSettings(remind_minutes=1000)


async def test_get_user_settings(repo: Repo) -> None:
    assert await repo.get_user_settings(42) == UserSettings()  # no user row
    await repo.add_user(1, NOW)
    assert await repo.get_user_settings(1) == UserSettings()  # '{}'
    await repo.set_settings(1, {"remind_minutes": 15})  # what v2 stored
    assert await repo.get_user_settings(1) == UserSettings(remind_off=15, remind_on=15)
    await repo.set_settings(1, {"remind_minutes": "lots", "remind_on": 5})
    assert await repo.get_user_settings(1) == UserSettings(remind_on=5)


async def test_update_user_settings_creates_missing_user(repo: Repo) -> None:
    updated = await repo.update_user_settings(7, remind_on=15)
    assert updated == UserSettings(remind_on=15)
    assert await repo.get_user_settings(7) == UserSettings(remind_on=15)
    assert await repo.get_settings(7) == {"remind_on": 15}
    assert await repo.add_user(7, NOW) is False  # the row now exists


async def test_update_user_settings_merges_changes(repo: Repo) -> None:
    await repo.add_user(1, NOW)
    await repo.update_user_settings(1, remind_off=5)
    await repo.update_user_settings(1, quiet_start=time(23), quiet_end=time(7))
    expected = UserSettings(remind_off=5, quiet_start=time(23), quiet_end=time(7))
    assert await repo.get_user_settings(1) == expected
    assert await repo.get_settings(1) == {
        "remind_off": 5,
        "quiet_start": "23:00",
        "quiet_end": "07:00",
    }
    await repo.update_user_settings(1, quiet_start=None, quiet_end=None)
    assert await repo.get_user_settings(1) == UserSettings(remind_off=5)
    address = await add(repo, 1)  # the address survives settings writes
    await repo.update_user_settings(1, remind_off=60)
    assert await repo.get_address(1, address.id) == address


async def test_update_user_settings_accepts_the_legacy_remind_minutes(repo: Repo) -> None:
    stored = await repo.update_user_settings(1, remind_on=5)
    assert stored.remind_minutes == 30
    stored = await repo.update_user_settings(1, remind_minutes=15)
    assert stored == UserSettings(remind_off=15, remind_on=15)
    assert await repo.get_settings(1) == {"remind_off": 15, "remind_on": 15}


async def test_update_user_settings_rejects_bad_changes(repo: Repo) -> None:
    await repo.add_user(1, NOW)
    with pytest.raises(ValueError):
        await repo.update_user_settings(1, remind_off=1000)
    with pytest.raises(TypeError):
        await repo.update_user_settings(1, colour="red")
    assert await repo.get_settings(1) == {}


async def test_concurrent_settings_updates_all_persist(repo: Repo) -> None:
    await repo.add_user(1, NOW)
    await asyncio.gather(
        repo.update_user_settings(1, remind_off=15),
        repo.update_user_settings(1, quiet_start=time(23), quiet_end=time(7)),
        repo.update_user_settings(1, show_possible=False),
        repo.update_user_settings(1, digest_times=(time(7), time(21))),
    )
    assert await repo.get_user_settings(1) == UserSettings(
        remind_off=15,
        quiet_start=time(23),
        quiet_end=time(7),
        show_possible=False,
        digest_times=(time(7), time(21)),
    )


async def test_a_settings_write_drops_the_pinned_switch_from_before_plan_6(repo: Repo) -> None:
    await repo.add_user(1, NOW)
    await repo.set_settings(1, {"pinned": False, "remind_on": 5})
    assert await repo.get_user_settings(1) == UserSettings(remind_on=5)
    await repo.modify_user_settings(1, lambda settings: replace(settings, remind_off=15))
    assert await repo.get_settings(1) == {"remind_off": 15, "remind_on": 5}


async def test_modify_user_settings(repo: Repo) -> None:
    seen: list[UserSettings] = []

    def set_quiet(settings: UserSettings) -> UserSettings:
        seen.append(settings)
        return replace(settings, quiet_start=time(22), quiet_end=time(7))

    # it sees the stored settings and shares the lock with update_user_settings
    await asyncio.gather(
        repo.update_user_settings(1, remind_on=60), repo.modify_user_settings(1, set_quiet)
    )
    assert seen == [UserSettings(remind_on=60)]
    expected = UserSettings(remind_on=60, quiet_start=time(22), quiet_end=time(7))
    assert await repo.get_user_settings(1) == expected
    # the user row is created when missing, and the stored settings are returned
    assert await repo.modify_user_settings(5, set_quiet) == UserSettings(
        quiet_start=time(22), quiet_end=time(7)
    )
    assert await repo.get_settings(5) == {"quiet_start": "22:00", "quiet_end": "07:00"}

    def broken(settings: UserSettings) -> UserSettings:
        return replace(settings, remind_on=7000)

    with pytest.raises(ValueError):
        await repo.modify_user_settings(1, broken)
    assert await repo.get_user_settings(1) == expected


async def test_unmark_delivered(repo: Repo) -> None:
    assert await repo.mark_delivered("remind:1:2026-10-13:18:off", 1, NOW) is True
    assert await repo.mark_delivered("remind:1:2026-10-13:18:off", 2, NOW) is True
    assert await repo.unmark_delivered("remind:1:2026-10-13:18:off", 1) is True
    assert await repo.unmark_delivered("remind:1:2026-10-13:18:off", 1) is False
    # only that chat's mark is removed, so it can be delivered again
    assert await repo.mark_delivered("remind:1:2026-10-13:18:off", 1, NOW) is True
    assert await repo.mark_delivered("remind:1:2026-10-13:18:off", 2, NOW) is False


async def test_prune_deliveries_compares_real_time(repo: Repo) -> None:
    # On 2026-10-25 Kyiv lives 03:00-04:00 twice: first at +03:00, then at +02:00. The
    # stored strings then sort differently from the moments they name.
    cutoff = datetime(2026, 10, 25, 3, 10, fold=1, tzinfo=KYIV)  # 01:10 UTC
    sent = {
        "old": datetime(2026, 10, 18, 12, 0, tzinfo=KYIV),
        "first 03:50": datetime(2026, 10, 25, 3, 50, tzinfo=KYIV),  # 00:50 UTC: older
        "at cutoff": cutoff,
        "second 03:20": datetime(2026, 10, 25, 3, 20, fold=1, tzinfo=KYIV),  # 01:20 UTC
        "new": datetime(2026, 10, 25, 12, 0, tzinfo=KYIV),
    }
    for key, sent_at in sent.items():
        assert await repo.mark_delivered(key, 1, sent_at) is True
    assert await repo.mark_delivered("old", 2, sent["new"]) is True  # per chat
    assert await repo.prune_deliveries(cutoff) == 2
    # a pruned mark can be recorded again; a kept one is still there
    for key in sent:
        assert await repo.mark_delivered(key, 1, NOW) is (key in ("old", "first 03:50"))
    assert await repo.mark_delivered("old", 2, NOW) is False


# --- history (append-only) ------------------------------------------------------

POST = HistoryEvent(
    HistoryKind.TG_POST,
    NOW,
    "tg",
    scope="kyiv",
    ref="dtek_ua/4600",
    payload={"class": "emergency_on", "districts": [], "partial": False, "stale": False},
    key="tg:dtek_ua/4600",
)
START = HistoryEvent(HistoryKind.BOT_START, NOW, "bot", payload={"yasno_last_ok_at": None})


def query(path: Path, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(path)) as raw:
        return raw.execute(sql).fetchall()


def test_history_kinds() -> None:
    assert [k.value for k in HistoryKind] == [
        "tg_post",
        "emergency_on",
        "emergency_off",
        "emergency_unclear",
        "source_down",
        "source_up",
        "bot_start",
        "air_alert_on",
        "air_alert_off",
        "air_alert_change",
        "dtek_outage",  # v8: DTEK per-house records, history rows
        "dtek_coverage",
        "dtek_poll",
    ]
    assert HistoryEvent(HistoryKind.BOT_START, NOW, "bot") == HistoryEvent(
        HistoryKind.BOT_START, NOW, "bot", scope=None, ref=None, payload={}, key=None
    )


async def test_record_versions_inserts_only_new_content(repo: Repo) -> None:
    days = [make_day(), make_day("53.1"), make_day(day=DAY + timedelta(days=1))]
    assert await repo.record_versions(days, NOW) == 3
    assert await repo.record_versions(days, NOW + timedelta(minutes=2)) == 0
    assert await repo.record_versions([], NOW) == 0
    assert await repo.schedule_versions() == [
        ScheduleVersion(d, day_hash(d), NOW, None, "live") for d in days
    ]
    assert await repo.history_counts() == (3, 0)


async def test_record_versions_keeps_every_flip_in_id_order(repo: Repo) -> None:
    a, b = make_day(), make_day(off=range(30, 34))
    for minutes, day in enumerate([a, b, b, a]):
        await repo.record_versions([day], NOW + timedelta(minutes=minutes))
    versions = await repo.schedule_versions("57.1", DAY, "yasno")
    assert [(v.day, v.hash, v.seen_at) for v in versions] == [
        (a, day_hash(a), NOW),
        (b, day_hash(b), NOW + timedelta(minutes=1)),
        (a, day_hash(a), NOW + timedelta(minutes=3)),
    ]


async def test_record_versions_streams_are_independent(repo: Repo) -> None:
    day = make_day()
    mirror = replace(day, source="mirror")
    assert await repo.record_versions([day], NOW) == 1
    assert await repo.record_versions([mirror], NOW) == 1  # same content, other source
    assert await repo.record_versions([make_day("53.1")], NOW) == 1
    assert await repo.record_versions([make_day(day=DAY + timedelta(days=1))], NOW) == 1
    # a change in one stream leaves the heads of the others alone
    changed = make_day(off=range(30, 34))
    assert await repo.record_versions([changed, mirror, make_day("53.1")], NOW) == 1
    assert [v.day for v in await repo.schedule_versions(source="mirror")] == [mirror]
    assert [v.day for v in await repo.schedule_versions("57.1", DAY, "yasno")] == [day, changed]
    assert len(await repo.schedule_versions("57.1")) == 4
    assert len(await repo.schedule_versions(day=DAY)) == 4
    assert await repo.schedule_versions("1.1") == []


async def test_live_version_equal_to_the_seeded_head_adds_nothing(
    repo: Repo, db_path: Path
) -> None:
    day = make_day()
    with closing(sqlite3.connect(db_path)) as raw:  # as migration V3 seeds it
        raw.execute(
            "INSERT INTO schedule_versions "
            "(source, group_key, day, status, slots, hash, seen_at, origin) "
            "VALUES ('yasno', '57.1', ?, 'schedule_applies', ?, ?, ?, 'seed')",
            (
                DAY.isoformat(),
                ",".join(s.value for s in day.slots),
                day_hash(day),
                NOW.isoformat(),
            ),
        )
        raw.commit()
    later = NOW + timedelta(hours=1)
    assert await repo.record_versions([day], later) == 0
    assert await repo.record_versions([make_day(off=range(30, 34))], later) == 1
    assert [(v.origin, v.seen_at) for v in await repo.schedule_versions()] == [
        ("seed", NOW),
        ("live", later),
    ]


async def test_record_versions_source_update_times(repo: Repo) -> None:
    stamp = datetime(2026, 10, 13, 9, 15, tzinfo=KYIV)
    days = [make_day("57.1"), make_day("53.1")]
    # per group (YASNO's updatedOn): a group missing from the map gets none
    assert await repo.record_versions(days, NOW, {"57.1": stamp}) == 2
    # one stamp for every day (the mirror's fact.update)
    mirror = [replace(d, source="mirror") for d in days]
    assert await repo.record_versions(mirror, NOW, stamp) == 2
    assert {
        (v.day.source, v.day.group_key): v.source_updated_at for v in await repo.schedule_versions()
    } == {
        ("yasno", "57.1"): stamp,
        ("yasno", "53.1"): None,
        ("mirror", "57.1"): stamp,
        ("mirror", "53.1"): stamp,
    }


async def test_record_versions_times_come_back_in_kyiv_time(repo: Repo) -> None:
    seen = datetime(2026, 10, 13, 9, 30, tzinfo=UTC)
    updated = datetime(2026, 10, 13, 9, 0, tzinfo=UTC)
    await repo.record_versions([make_day()], seen, {"57.1": updated})
    (version,) = await repo.schedule_versions()
    assert (version.seen_at, version.source_updated_at) == (seen, updated)
    assert version.seen_at.tzinfo is KYIV
    assert version.source_updated_at is not None and version.source_updated_at.tzinfo is KYIV


async def test_concurrent_record_versions_insert_each_version_once(repo: Repo) -> None:
    a, b, c = make_day("57.1"), make_day("53.1"), make_day("1.1")
    # Both start with the same day, so their head checks race on it
    counts = await asyncio.gather(
        repo.record_versions([a, b], NOW), repo.record_versions([a, c, b], NOW)
    )
    assert sum(counts) == 3
    assert sorted(v.day.group_key for v in await repo.schedule_versions()) == [
        "1.1",
        "53.1",
        "57.1",
    ]


async def test_record_events_dedupes_by_key(repo: Repo) -> None:
    assert await repo.record_events([POST], NOW) == 1
    # the same key again is ignored, whatever else differs
    assert await repo.record_events([POST, replace(POST, payload={"class": "x"})], NOW) == 0
    # without a key every event is kept
    assert await repo.record_events([START, START], NOW) == 2
    assert await repo.record_events([START], NOW + timedelta(minutes=1)) == 1
    assert await repo.record_events([], NOW) == 0
    assert await repo.history_events() == [
        StoredEvent(POST, NOW),
        StoredEvent(START, NOW),
        StoredEvent(START, NOW),
        StoredEvent(START, NOW + timedelta(minutes=1)),
    ]
    assert [e.event for e in await repo.history_events(HistoryKind.BOT_START)] == [START] * 3
    assert await repo.history_events(HistoryKind.SOURCE_UP) == []
    assert await repo.history_counts() == (0, 4)


async def test_record_events_payload_round_trips_cyrillic(repo: Repo, db_path: Path) -> None:
    accident = replace(
        POST,
        ref="dtek_ua/4610",
        key="tg:dtek_ua/4610",
        payload={"districts": ["Дарницький", "Деснянський"], "class": "district_accident"},
    )
    await repo.record_events([accident], NOW)
    assert await repo.history_events() == [StoredEvent(accident, NOW)]
    # stored readable and with sorted keys
    assert query(db_path, "SELECT payload FROM history_events") == [
        ('{"class": "district_accident", "districts": ["Дарницький", "Деснянський"]}',)
    ]


async def test_record_events_day_is_the_kyiv_date(repo: Repo, db_path: Path) -> None:
    late = datetime(2026, 10, 16, 22, 30, tzinfo=UTC)  # 01:30 on Oct 17 in Kyiv
    await repo.record_events([HistoryEvent(HistoryKind.EMERGENCY_ON, late, "tg", "kyiv")], NOW)
    assert query(db_path, "SELECT day, at, seen_at, dedupe_key FROM history_events") == [
        ("2026-10-17", late.isoformat(), NOW.isoformat(), None)
    ]
    ((stored, seen_at),) = [(e.event, e.seen_at) for e in await repo.history_events()]
    assert (stored.at, seen_at) == (late, NOW)
    assert stored.at.tzinfo is KYIV


async def test_source_down_and_up_are_recorded_once_per_episode(repo: Repo) -> None:
    long_error = "HTTP 502: " + "x" * 300
    await repo.record_source_failure("yasno", NOW, long_error)
    await repo.record_source_failure("yasno", NOW + timedelta(minutes=2), "timeout")
    assert await repo.history_events() == [
        StoredEvent(
            HistoryEvent(
                HistoryKind.SOURCE_DOWN,
                NOW,
                "yasno",
                payload={"error": long_error[:200], "last_ok_at": None},
            ),
            NOW,
        )
    ]
    state = await repo.get_source_state("yasno")
    assert (state.consecutive_failures, state.last_error) == (2, "timeout")

    ok_at = NOW + timedelta(minutes=5)
    await repo.record_source_ok("yasno", ok_at)
    assert await repo.history_events(HistoryKind.SOURCE_UP) == [
        StoredEvent(
            HistoryEvent(
                HistoryKind.SOURCE_UP, ok_at, "yasno", payload={"failures": 2, "last_ok_at": None}
            ),
            ok_at,
        )
    ]
    assert (await repo.get_source_state("yasno")).consecutive_failures == 0

    # an ok with no failures before it records nothing, for a known or a new source
    await repo.record_source_ok("yasno", ok_at + timedelta(minutes=2))
    await repo.record_source_ok("mirror", ok_at)
    assert await repo.history_counts() == (0, 2)

    # the next episode carries the last success, and sources keep their own episodes
    again = ok_at + timedelta(minutes=4)
    await repo.record_source_failure("yasno", again, "blocked")
    await repo.record_source_failure("tg", again, "timeout")
    downs = await repo.history_events(HistoryKind.SOURCE_DOWN)
    assert [(e.event.source, e.event.payload) for e in downs[1:]] == [
        ("yasno", {"error": "blocked", "last_ok_at": (ok_at + timedelta(minutes=2)).isoformat()}),
        ("tg", {"error": "timeout", "last_ok_at": None}),
    ]


async def test_history_counts(repo: Repo) -> None:
    assert await repo.history_counts() == (0, 0)
    await repo.record_versions([make_day(), make_day("53.1")], NOW)
    await repo.record_events([START], NOW)
    assert await repo.history_counts() == (2, 1)


async def test_schedule_versions_of_a_day_range(repo: Repo) -> None:
    days = [DAY + timedelta(days=n) for n in range(4)]  # Oct 13..16
    for n, day in enumerate(reversed(days)):  # ids run against the day order
        at = NOW + timedelta(minutes=n)
        await repo.record_versions([make_day("57.1", day), make_day("53.1", day)], at)
        await repo.record_versions([replace(make_day("57.1", day), source="mirror")], at)
    first, last = days[1], days[2]
    found = await repo.schedule_versions(since=first, until=last)
    # inclusive at both ends, in id order (Oct 15 was recorded before Oct 14)
    assert [(v.day.day, v.day.group_key, v.day.source) for v in found] == [
        (last, "57.1", "yasno"),
        (last, "53.1", "yasno"),
        (last, "57.1", "mirror"),
        (first, "57.1", "yasno"),
        (first, "53.1", "yasno"),
        (first, "57.1", "mirror"),
    ]
    assert [v.day.day for v in await repo.schedule_versions(since=last)] == [
        days[3],
        days[3],
        days[3],
        last,
        last,
        last,
    ]
    assert [v.day.day for v in await repo.schedule_versions(until=days[0])] == [days[0]] * 3
    # combines with the stream filters, by keyword or by position
    assert [
        (v.day.day, v.day.group_key)
        for v in await repo.schedule_versions(source="yasno", since=first, until=last)
    ] == [(last, "57.1"), (last, "53.1"), (first, "57.1"), (first, "53.1")]
    assert [
        v.day.day for v in await repo.schedule_versions("57.1", None, "mirror", since=first)
    ] == [days[3], last, first]
    assert await repo.schedule_versions(group_key="57.1", day=first, source="yasno") == [
        v for v in found if (v.day.group_key, v.day.day, v.day.source) == ("57.1", first, "yasno")
    ]
    assert await repo.schedule_versions(since=last, until=first) == []


async def test_history_events_between_is_half_open_and_compares_moments(repo: Repo) -> None:
    # On 2026-10-25 Kyiv lives 03:00-04:00 twice: first at +03:00, then at +02:00.
    first_0330 = datetime(2026, 10, 25, 3, 30, tzinfo=KYIV)  # 00:30 UTC
    second_0310 = datetime(2026, 10, 25, 3, 10, fold=1, tzinfo=KYIV)  # 01:10 UTC
    start = datetime(2026, 10, 25, 1, 0, tzinfo=UTC)
    end = datetime(2026, 10, 25, 2, 0, tzinfo=UTC)
    events = [
        HistoryEvent(HistoryKind.SOURCE_DOWN, first_0330, "mirror"),
        HistoryEvent(HistoryKind.SOURCE_UP, second_0310, "mirror"),
        HistoryEvent(HistoryKind.BOT_START, start.astimezone(KYIV), "bot"),
        HistoryEvent(HistoryKind.SOURCE_DOWN, end.astimezone(KYIV), "yasno"),
    ]
    await repo.record_events(events, NOW)
    # the second's string sorts before the first's, but only the moments count
    assert second_0310.isoformat() < first_0330.isoformat()
    found = await repo.history_events_between(start, end)
    assert [e.event for e in found] == [events[1], events[2]]  # start in, end out, id order
    assert [
        e.event for e in await repo.history_events_between(start, end, HistoryKind.SOURCE_UP)
    ] == [events[1]]
    assert await repo.history_events_between(start, end, HistoryKind.TG_POST) == []
    whole_day = await repo.history_events_between(
        datetime(2026, 10, 25, tzinfo=KYIV), datetime(2026, 10, 26, tzinfo=KYIV)
    )
    assert [e.event for e in whole_day] == events


async def test_history_readers_skip_unknown_kinds(
    repo: Repo, db_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    await repo.record_events([START], NOW)
    with closing(sqlite3.connect(db_path)) as raw:  # a kind no code knows, as a rollback leaves
        raw.execute(
            "INSERT INTO history_events (kind, at, day, seen_at, source) "
            "VALUES ('zz_retired_kind', ?, ?, ?, 'zz')",
            (NOW.isoformat(), DAY.isoformat(), NOW.isoformat()),
        )
        raw.commit()
    await repo.record_events([POST], NOW)
    with caplog.at_level(logging.DEBUG, logger="svitlo.storage.repo"):
        everything = await repo.history_events()
        between = await repo.history_events_between(NOW, NOW + timedelta(seconds=1))
    assert everything == between == [StoredEvent(START, NOW), StoredEvent(POST, NOW)]
    skipped = [r for r in caplog.records if "zz_retired_kind" in r.getMessage()]
    assert len(skipped) == 2
    assert {r.levelno for r in skipped} == {logging.DEBUG}
    assert skipped[0].getMessage() == "History event 2 of unknown kind 'zz_retired_kind' skipped"
    assert await repo.history_counts() == (0, 3)


@pytest.mark.parametrize("table", ["schedule_versions", "history_events"])
async def test_history_writes_never_raise(
    db_path: Path, caplog: pytest.LogCaptureFixture, table: str
) -> None:
    async with Database(db_path) as db:
        repo = Repo(db)
        await db.conn.execute(f"DROP TABLE {table}")
        await db.conn.commit()
        with caplog.at_level(logging.WARNING, logger="svitlo.storage.repo"):
            if table == "schedule_versions":
                assert await repo.record_versions([make_day(), make_day("53.1")], NOW) == 0
            else:
                assert await repo.record_events([POST, START], NOW) == 0
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warnings) == 1
        assert "History not recorded" in warnings[0].getMessage()
        assert table in warnings[0].getMessage()  # the error names what broke


@pytest.mark.parametrize("table", ["schedule_versions", "history_events"])
async def test_failed_history_write_rolls_nothing_back(
    db_path: Path, caplog: pytest.LogCaptureFixture, table: str
) -> None:
    async with Database(db_path) as db:
        repo = Repo(db)
        await db.conn.execute(f"DROP TABLE {table}")
        await db.conn.commit()
        # Another coroutine's write on the shared connection, executed but not committed
        await db.conn.execute(
            "INSERT INTO users (chat_id, created_at) VALUES (7, ?)", (NOW.isoformat(),)
        )
        if table == "schedule_versions":
            assert await repo.record_versions([make_day()], NOW) == 0
            assert await repo.record_events([POST], NOW) == 1  # the other table still works
        else:
            assert await repo.record_events([POST], NOW) == 0
            assert await repo.record_versions([make_day()], NOW) == 1
        # Source health still works when its event cannot be written
        await repo.record_source_failure("yasno", NOW, "timeout")
        await repo.record_source_failure("yasno", NOW, "timeout")
        assert (await repo.get_source_state("yasno")).consecutive_failures == 2
        await repo.upsert_schedule_day(make_day(), NOW)
        # Seen from a second connection: every write is committed, none was undone
        assert query(db_path, "SELECT chat_id FROM users") == [(7,)]
        assert query(db_path, "SELECT consecutive_failures FROM source_state") == [(2,)]
        assert query(db_path, "SELECT group_key, day FROM schedule_days") == [
            ("57.1", DAY.isoformat())
        ]
    assert "History not recorded" in caplog.text


def test_history_tables_are_never_updated_or_deleted() -> None:
    source = inspect.getsource(repo_module)
    assert re.search(r"INSERT INTO schedule_versions", source)
    assert re.search(r"INSERT OR IGNORE INTO history_events", source)
    assert not re.search(
        r"(UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+(schedule_versions|history_events)",
        source,
        re.IGNORECASE,
    )
    assert not [n for n in dir(Repo) if re.search(r"(prune|delete|update).*(version|event)", n)]


def test_addresses_and_users_are_never_replaced() -> None:
    """REPLACE deletes the old row first, which would cascade: an address takes its pin
    with it, and a user takes every address and pin."""
    source = inspect.getsource(repo_module)
    assert not re.search(r"REPLACE\s+INTO\s+(addresses|users)\b", source, re.IGNORECASE)
    assert not re.search(r"INSERT\s+OR\s+REPLACE\s+INTO\s+pinned\b", source, re.IGNORECASE)


# --- multiple addresses (schema v5) ---------------------------------------------


async def test_add_address_appends_up_to_the_limit(repo: Repo) -> None:
    assert MAX_ADDRESSES == 5
    await repo.add_user(1, NOW)
    added = [await repo.add_address(1, make_location(str(n))) for n in range(1, 6)]
    assert all(a is not None for a in added)
    assert [a.id for a in added] == [1, 2, 3, 4, 5]
    assert all(a < b for a, b in pairwise(a.position for a in added))  # in add order
    # the defaults: the default name (None), notifications and the pin on
    assert added[0] == replace(make_address(1), id=1, position=1)
    assert (added[0].name, added[0].notify, added[0].pin) == (None, True, True)
    assert added[0].location == make_location("1")

    assert await repo.add_address(1, make_location("6")) is None  # the limit
    assert [a.id for a in await repo.addresses_of(1)] == [1, 2, 3, 4, 5]
    assert (await add(repo, 2)).position == 1  # another chat counts its own


async def test_concurrent_adds_store_no_more_than_the_limit(repo: Repo) -> None:
    await repo.add_user(1, NOW)
    results = await asyncio.gather(
        *(repo.add_address(1, make_location(str(n))) for n in range(MAX_ADDRESSES + 1))
    )
    assert sum(r is not None for r in results) == MAX_ADDRESSES
    assert len(await repo.addresses_of(1)) == MAX_ADDRESSES


async def test_an_address_needs_a_user(repo: Repo) -> None:
    with pytest.raises(sqlite3.IntegrityError):  # FK: callers add the user first
        await repo.add_address(1, make_location())
    assert await repo.addresses_of(1) == []


async def test_a_new_address_goes_after_the_highest_position(repo: Repo) -> None:
    first, middle, last = [await add(repo, 1, house) for house in ("1", "2", "3")]
    assert await repo.delete_address(1, middle.id)
    added = await add(repo, 1, "4")
    assert added.position == last.position + 1
    assert [a.id for a in await repo.addresses_of(1)] == [first.id, last.id, added.id]


async def test_ids_are_never_reused(repo: Repo) -> None:
    await add(repo, 1, "1")
    newest = await add(repo, 1, "2")
    assert await repo.delete_address(1, newest.id)
    assert (await add(repo, 1, "3")).id == newest.id + 1  # AUTOINCREMENT


async def test_update_location_keeps_the_identity_flags_and_pin(repo: Repo) -> None:
    first = await add(repo, 1, "1")
    second = await add(repo, 1, "2", name="Работа")
    assert await repo.set_address_notify(1, second.id, False)
    assert await repo.set_address_pin(1, second.id, False)
    pin = PinRecord(second.id, 1, 200, DAY, "h2")
    assert await repo.save_pin(pin)
    moved = Location("вул. Українки Лесі", "5", 900, "53.1", None, NOW + timedelta(hours=1))

    updated = await repo.update_location(1, second.id, moved)

    expected = replace(
        second,
        **{f.name: getattr(moved, f.name) for f in fields(Location)},
        notify=False,
        pin=False,
    )
    assert updated == expected
    assert updated.location == moved
    assert (updated.id, updated.position, updated.name) == (second.id, second.position, "Работа")
    assert await repo.get_address(1, second.id) == expected
    assert await repo.get_pin(second.id) == pin  # the pin row survives
    assert await repo.get_address(1, first.id) == first
    assert await repo.update_location(1, 999, moved) is None  # gone


async def test_another_chats_address_is_out_of_reach(repo: Repo) -> None:
    await add(repo, 1, "1")
    mine = await add(repo, 1, "2", name="Работа")
    assert await repo.save_pin(PinRecord(mine.id, 1, 100, DAY, "h1"))
    theirs = await add(repo, 2, "9", "53.1")

    assert await repo.get_address(2, mine.id) is None
    assert await repo.update_location(2, mine.id, make_location("7", "22.1")) is None
    assert await repo.set_bank(2, mine.id, "left") is False
    assert await repo.rename_address(2, mine.id, "Чужое") is False
    assert await repo.set_address_notify(2, mine.id, False) is False
    assert await repo.set_address_pin(2, mine.id, False) is False
    assert await repo.make_primary(2, mine.id) is False
    assert await repo.delete_address(2, mine.id) is False
    assert await repo.save_pin(PinRecord(mine.id, 2, 999, DAY, "forged")) is False

    assert await repo.get_address(1, mine.id) == mine  # nothing changed
    assert await repo.get_pin(mine.id) == PinRecord(mine.id, 1, 100, DAY, "h1")
    assert await repo.addresses_of(2) == [theirs]


async def test_name_notify_and_pin_round_trip(repo: Repo) -> None:
    address = await add(repo, 1)
    assert address.name is None  # the default name
    assert await repo.rename_address(1, address.id, "Дача 🏡 у мамы")
    assert (await repo.get_address(1, address.id)).name == "Дача 🏡 у мамы"  # as given
    assert await repo.rename_address(1, address.id, "DACHA")
    assert (await repo.get_address(1, address.id)).name == "DACHA"

    assert await repo.set_address_notify(1, address.id, False)
    assert await repo.set_address_pin(1, address.id, False)
    stored = await repo.get_address(1, address.id)
    assert (stored.notify, stored.pin) == (False, False)
    assert await repo.set_address_notify(1, address.id, True)
    assert await repo.set_address_pin(1, address.id, True)
    stored = await repo.get_address(1, address.id)
    assert (stored.notify, stored.pin) == (True, True)
    assert await repo.set_bank(1, address.id, None)
    assert (await repo.get_address(1, address.id)).bank is None


async def test_an_empty_name_is_refused_before_any_write(repo: Repo, db_path: Path) -> None:
    await repo.add_user(1, NOW)
    with pytest.raises(ValueError):
        await repo.add_address(1, make_location(), name="")
    with pytest.raises(ValueError):
        await repo.add_address(1, make_location(), name=5)  # type: ignore[arg-type]
    assert await repo.addresses_of(1) == []

    address = await add(repo, 1, name="Дом")
    with pytest.raises(ValueError):
        await repo.rename_address(1, address.id, "")
    assert (await repo.get_address(1, address.id)).name == "Дом"

    # the table refuses an empty name too
    with closing(sqlite3.connect(db_path)) as raw, pytest.raises(sqlite3.IntegrityError):
        raw.execute(
            "INSERT INTO addresses (chat_id, position, name, street_label, house_label, "
            "group_key, resolved_at) VALUES (1, 9, '', 's', 'h', '57.1', ?)",
            (NOW.isoformat(),),
        )


async def test_make_primary_puts_an_address_first(repo: Repo) -> None:
    first, second, third = [await add(repo, 1, house) for house in ("1", "2", "3")]
    other = await add(repo, 2)

    assert await repo.make_primary(1, third.id) is True
    assert [a.id for a in await repo.addresses_of(1)] == [third.id, first.id, second.id]
    assert (await repo.addresses_of(1))[0].id == third.id
    # already primary, or another chat's: False, and nothing moves
    assert await repo.make_primary(1, third.id) is False
    assert await repo.make_primary(2, second.id) is False
    assert await repo.make_primary(1, 999) is False
    assert [a.id for a in await repo.addresses_of(1)] == [third.id, first.id, second.id]
    assert await repo.addresses_of(2) == [other]

    # positions may go to zero and below; a new address still goes last
    assert await repo.make_primary(1, second.id) is True
    assert min(a.position for a in await repo.addresses_of(1)) < 0
    fourth = await add(repo, 1, "4")
    assert [a.id for a in await repo.addresses_of(1)] == [
        second.id,
        third.id,
        first.id,
        fourth.id,
    ]
    # the recipients list the primary last in its chat
    ordered = [r.address.id for r in await repo.recipients() if r.address.chat_id == 1]
    assert ordered == [fourth.id, first.id, third.id, second.id]


async def test_delete_address_cascades_its_pin_and_promotes_the_next(repo: Repo) -> None:
    first = await add(repo, 1, "1")
    second = await add(repo, 1, "2")
    assert await repo.save_pin(PinRecord(first.id, 1, 100, DAY, "h1"))

    assert await repo.delete_address(1, first.id) is True
    assert await repo.get_pin(first.id) is None
    assert await repo.get_address(1, first.id) is None
    assert await repo.addresses_of(1) == [second]  # promoted with no write
    assert await repo.delete_address(1, first.id) is False  # gone already

    assert await repo.delete_address(1, second.id) is True  # the last one may go too
    assert await repo.addresses_of(1) == []
    assert await repo.get_settings(1) == {}  # the user stays


async def test_deleting_a_user_cascades_to_addresses_and_pins(db_path: Path) -> None:
    async with Database(db_path) as db:
        repo = Repo(db)
        mine = await add(repo, 1)
        assert await repo.save_pin(PinRecord(mine.id, 1, 100, DAY, "h1"))
        theirs = await add(repo, 2)
        await db.conn.execute("DELETE FROM users WHERE chat_id = 1")
        await db.conn.commit()
        assert await repo.addresses_of(1) == []
        assert await repo.get_pin(mine.id) is None
        assert await repo.addresses_of(2) == [theirs]
    assert query(db_path, "SELECT COUNT(*) FROM pinned") == [(0,)]


async def test_recipients_carry_settings_and_count_every_sibling(repo: Repo) -> None:
    lone = await add(repo, 2, "1", "57.1")
    home = await add(repo, 1, "1", "57.1")
    work = await add(repo, 1, "2", "53.1", name="Работа")
    muted = await add(repo, 1, "3", "57.1", notify=False)
    settings = await repo.update_user_settings(1, remind_off=15)

    everyone = await repo.recipients()
    assert [(r.address.id, r.siblings) for r in everyone] == [
        (muted.id, 3),
        (work.id, 3),
        (home.id, 3),
        (lone.id, 1),
    ]
    assert [r.settings for r in everyone] == [settings] * 3 + [UserSettings()]
    assert [r.tagged for r in everyone] == [True, True, True, False]

    # a group: siblings still count the other group's and the muted addresses
    in_group = await repo.recipients("57.1")
    assert [(r.address.id, r.siblings) for r in in_group] == [
        (muted.id, 3),
        (home.id, 3),
        (lone.id, 1),
    ]
    assert in_group[0].address == muted and muted.notify is False

    assert await repo.get_recipient(work.id) == Recipient(work, settings, 3)
    assert await repo.get_recipient(999) is None


async def test_pins_per_address(repo: Repo) -> None:
    first, second, third = [await add(repo, 1, house) for house in ("1", "2", "3")]
    assert await repo.make_primary(1, third.id)
    for address, message_id in ((first, 101), (second, 102), (third, 103)):
        assert await repo.save_pin(PinRecord(address.id, 1, message_id, DAY, "h"))
    assert [p.address_id for p in await repo.chat_pins(1)] == [third.id, first.id, second.id]
    assert await repo.chat_pins(2) == []

    # a deleted address cannot get a pin back, and no IntegrityError is raised
    assert await repo.delete_address(1, second.id)
    assert await repo.save_pin(PinRecord(second.id, 1, 200, DAY, "h")) is False
    assert await repo.get_pin(second.id) is None
    assert [p.message_id for p in await repo.chat_pins(1)] == [103, 101]

    # save_pin replaces the address's record in place
    tomorrow = PinRecord(first.id, 1, 111, DAY + timedelta(days=1), "h2", "📅", "tomorrow", "uk")
    assert await repo.save_pin(tomorrow)
    assert await repo.get_pin(first.id) == tomorrow
    assert await repo.delete_pin(first.id) is True
    assert await repo.delete_pin(first.id) is False
    assert await repo.get_pin(first.id) is None
    assert await repo.get_address(1, first.id) == first  # the address stays


async def test_a_stored_pinned_false_does_not_change_a_new_address(repo: Repo) -> None:
    await repo.add_user(1, NOW)
    await repo.set_settings(1, {"pinned": False})  # as a user from before v6 has it
    address = await repo.add_address(1, make_location())
    assert address is not None and address.pin is True
    quiet = await repo.add_address(1, make_location("2"), notify=False, pin=False)
    assert quiet is not None and (quiet.notify, quiet.pin) == (False, False)


# --- DTEK house status per address (schema v6) ------------------------------------

DTEK_START = datetime(2026, 10, 23, 10, 47, tzinfo=KYIV)
ACCIDENT = DtekRecord(DTEK_START, DTEK_START + timedelta(hours=4), "2", OutageClass.ACCIDENT)
# Every field of a state set, an `other` record with DTEK's wording, and times on both
# sides of the 2026-10-25 change: 03:30 comes twice, fold=0 (EEST) and fold=1 (EET).
OTHER = DtekRecord(
    datetime(2026, 10, 25, 3, 30, tzinfo=KYIV),
    datetime(2026, 10, 25, 3, 30, fold=1, tzinfo=KYIV),
    "2",
    OutageClass.OTHER,
    "Відключення за заявкою",
)
EXPIRED = HouseState(
    phase=Phase.EXPIRED_UNCLEAR,
    record=OTHER,
    groups=("37.1", "37.2"),
    first_seen=datetime(2026, 10, 25, 3, 40, tzinfo=KYIV),
    last_seen=datetime(2026, 10, 25, 3, 10, fold=1, tzinfo=KYIV),
    vanished_at=datetime(2026, 10, 25, 3, 45, fold=1, tzinfo=KYIV),
    stamp="03:47 25.10.2026",
    missing_refreshes=1,
)
CHECKED = datetime(2026, 10, 25, 3, 50, fold=1, tzinfo=KYIV)


def dtek_open(address_id: int, checked_at: datetime = NOW) -> DtekStatus:
    state = HouseState(Phase.OPEN, ACCIDENT, ("57.1",), DTEK_START, checked_at, stamp="11:01")
    return DtekStatus(address_id, DtekMatch.OK, checked_at, state, checked_at, DTEK_START)


def utc_offsets(status: DtekStatus) -> list[timedelta | None]:
    state = status.state
    times = [status.updated_at, status.checked_at, status.dtek_updated_at, state.first_seen]
    times += [state.last_seen, state.vanished_at]
    if state.record is not None:
        times += [state.record.start, state.record.end_est]
    return [t.utcoffset() if t is not None else None for t in times]


def test_dtek_match_values() -> None:
    assert [m.value for m in DtekMatch] == [
        "ok",
        "no_street",
        "no_house",
        "ambiguous",
        "not_watched",
    ]


async def test_dtek_status_round_trip(repo: Repo) -> None:
    home, work, cottage = [await add(repo, 1, house) for house in ("1", "2", "3")]
    statuses = [
        dtek_open(home.id),
        DtekStatus(work.id, DtekMatch.NOT_WATCHED, CHECKED, EXPIRED, CHECKED, CHECKED),
        DtekStatus(cottage.id, DtekMatch.NO_STREET, NOW),  # no house state, never checked
    ]
    assert await repo.dtek_status(home.id) is None
    assert await repo.save_dtek_statuses(statuses) == 3

    for status in statuses:
        stored = await repo.dtek_status(status.address_id)
        assert stored == status
        assert utc_offsets(stored) == utc_offsets(status)  # 03:30 EEST stays 03:30 EEST
        assert stored.updated_at.tzinfo is KYIV  # read back in Kyiv time
    assert (await repo.dtek_status(cottage.id)).state == HouseState()
    assert await repo.all_dtek_statuses() == {s.address_id: s for s in statuses}
    assert list(await repo.all_dtek_statuses()) == [home.id, work.id, cottage.id]


async def test_a_closed_state_keeps_its_record(repo: Repo) -> None:
    home = await add(repo, 1)
    closed = HouseState(
        Phase.CLOSED, ACCIDENT, ("57.1",), DTEK_START, NOW, vanished_at=NOW, stamp="12:00"
    )
    status = DtekStatus(home.id, DtekMatch.OK, NOW, closed, NOW, NOW)
    await repo.save_dtek_statuses([status])
    assert await repo.dtek_status(home.id) == status


async def test_dtek_status_columns_hold_iso_times_and_a_json_list(
    repo: Repo, db_path: Path
) -> None:
    home = await add(repo, 1)
    await repo.save_dtek_statuses([dtek_open(home.id)])
    [row] = query(
        db_path,
        "SELECT match, phase, outage_class, outage_type, sub_type_raw, start, end_est, groups, "
        "missing_refreshes, checked_at, dtek_updated_at FROM dtek_status",
    )
    assert row == (
        "ok",
        "open",
        "accident",
        "2",
        None,
        "2026-10-23T10:47:00+03:00",
        "2026-10-23T14:47:00+03:00",
        '["57.1"]',
        0,
        NOW.isoformat(),
        DTEK_START.isoformat(),
    )


async def test_save_dtek_statuses_overwrites_in_place(repo: Repo, db_path: Path) -> None:
    home, work = await add(repo, 1, "1"), await add(repo, 1, "2")
    await repo.save_dtek_statuses([dtek_open(home.id), dtek_open(work.id)])
    later = NOW + timedelta(minutes=15)
    gone = DtekStatus(home.id, DtekMatch.NO_HOUSE, later, checked_at=later)

    assert await repo.save_dtek_statuses([gone]) == 1
    assert await repo.dtek_status(home.id) == gone  # every column overwritten
    assert await repo.dtek_status(work.id) == dtek_open(work.id)  # the other row stays
    assert query(db_path, "SELECT address_id FROM dtek_status ORDER BY 1") == [
        (home.id,),
        (work.id,),
    ]
    assert await repo.save_dtek_statuses([]) == 0


async def test_a_dtek_status_for_a_missing_address_is_skipped(repo: Repo, db_path: Path) -> None:
    home, gone = await add(repo, 1, "1"), await add(repo, 1, "2")
    assert await repo.delete_address(1, gone.id)

    # No IntegrityError, and the rest of the batch is stored.
    assert await repo.save_dtek_statuses([dtek_open(gone.id), dtek_open(home.id)]) == 1
    assert await repo.save_dtek_statuses([dtek_open(999)]) == 0
    assert await repo.dtek_status(gone.id) is None
    assert await repo.dtek_status(999) is None
    assert await repo.all_dtek_statuses() == {home.id: dtek_open(home.id)}
    assert query(db_path, "SELECT COUNT(*) FROM dtek_status") == [(1,)]


async def test_save_dtek_statuses_commits_once(
    repo: Repo, db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    addresses = [await add(repo, 1, str(house)) for house in range(1, 4)]
    conn = repo._conn
    commits: list[bool] = []
    commit = conn.commit

    async def counting_commit() -> None:
        commits.append(conn.in_transaction)
        await commit()

    monkeypatch.setattr(conn, "commit", counting_commit)
    await repo.save_dtek_statuses([dtek_open(a.id) for a in addresses])
    assert commits == [True]  # one transaction for the whole batch


async def test_dtek_statuses_of_some_addresses(repo: Repo) -> None:
    home, work, cottage = [await add(repo, 1, house) for house in ("1", "2", "3")]
    await repo.save_dtek_statuses([dtek_open(home.id), dtek_open(cottage.id)])

    found = await repo.dtek_statuses([cottage.id, work.id, home.id, 999, cottage.id])
    assert found == {cottage.id: dtek_open(cottage.id), home.id: dtek_open(home.id)}
    assert await repo.dtek_statuses([work.id]) == {}
    assert await repo.dtek_statuses([]) == {}
    assert await repo.dtek_statuses(iter([home.id])) == {home.id: dtek_open(home.id)}


async def test_deleting_an_address_or_its_user_deletes_its_dtek_status(
    repo: Repo, db_path: Path
) -> None:
    home, work = await add(repo, 1, "1"), await add(repo, 1, "2")
    theirs = await add(repo, 2, "5")
    await repo.save_dtek_statuses([dtek_open(a.id) for a in (home, work, theirs)])

    assert await repo.delete_address(1, home.id)
    assert await repo.dtek_status(home.id) is None
    assert await repo.dtek_status(work.id) == dtek_open(work.id)

    await repo._conn.execute("DELETE FROM users WHERE chat_id = 1")
    await repo._conn.commit()
    assert await repo.all_dtek_statuses() == {theirs.id: dtek_open(theirs.id)}
    assert query(db_path, "SELECT address_id FROM dtek_status") == [(theirs.id,)]


async def test_delete_dtek_status_forgets_only_that_addresses_row(repo: Repo) -> None:
    """An address moved to another house loses its row (`services.save_address`)."""
    home, work = await add(repo, 1, "1"), await add(repo, 1, "2")
    await repo.save_dtek_statuses([dtek_open(home.id), dtek_open(work.id)])

    assert await repo.delete_dtek_status(home.id) is True
    assert await repo.delete_dtek_status(home.id) is False  # gone already
    assert await repo.all_dtek_statuses() == {work.id: dtek_open(work.id)}


async def test_a_pin_or_a_mute_leaves_the_dtek_status_alone(repo: Repo) -> None:
    home = await add(repo, 1)
    await repo.save_dtek_statuses([dtek_open(home.id)])
    assert await repo.save_pin(PinRecord(home.id, 1, 100, DAY, "h"))
    assert await repo.set_address_notify(1, home.id, False)
    assert await repo.dtek_status(home.id) == dtek_open(home.id)


async def test_an_unknown_outage_class_reads_as_other(repo: Repo, db_path: Path) -> None:
    """A class from a newer release (no CHECK holds the column) never breaks a reader."""
    home = await add(repo, 1)
    await repo.save_dtek_statuses([dtek_open(home.id)])
    with closing(sqlite3.connect(db_path)) as raw:
        raw.execute("UPDATE dtek_status SET outage_class = 'zz_new_class'")
        raw.commit()
    stored = await repo.dtek_status(home.id)
    assert stored is not None and stored.state.record is not None
    assert stored.state.record.outage_class is OutageClass.OTHER
    assert stored.state.record.start == DTEK_START


def test_dtek_status_is_never_replaced() -> None:
    """The upsert keeps a deleted address's row out instead of failing the batch."""
    source = inspect.getsource(repo_module)
    assert "INSERT INTO dtek_status" in source
    assert not re.search(r"REPLACE\s+INTO\s+dtek_status\b", source, re.IGNORECASE)


def test_dtek_status_fields_cover_the_table() -> None:
    state_fields = {f.name for f in fields(HouseState)} - {"record"}
    record_fields = {f.name for f in fields(DtekRecord)}
    status_fields = {f.name for f in fields(DtekStatus)} - {"state"}
    assert status_fields == {"address_id", "match", "updated_at", "checked_at", "dtek_updated_at"}
    assert state_fields == {
        "phase",
        "groups",
        "first_seen",
        "last_seen",
        "vanished_at",
        "stamp",
        "missing_refreshes",
    }
    assert record_fields == {"start", "end_est", "type", "outage_class", "sub_type_raw"}
