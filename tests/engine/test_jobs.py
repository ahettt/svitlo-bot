"""Engine jobs with fake sources, the mocked bot and a tmp DB."""

import asyncio
import json
import logging
import re
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.methods import EditMessageText, PinChatMessage, SendMessage, UnpinChatMessage
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from pydantic import SecretStr

import svitlo.engine.jobs as jobs_module
from svitlo.bot import keyboards
from svitlo.bot.pinned import PinKind, PinnedManager, address_tag
from svitlo.bot.render import render_schedule_message, style_for, tagged
from svitlo.bot.services import YASNO_SOURCE, fetch_schedule
from svitlo.bot.texts import RU, UK, Texts
from svitlo.bot.texts import RU as texts
from svitlo.emergency.classifier import Scope
from svitlo.emergency.feed import CHANNEL, FeedUnavailable, Post
from svitlo.emergency.state import EmergencyEvent, EventKind
from svitlo.engine import dtek_history
from svitlo.engine.dtek_history import house_ref
from svitlo.engine.jobs import (
    DELIVERY_RETENTION,
    DTEK_HOUSE_SOURCE,
    HISTORY_SOURCES,
    MIRROR_SOURCE,
    SOURCES,
    TG_SOURCE,
    Engine,
)
from svitlo.engine.notifier import ANNOUNCE_KEY, Notifier
from svitlo.geo.dtek_address import TrackedHouse
from svitlo.geo.normalize import house_key
from svitlo.schedule.model import DayStatus, ScheduleDay, SlotState, from_mirror, from_yasno
from svitlo.sources.dtek import DtekBlocked, StreetHouses
from svitlo.sources.http import SourceBlocked, SourceError, StaleSource
from svitlo.storage.db import Database
from svitlo.storage.repo import (
    ADDRESS_KEY_PREFIXES,
    Address,
    Bank,
    EmergencyRecord,
    HistoryEvent,
    HistoryKind,
    Location,
    Recipient,
    Repo,
    ScheduleMode,
    SourceState,
    TomorrowMode,
    UserSettings,
)
from svitlo.timeutil import KYIV, SLOTS_PER_DAY

FIXTURES = Path(__file__).parent.parent / "fixtures"
T0 = datetime(2026, 10, 13, 8, 0, tzinfo=KYIV)
TODAY = date(2026, 10, 13)
ADMIN = 999
STREET = "вул. Пчілки Олени"
type AddAddress = Callable[..., Awaitable[Address]]  # the conftest fixture
# chat id -> (group, bank)
USERS: dict[int, tuple[str, Bank | None]] = {
    1: ("57.1", "left"),
    2: ("57.1", "right"),
    3: ("57.1", None),
    4: ("53.1", "left"),
}
GROUP_57 = [1, 2, 3]
EVERYONE = [1, 2, 3, 4]

ON_KYIV = "‼️Київ та Київська область: за командою Укренерго застосовані екстрені відключення"
ON_LEFT = "‼️Лівий берег Києва: за командою Укренерго застосовані екстрені відключення"
OFF_KYIV = "💡Київ: повертаємось до графіків, екстрені відключення скасовано"
ATTACK = "‼️Київ: нові масштабні відключення в столиці через обстріли"  # city-wide accident
NEIGHBOURHOOD = "Київ, Південна Борщагівка: аварійне відключення через пошкодження мережі"
DISTRICT_ACCIDENT = (
    "‼️ Київ: атака ворога призвела до аварійних відключень в Дарницькому, Дніпровському "
    "та Печерському районах. Графіки в цих районах тимчасово не діють."
)
TOMORROW_PUBLISHED = "Київ: графіки відключень на  14  жовтня"
OTHER = "💡Київ: як бізнесу продовжувати роботу під час відключень"
# 57.1 today in the YASNO fixture is off 09:00-12:30; this adds 16:00-18:00.
CHANGED_57 = [
    {"start": 0, "end": 540, "type": "NotPlanned"},
    {"start": 540, "end": 750, "type": "Definite"},
    {"start": 750, "end": 960, "type": "NotPlanned"},
    {"start": 960, "end": 1080, "type": "Definite"},
    {"start": 1080, "end": 1440, "type": "NotPlanned"},
]


def minutes(n: float) -> timedelta:
    return timedelta(minutes=n)


class FakeYasno:
    def __init__(self) -> None:
        self.payload: dict[str, Any] = json.loads(
            (FIXTURES / "yasno_planned_outages.json").read_text("utf-8")
        )
        self.etag = '"v1"'
        self.error: SourceError | None = None
        self.not_modified = False
        self.etags_sent: list[str | None] = []
        self.group = "57.1"  # what resolve_group answers for every address
        self.houses: dict[tuple[str, str], str] = {}  # (street, house) -> another answer
        self.resolved: list[tuple[str, str, int | None]] = []

    async def planned_outages(self, etag: str | None) -> tuple[dict[str, Any] | None, str | None]:
        self.etags_sent.append(etag)
        if self.error is not None:
            raise self.error
        if self.not_modified:
            return None, self.etag
        return deepcopy(self.payload), self.etag

    async def resolve_group(
        self, street_label: str, house_label: str, street_id_hint: int | None
    ) -> str | None:
        self.resolved.append((street_label, house_label, street_id_hint))
        return self.houses.get((street_label, house_label), self.group)


class FakeMirror:
    def __init__(self) -> None:
        self.payload: dict[str, Any] = mirror_payload({"57.1": hours(off={10, 11, 12})})
        self.error: SourceError | None = None
        self.calls: list[datetime] = []

    async def fetch(self, now: datetime) -> dict[str, Any]:
        self.calls.append(now)
        if self.error is not None:
            raise self.error
        return deepcopy(self.payload)


class FakeFeed:
    def __init__(self) -> None:
        self.posts: list[Post] = []
        self.error: Exception | None = None
        self.calls: list[int | None] = []  # the `before` of each fetch

    async def __call__(self, before: int | None) -> list[Post]:
        self.calls.append(before)
        if self.error is not None:
            raise self.error
        return list(self.posts)


class FakeDtek:
    """DTEK's per-house client as the poll sees it: a plausible catalogue with STREET (unless
    not `listed`), and house "1" on every street, without a record unless `value` gives one;
    or `error` for every call."""

    def __init__(
        self,
        error: SourceError | None = None,
        value: dict[str, object] | None = None,
        *,
        listed: bool = True,
    ) -> None:
        self.error = error
        self.value = value  # house "1"'s raw value
        self.listed = listed  # whether the catalogue lists STREET
        self.calls: list[str] = []  # "streets" for the catalogue, else the street asked
        self.requests = 0
        self.bootstraps = 0

    async def get_streets(self) -> tuple[str, ...]:
        self.calls.append("streets")
        self.requests += 1
        if self.error is not None:
            raise self.error
        others = tuple(f"zq street {i}" for i in range(1000))
        return (STREET, *others) if self.listed else others

    async def get_houses(self, street: str) -> StreetHouses:
        self.calls.append(street)
        self.requests += 1
        if self.error is not None:
            raise self.error
        empty = dict.fromkeys(("sub_type", "start_date", "end_date", "type"), "")
        value = {**empty, "sub_type_reason": ["GPV57.1"], "voluntarily": None, "cek": None}
        # An hour old: no sentinel call.
        return StreetHouses({"1": self.value or value}, "07:00 13.10.2026")


def hours(off: Iterable[int], half: dict[int, str] | None = None) -> dict[str, str]:
    """Mirror cells: hour key k covers (k-1):00-k:00; 'no' is off, 'yes' is on."""
    cells = {str(h): "no" if h in set(off) else "yes" for h in range(1, 25)}
    cells.update({str(h): v for h, v in (half or {}).items()})
    return cells


def mirror_payload(
    groups: dict[str, dict[str, str]], day: date = TODAY, update: str | None = None
) -> dict[str, Any]:
    """A mirror payload of `groups` on `day`; `update` is DTEK's ``fact.update`` (Kyiv)."""
    midnight = int(datetime.combine(day, time(), KYIV).timestamp())
    fact: dict[str, Any] = {"data": {str(midnight): {f"GPV{g}": c for g, c in groups.items()}}}
    if update is not None:
        fact["update"] = update
    return {"fact": fact}


def post(post_id: int, text: str, at: datetime = T0) -> Post:
    return Post(id=post_id, posted_at=at, text=text)


def notifications(bot) -> list[SendMessage]:
    """Messages that ring; pinned messages are sent silently."""
    return [m for m in bot.requests_of(SendMessage) if not m.disable_notification]


@pytest.fixture
async def repo(tmp_path: Path) -> AsyncIterator[Repo]:
    async with Database(tmp_path / "svitlo.db") as db:
        repo = Repo(db)
        resolved_at = T0 - timedelta(hours=7)
        for chat_id, (group, bank) in USERS.items():
            await repo.add_user(chat_id, resolved_at, language="ru")
            await repo.add_address(chat_id, Location(STREET, "1", 450, group, bank, resolved_at))
        yield repo


@pytest.fixture
def yasno() -> FakeYasno:
    return FakeYasno()


@pytest.fixture
def mirror() -> FakeMirror:
    return FakeMirror()


@pytest.fixture
def feed() -> FakeFeed:
    return FakeFeed()


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr(jobs_module, "sleep", fake_sleep)
    return calls


@pytest.fixture
def make_engine(bot, repo: Repo, yasno: FakeYasno, mirror: FakeMirror, feed: FakeFeed, sleeps):
    def make(
        admin_chat_id: int | None = ADMIN,
        dtek: FakeDtek | None = None,
        history_ref_key: SecretStr | None = None,
    ) -> Engine:
        pinned = PinnedManager(bot, repo)
        notifier = Notifier(bot, repo, pinned, admin_chat_id=admin_chat_id)
        return Engine(
            repo=repo,
            yasno=yasno,
            mirror=mirror,
            fetch_posts=feed,
            pinned=pinned,
            notifier=notifier,
            clock=lambda: T0,
            dtek_house=dtek,
            history_ref_key=history_ref_key,
        )

    return make


@pytest.fixture
def engine(make_engine: Callable[[], Engine]) -> Engine:
    return make_engine()


# --- poll_yasno ---------------------------------------------------------------


async def test_first_poll_stores_the_schedule_and_pins_it(
    bot, engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    await engine.poll_yasno(T0)

    day = await repo.get_schedule_day("57.1", TODAY)
    assert day is not None
    assert (day.status, day.source) == (DayStatus.SCHEDULE_APPLIES, "yasno")
    state = await repo.get_source_state(YASNO_SOURCE)
    assert (state.etag, state.last_ok_at, state.consecutive_failures) == ('"v1"', T0, 0)
    assert yasno.etags_sent == [None]
    assert notifications(bot) == []  # nothing to compare the first data with
    assert sorted(p.chat_id for p in bot.requests_of(PinChatMessage)) == EVERYONE


async def test_future_change_notifies_the_group_once_and_pins_the_message(
    bot, engine: Engine, yasno: FakeYasno
) -> None:
    await engine.poll_yasno(T0)
    bot.requests.clear()
    yasno.payload["57.1"]["today"]["slots"] = CHANGED_57
    yasno.etag = '"v2"'

    await engine.poll_yasno(T0 + minutes(2))

    assert yasno.etags_sent == [None, '"v1"']
    sent = notifications(bot)
    assert [m.chat_id for m in sent] == GROUP_57  # one message per user of group 57.1
    assert all(m.text.startswith(texts.TODAY_CHANGED) for m in sent)
    assert all("❌ 16:00–18:00" in m.text for m in sent)
    assert sorted(p.chat_id for p in bot.requests_of(PinChatMessage)) == GROUP_57
    assert bot.requests_of(EditMessageText) == []  # the message is pinned, not edited in


def heading_lines(text: str) -> list[str]:
    """The heading lines of a message: everything before the first blank line."""
    return text.partition("\n\n")[0].split("\n")


async def test_each_polled_change_has_only_its_heading_above_the_schedule(
    bot, engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    await engine.poll_yasno(T0)  # stores and records the first version
    bot.requests.clear()
    headings: list[list[list[str]]] = []
    longer = [  # 16:00-18:00 grows to 16:00-19:00
        {"start": 0, "end": 540, "type": "NotPlanned"},
        {"start": 540, "end": 750, "type": "Definite"},
        {"start": 750, "end": 960, "type": "NotPlanned"},
        {"start": 960, "end": 1140, "type": "Definite"},
        {"start": 1140, "end": 1440, "type": "NotPlanned"},
    ]

    for minute, slots in ((2, CHANGED_57), (4, longer)):
        yasno.payload["57.1"]["today"]["slots"] = slots
        yasno.etag = f'"v{minute}"'
        await engine.poll_yasno(T0 + minutes(minute))
        headings.append([heading_lines(m.text) for m in notifications(bot)])
        bot.requests.clear()

    # no «what changed» line and no change count (removed 2026-10-24)
    assert headings == [[[texts.TODAY_CHANGED]] * 3] * 2  # group 57.1's three chats
    versions = await repo.schedule_versions(group_key="57.1", day=TODAY, source=YASNO_SOURCE)
    assert [v.origin for v in versions] == ["live"] * 3  # each recorded after its notices


async def test_the_same_payload_twice_sends_no_duplicates(bot, engine: Engine) -> None:
    await engine.poll_yasno(T0)
    bot.requests.clear()

    await engine.poll_yasno(T0 + minutes(2))  # 200 again, same content

    assert bot.requests == []


async def test_not_modified_changes_nothing(
    bot, engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    await engine.poll_yasno(T0)
    stored = await repo.get_schedule_record("57.1", TODAY)
    bot.requests.clear()
    yasno.not_modified = True

    await engine.poll_yasno(T0 + minutes(2))

    assert yasno.etags_sent == [None, '"v1"']
    assert await repo.get_schedule_record("57.1", TODAY) == stored
    assert bot.requests == []
    state = await repo.get_source_state(YASNO_SOURCE)
    assert (state.etag, state.last_ok_at) == ('"v1"', T0 + minutes(2))


async def test_failures_back_off_up_to_15_min_and_recover(
    engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    yasno.error = SourceBlocked("Incapsula challenge from app.yasno.ua")
    attempts: list[int] = []
    for minute in range(0, 56, 2):  # the job ticks every 2 min
        before = len(yasno.etags_sent)
        await engine.poll_yasno(T0 + minutes(minute))
        if len(yasno.etags_sent) > before:
            attempts.append(minute)

    assert attempts == [0, 2, 6, 14, 28, 42]  # waits 2, 4, 8, then at most 14 min
    state = await repo.get_source_state(YASNO_SOURCE)
    assert state.consecutive_failures == 6
    assert "Incapsula" in (state.last_error or "")

    yasno.error = None
    await engine.poll_yasno(T0 + minutes(56))
    await engine.poll_yasno(T0 + minutes(58))
    assert len(yasno.etags_sent) == 8  # back to every tick
    assert (await repo.get_source_state(YASNO_SOURCE)).consecutive_failures == 0


async def test_forced_poll_skips_the_backoff_but_not_the_60_s_minimum(
    engine: Engine, yasno: FakeYasno
) -> None:
    yasno.error = SourceError("HTTP 503")
    for minute in (0, 2):
        await engine.poll_yasno(T0 + minutes(minute))
    assert len(yasno.etags_sent) == 2  # now backing off for 4 min

    await engine.poll_yasno(T0 + minutes(2.5), force=True)
    assert len(yasno.etags_sent) == 2  # only 30 s since the last request

    await engine.poll_yasno(T0 + minutes(3.5), force=True)
    assert len(yasno.etags_sent) == 3


async def test_the_repeated_dst_hour_does_not_stall_polling(
    engine: Engine, yasno: FakeYasno
) -> None:
    await engine.poll_yasno(datetime(2026, 10, 25, 0, 58, tzinfo=UTC).astimezone(KYIV))  # 03:58
    await engine.poll_yasno(datetime(2026, 10, 25, 1, 0, tzinfo=UTC).astimezone(KYIV))  # 03:00

    assert len(yasno.etags_sent) == 2  # 2 min apart, although the clock went back


# --- poll_mirror --------------------------------------------------------------


async def test_failing_yasno_switches_to_the_mirror_after_10_min(
    bot, engine: Engine, repo: Repo, yasno: FakeYasno, mirror: FakeMirror, caplog
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.engine.jobs")
    await engine.poll_yasno(T0)
    # The mirror ends 57.1's outage at 12:00 instead of 12:30 and adds 16:00-18:00.
    mirror.payload = mirror_payload({"57.1": hours(off={10, 11, 12, 17, 18})})
    yasno.error = SourceError("HTTP 503")
    bot.requests.clear()

    for minute in range(2, 12, 2):
        await engine.poll_yasno(T0 + minutes(minute))
    await engine.poll_mirror(T0 + minutes(5))  # YASNO failing for 5 min: a cross-check only

    assert (await repo.get_schedule_day("57.1", TODAY)).source == "yasno"
    assert "differ" in caplog.text
    assert bot.requests == []

    await engine.poll_mirror(T0 + minutes(11))  # failing for 11 min: the mirror takes over

    day = await repo.get_schedule_day("57.1", TODAY)
    assert day.source == "mirror"
    sent = notifications(bot)
    assert [m.chat_id for m in sent] == GROUP_57
    assert all("❌ 09:00–12:00" in m.text and "❌ 16:00–18:00" in m.text for m in sent)
    assert len(mirror.calls) == 2


async def test_mirror_cadence(engine: Engine, yasno: FakeYasno, mirror: FakeMirror) -> None:
    for minute in range(0, 31, 5):  # the job ticks every 5 min; YASNO answers meanwhile
        await engine.poll_yasno(T0 + minutes(minute))
        await engine.poll_mirror(T0 + minutes(minute))
    assert mirror.calls == [T0, T0 + minutes(15), T0 + minutes(30)]  # a 15 min cross-check

    mirror.calls.clear()
    yasno.error = SourceError("HTTP 503")  # last answer at 08:30
    await engine.poll_yasno(T0 + minutes(31))
    for minute in range(35, 61, 5):
        await engine.poll_mirror(T0 + minutes(minute))
    # Failing for more than 10 min from 08:45: then every 5 min.
    assert [c - T0 for c in mirror.calls] == [minutes(m) for m in (45, 50, 55, 60)]


@pytest.mark.parametrize(
    ("group", "when", "polls"),
    [
        ("57.1", "today", range(0, 31, 5)),
        ("53.1", "tomorrow", range(0, 31, 5)),
        ("1.1", "today", range(0, 31, 15)),  # nobody lives in group 1.1: no hurry
    ],
)
async def test_mirror_polls_every_5_min_while_a_users_group_has_an_emergency(
    engine: Engine, yasno: FakeYasno, mirror: FakeMirror, group: str, when: str, polls: range
) -> None:
    normal = deepcopy(yasno.payload)
    yasno_emergency(yasno, group, when)
    await engine.poll_yasno(T0)
    for minute in range(0, 31, 5):  # the job ticks every 5 min
        await engine.poll_mirror(T0 + minutes(minute))
    # The planned schedule of the emergency days arrives promptly.
    assert [c - T0 for c in mirror.calls] == [minutes(m) for m in polls]

    mirror.calls.clear()
    yasno.payload, yasno.etag = normal, '"v2"'
    await engine.poll_yasno(T0 + minutes(32))  # the emergency is over
    for minute in range(35, 61, 5):
        await engine.poll_mirror(T0 + minutes(minute))
    assert [c - T0 for c in mirror.calls] == [minutes(45), minutes(60)]  # the 15 min cross-check


async def test_a_stale_mirror_is_recorded_as_a_failure(
    engine: Engine, repo: Repo, mirror: FakeMirror
) -> None:
    mirror.error = StaleSource("mirror data is 0:25:00 old")

    await engine.poll_mirror(T0)

    state = await repo.get_source_state(MIRROR_SOURCE)
    assert (state.consecutive_failures, state.last_ok_at) == (1, None)


def yasno_emergency(yasno: FakeYasno, group: str = "57.1", when: str = "today") -> None:
    """YASNO puts `group` into emergency shutdowns (`when`: "today" or "tomorrow"), with
    empty slots, as it did live on 2026-10-14."""
    yasno.payload[group][when].update(status="EmergencyShutdowns", slots=[])


async def test_the_mirror_fallback_never_overwrites_a_yasno_emergency_day(
    bot, engine: Engine, repo: Repo, yasno: FakeYasno, mirror: FakeMirror, caplog
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.engine.jobs")
    yasno_emergency(yasno)
    await engine.poll_yasno(T0)
    emergency = await repo.get_schedule_day("57.1", TODAY)
    assert emergency.status is DayStatus.EMERGENCY
    # The mirror still has the planned schedule for 57.1 and a different one for 53.1.
    mirror.payload = mirror_payload({"57.1": hours(off={10, 11, 12}), "53.1": hours(off={1, 2})})
    yasno.error = SourceError("HTTP 503")
    for minute in range(2, 12, 2):
        await engine.poll_yasno(T0 + minutes(minute))
    bot.requests.clear()
    changes: list[str] = []
    original = engine._notifier.schedule_changes

    async def spy(batch, now) -> None:
        changes.extend(new.group_key for _, new in batch)
        await original(batch, now)

    engine._notifier.schedule_changes = spy  # type: ignore[method-assign]

    await engine.poll_mirror(T0 + minutes(11))  # the mirror is the data source now

    assert await repo.get_schedule_day("57.1", TODAY) == emergency  # no false «закончились»
    assert changes == ["53.1"]  # other groups still take the mirror's data
    assert [m.chat_id for m in notifications(bot)] == [4]
    assert "1 skipped (YASNO emergency)" in caplog.text


async def test_the_cross_check_reports_days_skipped_for_a_yasno_emergency(
    engine: Engine, yasno: FakeYasno, mirror: FakeMirror, caplog
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.engine.jobs")
    yasno_emergency(yasno)
    await engine.poll_yasno(T0)

    await engine.poll_mirror(T0)

    assert "skipped 1 (YASNO emergency)" in caplog.text
    assert "0 group days match" not in caplog.text


# --- poll_tg ------------------------------------------------------------------


async def test_kyiv_emergency_reaches_all_users_and_so_does_its_end(
    bot, engine: Engine, repo: Repo, feed: FakeFeed
) -> None:
    feed.posts = [post(4600, OTHER, T0 - minutes(40)), post(4601, ON_KYIV, T0 - minutes(5))]

    await engine.poll_tg(T0)

    sent = bot.requests_of(SendMessage)
    assert [m.chat_id for m in sent] == EVERYONE
    heading = texts.EMERGENCY_ON.format(where="в Киеве")  # above the schedule, as suspended
    assert all(m.text.startswith(heading + "\n\n") for m in sent)
    assert all(texts.STATUS_EMERGENCY in m.text for m in sent)
    record = await repo.get_emergency_state("kyiv")
    assert record is not None and record.active
    assert record.started_at == T0 - minutes(5)
    assert await repo.get_last_post_id(CHANNEL) == 4601
    assert (await repo.get_source_state(TG_SOURCE)).last_ok_at == T0
    bot.requests.clear()

    feed.posts.append(post(4605, OFF_KYIV, T0 + minutes(1)))
    await engine.poll_tg(T0 + minutes(1.5))

    sent = bot.requests_of(SendMessage)
    assert [m.chat_id for m in sent] == EVERYONE
    heading = texts.EMERGENCY_OFF.format(where="в Киеве")
    assert all(m.text.startswith(heading + "\n\n") for m in sent)
    assert not (await repo.get_emergency_state("kyiv")).active
    assert await repo.get_last_post_id(CHANNEL) == 4605


async def test_neighbourhood_attack_post_sends_nothing(
    bot, engine: Engine, repo: Repo, feed: FakeFeed
) -> None:
    feed.posts = [post(4601, NEIGHBOURHOOD)]

    await engine.poll_tg(T0)

    assert bot.requests == []
    assert await repo.all_emergency_states() == []
    assert await repo.get_last_post_id(CHANNEL) == 4601


async def test_district_accident_reaches_the_districts_and_repolls_yasno(
    bot, engine: Engine, repo: Repo, feed: FakeFeed, yasno: FakeYasno
) -> None:
    await engine.poll_yasno(T0)
    bot.requests.clear()
    feed.posts = [post(4700, DISTRICT_ACCIDENT, T0 + minutes(1))]

    await engine.poll_tg(T0 + minutes(1.5))

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == EVERYONE  # вул. Пчілки is in the Дніпровський district
    assert all(m.text.startswith("⚠️ <b>Аварийные отключения") for m in sent)
    assert await repo.all_emergency_states() == []  # not an emergency state
    assert len(yasno.etags_sent) == 2  # repolled at once
    assert await repo.get_last_post_id(CHANNEL) == 4700


async def test_accident_post_for_other_districts_sends_nothing(
    bot, engine: Engine, feed: FakeFeed
) -> None:
    feed.posts = [post(4700, "‼️ Київ: аварійні відключення в Оболонському районі", T0)]

    await engine.poll_tg(T0)

    assert notifications(bot) == []


async def test_city_wide_accident_post_reaches_everyone(
    bot, engine: Engine, feed: FakeFeed
) -> None:
    feed.posts = [post(4601, ATTACK, T0 - minutes(3))]

    await engine.poll_tg(T0)

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == EVERYONE
    assert all(m.text == texts.ACCIDENT_CITY for m in sent)


async def test_stale_accident_post_in_the_backlog_sends_nothing(
    bot, engine: Engine, repo: Repo, feed: FakeFeed
) -> None:
    feed.posts = [post(4700, DISTRICT_ACCIDENT, T0 - timedelta(hours=12, minutes=1))]

    await engine.poll_tg(T0)  # e.g. the first start, or a restart after downtime

    assert notifications(bot) == []
    assert await repo.get_last_post_id(CHANNEL) == 4700


async def test_yasno_group_emergency_and_kyiv_channel_post_send_one_message_per_user(
    bot, engine: Engine, feed: FakeFeed, yasno: FakeYasno
) -> None:
    await engine.poll_yasno(T0)
    yasno_emergency(yasno)
    await engine.poll_yasno(T0 + minutes(2))
    feed.posts = [post(4601, ON_KYIV, T0 + minutes(2))]

    await engine.poll_tg(T0 + minutes(3))

    sent = notifications(bot)
    assert sorted(m.chat_id for m in sent) == EVERYONE  # one each
    by_chat = {m.chat_id: m.text for m in sent}
    assert by_chat[1].startswith(texts.GROUP_EMERGENCY_ON.format(group="57.1"))
    assert by_chat[4].startswith(texts.EMERGENCY_ON.format(where="в Киеве") + "\n\n")  # 53.1
    assert "❌ 16:00–19:30" in by_chat[4]  # 53.1's schedule, shown as the planned one


async def test_new_schedule_post_triggers_an_immediate_yasno_poll(
    engine: Engine, feed: FakeFeed, yasno: FakeYasno
) -> None:
    await engine.poll_yasno(T0)
    feed.posts = [post(4602, TOMORROW_PUBLISHED, T0 + minutes(1))]

    await engine.poll_tg(T0 + minutes(1.5))

    assert len(yasno.etags_sent) == 2

    feed.posts.append(post(4603, "💡Київ: оновлені графіки відключень на сьогодні"))
    await engine.poll_tg(T0 + minutes(2))  # 30 s after the last request: too soon
    assert len(yasno.etags_sent) == 2


async def test_backlog_with_a_finished_emergency_sends_nothing(
    bot, engine: Engine, repo: Repo, feed: FakeFeed
) -> None:
    feed.posts = [post(4600, ON_KYIV, T0 - minutes(180)), post(4601, OFF_KYIV, T0 - minutes(60))]

    await engine.poll_tg(T0)  # e.g. the first start, or a restart after downtime

    assert bot.requests == []
    record = await repo.get_emergency_state("kyiv")
    assert record is not None and not record.active


async def test_an_active_emergency_survives_a_restart(
    bot, make_engine: Callable[[], Engine], feed: FakeFeed
) -> None:
    feed.posts = [post(4601, ON_LEFT)]
    await make_engine().poll_tg(T0)
    assert sorted(m.chat_id for m in bot.requests_of(SendMessage)) == [1, 3, 4]
    bot.requests.clear()

    restarted = make_engine()
    await restarted.load()
    feed.posts.append(post(4602, OFF_KYIV, T0 + minutes(60)))  # closes the left bank too
    await restarted.poll_tg(T0 + minutes(61))

    sent = bot.requests_of(SendMessage)
    assert sorted(m.chat_id for m in sent) == [1, 3, 4]
    plain = texts.EMERGENCY_OFF.format(where=texts.EMERGENCY_WHERE["left"])
    assert {m.chat_id: m.text for m in sent}[1].startswith(plain + "\n\n")


async def test_emergency_without_a_cancellation_becomes_unclear(
    bot, engine: Engine, repo: Repo, feed: FakeFeed
) -> None:
    feed.posts = [post(4601, ON_KYIV)]
    await engine.poll_tg(T0)
    bot.requests.clear()

    await engine.poll_tg(T0 + timedelta(hours=12, minutes=1))

    sent = bot.requests_of(SendMessage)
    assert [m.chat_id for m in sent] == EVERYONE
    assert all("Статус экстренных отключений неясен" in m.text for m in sent)
    record = await repo.get_emergency_state("kyiv")
    assert (record.active, record.kind) == (False, "unclear")


async def test_feed_failure_is_recorded(engine: Engine, repo: Repo, feed: FakeFeed) -> None:
    feed.error = FeedUnavailable("all feed hosts failed")

    await engine.poll_tg(T0)

    state = await repo.get_source_state(TG_SOURCE)
    assert (state.consecutive_failures, state.last_ok_at) == (1, None)


# --- stale_watch, reresolve_groups, midnight_rollover -------------------------


async def test_a_stale_source_sends_exactly_one_admin_alert(
    bot, engine: Engine, repo: Repo, yasno: FakeYasno, mirror: FakeMirror
) -> None:
    mirror.payload = mirror_payload({"57.1": hours(off={10, 11, 12}, half={13: "first"})})

    async def run_until(minute: int, start: int = 0) -> None:
        for m in range(start, minute + 1, 5):
            now = T0 + minutes(m)
            await engine.poll_yasno(now)
            await engine.poll_tg(now)
            await engine.poll_mirror(now)
            await engine.stale_watch(now)

    await engine.poll_yasno(T0)  # YASNO ok at 08:00, then failing
    yasno.error = SourceError("HTTP 503 from app.yasno.ua")
    await run_until(60)

    alerts = [m for m in bot.requests_of(SendMessage) if m.chat_id == ADMIN]
    assert len(alerts) == 1
    assert "YASNO" in alerts[0].text
    assert "HTTP 503" in alerts[0].text
    assert notifications(bot) == alerts  # the mirror matches YASNO: users get nothing

    yasno.error = None  # recovers at the next attempt, then fails again: a new incident
    await engine.poll_yasno(T0 + minutes(70))
    assert (await repo.get_source_state(YASNO_SOURCE)).stale_alert_sent is False
    yasno.error = SourceError("timeout")
    await run_until(110, start=75)
    alerts = [m for m in bot.requests_of(SendMessage) if m.chat_id == ADMIN]
    assert len(alerts) == 2


async def test_without_an_admin_a_stale_source_is_logged_once_per_incident(
    bot, make_engine: Callable[..., Engine], yasno: FakeYasno, caplog: pytest.LogCaptureFixture
) -> None:
    engine = make_engine(admin_chat_id=None)
    await engine.poll_yasno(T0)
    yasno.error = SourceError("HTTP 503")

    for minute in range(0, 61, 5):
        await engine.stale_watch(T0 + minutes(minute))

    assert caplog.text.count("Source yasno stale") == 1
    assert not any(m.chat_id == ADMIN for m in bot.requests_of(SendMessage))


async def test_reresolve_groups_moves_a_user_and_tells_them(
    bot, engine: Engine, repo: Repo, yasno: FakeYasno, sleeps: list[float]
) -> None:
    await engine.poll_yasno(T0)
    bot.requests.clear()
    yasno.group = "57.1"  # user 4 was in 53.1

    await engine.reresolve_groups(T0 + minutes(1))

    assert yasno.resolved == [(STREET, "1", 450)] * 4
    assert sleeps == [2, 2, 2]
    [moved] = await repo.addresses_of(4)
    assert moved.group_key == "57.1"
    (sent,) = notifications(bot)
    assert sent.chat_id == 4
    assert "53.1 → 57.1" in sent.text
    assert "группа 57.1" in sent.text
    (pin,) = bot.requests_of(PinChatMessage)  # the message is pinned in place of the old one
    assert (pin.chat_id, pin.message_id) == (4, (await repo.get_pin(moved.id)).message_id)
    assert bot.requests_of(EditMessageText) == []


async def test_midnight_edits_every_pinned_message_in_place(
    bot, engine: Engine, yasno: FakeYasno
) -> None:
    yasno.payload["57.1"]["tomorrow"].update(
        status="ScheduleApplies",
        slots=[
            {"start": 0, "end": 120, "type": "Definite"},
            {"start": 120, "end": 1440, "type": "NotPlanned"},
        ],
    )
    await engine.poll_yasno(T0)  # pins today with 57.1's published tomorrow
    bot.requests.clear()

    await engine.midnight_rollover(datetime(2026, 10, 14, 0, 0, 30, tzinfo=KYIV))

    assert set(bot.calls) == {EditMessageText}  # no new message and no new pin at midnight
    edits = {e.chat_id: e.text for e in bot.requests_of(EditMessageText)}
    assert sorted(edits) == EVERYONE
    assert all(text.startswith(texts.PIN_HEADING_NEUTRAL) for text in edits.values())
    assert all("Сегодня, 14 октября" in text for text in edits.values())
    assert "❌ 00:00–02:00" in edits[1]  # yesterday's tomorrow is today now
    assert "Завтра" not in edits[1]
    assert texts.STATUS_WAITING in edits[4]  # 53.1's tomorrow was never published


async def test_refresh_pinned_goes_on_after_a_chat_fails(
    bot, engine: Engine, repo: Repo, caplog: pytest.LogCaptureFixture
) -> None:
    await engine.poll_yasno(T0)
    await repo.upsert_schedule_day(schedule_day(off=range(30, 34)), T0)  # stored behind its back
    bot.requests.clear()
    bot.add_result_for(
        EditMessageText, ok=False, error_code=400, description="Bad Request: chat not found"
    )

    await engine.refresh_pinned(T0 + minutes(2))

    assert [e.chat_id for e in bot.requests_of(EditMessageText)] == GROUP_57
    assert "Pinned message of address 1 in chat 1 not updated" in caplog.text
    bot.requests.clear()
    await engine.refresh_pinned(T0 + minutes(4))  # chat 1's edit is retried
    assert [e.chat_id for e in bot.requests_of(EditMessageText)] == [1]


async def test_midnight_forgets_deliveries_older_than_7_days(engine: Engine, repo: Repo) -> None:
    midnight = datetime(2026, 10, 14, 0, 0, 30, tzinfo=KYIV)
    old, recent = "em:day:2026-10-06:on", "em:day:2026-10-07:on"
    await repo.mark_delivered(old, 1, midnight - timedelta(days=7, minutes=1))
    await repo.mark_delivered(recent, 1, midnight - timedelta(days=6, hours=23))

    await engine.midnight_rollover(midnight)

    assert await repo.unmark_delivered(old, 1) is False  # pruned
    assert await repo.unmark_delivered(recent, 1) is True  # kept


# --- send_reminders -----------------------------------------------------------

TOMORROW = TODAY + timedelta(days=1)


def at(hour: int, minute: int = 0, day: date = TODAY) -> datetime:
    return datetime.combine(day, time(hour, minute), KYIV)


def schedule_day(
    off: Iterable[int] = range(18, 25),  # 09:00-12:30
    *,
    day: date = TODAY,
    group: str = "57.1",
    status: DayStatus = DayStatus.SCHEDULE_APPLIES,
    possible: Iterable[int] = (),
) -> ScheduleDay:
    off, possible = set(off), set(possible)
    slots = tuple(
        SlotState.OFF if i in off else SlotState.POSSIBLE if i in possible else SlotState.ON
        for i in range(SLOTS_PER_DAY)
    )
    return ScheduleDay(group, day, status, slots, "yasno")


def waiting_day(day: date, group: str = "57.1") -> ScheduleDay:
    slots = (SlotState.UNKNOWN,) * SLOTS_PER_DAY
    return ScheduleDay(group, day, DayStatus.WAITING, slots, "yasno")


async def store(repo: Repo, *days: ScheduleDay) -> None:
    for day in days:
        await repo.upsert_schedule_day(day, T0)


def reminders(bot) -> list[SendMessage]:
    return [m for m in bot.requests_of(SendMessage) if m.text.startswith("⏰")]


async def test_outage_reminder_fires_n_minutes_before_and_only_once(
    bot, engine: Engine, repo: Repo
) -> None:
    await store(repo, schedule_day())  # 57.1 is off 09:00-12:30

    await engine.send_reminders(at(8, 29))
    assert reminders(bot) == []

    await engine.send_reminders(at(8, 30))
    sent = reminders(bot)
    assert [m.chat_id for m in sent] == GROUP_57  # group 53.1 has no stored day
    for message in sent:
        assert message.text == texts.REMIND_OFF.format(minutes=30, end="12:30")
        assert message.text == "⏰ Через 30 мин отключение (до 12:30)"
        assert message.disable_notification is None  # with sound
    bot.requests.clear()

    await engine.send_reminders(at(8, 45))
    assert bot.requests == []


async def test_power_return_reminder(bot, engine: Engine, repo: Repo) -> None:
    await store(repo, schedule_day())

    await engine.send_reminders(at(11, 59))
    assert reminders(bot) == []
    await engine.send_reminders(at(12, 0))
    await engine.send_reminders(at(12, 1))

    sent = reminders(bot)
    assert [m.chat_id for m in sent] == GROUP_57
    assert all(m.text == "⏰ Через 30 мин должны дать свет" for m in sent)


async def test_possible_outage_reminder(bot, engine: Engine, repo: Repo) -> None:
    await store(repo, schedule_day(off=(), possible=range(30, 32)))  # 15:00-16:00

    await engine.send_reminders(at(14, 40))

    sent = reminders(bot)
    assert [m.chat_id for m in sent] == GROUP_57
    assert all(m.text == "⏰ Через 20 мин возможно отключение" for m in sent)


async def test_the_message_shows_the_real_minutes_left_rounded_up(
    bot, engine: Engine, repo: Repo
) -> None:
    await store(repo, schedule_day())

    await engine.send_reminders(at(8, 30) + timedelta(seconds=50))  # 29 min 10 s left

    assert {m.text for m in reminders(bot)} == {"⏰ Через 30 мин отключение (до 12:30)"}


async def test_no_power_return_reminder_across_midnight_while_tomorrow_is_waiting(
    bot, engine: Engine, repo: Repo
) -> None:
    late = range(46, 48)  # off 23:00-24:00
    await store(repo, schedule_day(off=late), waiting_day(TOMORROW))

    await engine.send_reminders(at(23, 30))
    assert reminders(bot) == []

    # Tomorrow is published: off until 00:30, then on.
    await store(repo, schedule_day(off=[0], day=TOMORROW))
    await engine.send_reminders(at(23, 31))
    assert reminders(bot) == []  # power returns at 00:30, 59 min away
    await engine.send_reminders(at(0, 0, TOMORROW))
    await engine.send_reminders(at(0, 10, TOMORROW))

    sent = reminders(bot)
    assert [m.chat_id for m in sent] == GROUP_57
    assert all(m.text == "⏰ Через 30 мин должны дать свет" for m in sent)


async def test_reminders_cross_midnight_into_a_published_tomorrow(
    bot, engine: Engine, repo: Repo
) -> None:
    await store(repo, schedule_day(off=range(46, 48)), schedule_day(off=(), day=TOMORROW))

    await engine.send_reminders(at(23, 30))

    assert {m.text for m in reminders(bot)} == {"⏰ Через 30 мин должны дать свет"}


async def test_outage_reminder_into_tomorrow_shows_when_it_ends(
    bot, engine: Engine, repo: Repo
) -> None:
    await store(repo, schedule_day(off=()), schedule_day(off=range(4), day=TOMORROW))

    await engine.send_reminders(at(23, 45))

    assert {m.text for m in reminders(bot)} == {"⏰ Через 15 мин отключение (до 02:00)"}


async def test_outage_running_into_an_unpublished_tomorrow_has_no_end(
    bot, engine: Engine, repo: Repo
) -> None:
    await store(repo, schedule_day(off=range(46, 48)), waiting_day(TOMORROW))

    await engine.send_reminders(at(22, 40))

    assert {m.text for m in reminders(bot)} == {texts.REMIND_OFF_OPEN.format(minutes=20)}


async def test_outage_ending_at_midnight_ends_at_24(bot, engine: Engine, repo: Repo) -> None:
    await store(repo, schedule_day(off=range(46, 48)), schedule_day(off=(), day=TOMORROW))

    await engine.send_reminders(at(22, 40))

    assert {m.text for m in reminders(bot)} == {"⏰ Через 20 мин отключение (до 24:00)"}


async def test_reminder_minutes_are_per_user(bot, engine: Engine, repo: Repo) -> None:
    await repo.update_user_settings(1, remind_off=15, remind_on=15)
    await store(repo, schedule_day())

    await engine.send_reminders(at(8, 30))
    assert [m.chat_id for m in reminders(bot)] == [2, 3]
    bot.requests.clear()

    await engine.send_reminders(at(8, 44))
    assert reminders(bot) == []
    await engine.send_reminders(at(8, 45))
    (sent,) = reminders(bot)
    assert sent.chat_id == 1
    assert sent.text == "⏰ Через 15 мин отключение (до 12:30)"


async def test_no_reminders_on_an_emergency_or_waiting_day(bot, engine: Engine, repo: Repo) -> None:
    await store(
        repo,
        schedule_day(status=DayStatus.EMERGENCY),
        schedule_day(group="53.1", status=DayStatus.WAITING),
    )

    for minute in range(25, 35):
        await engine.send_reminders(at(8, minute))
    for minute in range(0, 31, 5):
        await engine.send_reminders(at(12, minute))

    assert reminders(bot) == []


async def test_a_change_moving_an_outage_into_the_window_reminds_at_once(
    bot, engine: Engine, repo: Repo
) -> None:
    await store(repo, schedule_day(off=range(24, 28)))  # 12:00-14:00
    await engine.send_reminders(at(8, 44))
    assert reminders(bot) == []

    await store(repo, schedule_day(off=range(18, 28)))  # now 09:00-14:00
    await engine.send_reminders(at(8, 45))

    sent = reminders(bot)
    assert [m.chat_id for m in sent] == GROUP_57
    assert all(m.text == "⏰ Через 15 мин отключение (до 14:00)" for m in sent)


async def test_dst_day_transition_at_03_00_gives_exactly_one_reminder(
    bot, engine: Engine, repo: Repo
) -> None:
    dst_day = date(2026, 10, 25)  # 04:00 EEST becomes 03:00 EET: 03:00-04:00 repeats
    await store(repo, schedule_day(off=range(6, 10), day=dst_day))  # off 03:00-05:00
    start = datetime(2026, 10, 25, 1, 0, tzinfo=KYIV).astimezone(UTC)

    for step in range(5 * 60):  # every real minute from 01:00 to 05:00 EET
        await engine.send_reminders((start + minutes(step)).astimezone(KYIV))

    texts_by_chat: dict[int, list[str]] = {}
    for message in reminders(bot):
        texts_by_chat.setdefault(message.chat_id, []).append(message.text)
    assert texts_by_chat == {
        chat: ["⏰ Через 30 мин отключение (до 05:00)", "⏰ Через 30 мин должны дать свет"]
        for chat in GROUP_57
    }


async def test_quiet_hours_make_reminders_silent(bot, engine: Engine, repo: Repo) -> None:
    await repo.update_user_settings(1, quiet_start=time(8), quiet_end=time(9))
    await store(repo, schedule_day())

    await engine.send_reminders(at(8, 30))

    sent = {m.chat_id: m for m in reminders(bot)}
    assert sorted(sent) == GROUP_57  # nothing is dropped
    assert sent[1].disable_notification is True
    assert sent[2].disable_notification is None


async def test_a_failed_reminder_is_retried_on_the_next_tick(
    bot, engine: Engine, repo: Repo
) -> None:
    await store(repo, schedule_day())
    bot.add_result_for(SendMessage, ok=False, error_code=400, description="Bad Request: oops")

    await engine.send_reminders(at(8, 30))
    bot.requests.clear()
    await engine.send_reminders(at(8, 31))

    (sent,) = reminders(bot)
    assert sent.chat_id == 1
    assert sent.text == "⏰ Через 29 мин отключение (до 12:30)"


async def reminders_by_minute(
    bot, engine: Engine, start: datetime, ticks: int, chat_id: int
) -> dict[str, str]:
    """The reminders `chat_id` gets from `ticks` minute ticks from `start`, by the Kyiv
    wall clock of the tick that sent each."""
    seen: dict[str, str] = {}
    for step in range(ticks):
        now = (start.astimezone(UTC) + minutes(step)).astimezone(KYIV)
        before = len(bot.requests)
        await engine.send_reminders(now)
        for request in bot.requests[before:]:
            if isinstance(request, SendMessage) and request.chat_id == chat_id:
                seen[f"{now:%H:%M}"] = request.text
    return seen


async def test_outage_and_power_return_reminders_have_their_own_minutes(
    bot, engine: Engine, repo: Repo
) -> None:
    await repo.update_user_settings(1, remind_off=30, remind_on=5)
    await store(repo, schedule_day())  # 57.1 is off 09:00-12:30

    sent = await reminders_by_minute(bot, engine, at(8, 0), 5 * 60, chat_id=1)

    assert sent == {
        "08:30": "⏰ Через 30 мин отключение (до 12:30)",
        "12:25": "⏰ Через 5 мин должны дать свет",
    }


async def test_power_return_reminders_can_be_turned_off(bot, engine: Engine, repo: Repo) -> None:
    await repo.update_user_settings(1, remind_on=0)
    await store(repo, schedule_day())

    sent = await reminders_by_minute(bot, engine, at(8, 0), 5 * 60, chat_id=1)

    assert sent == {"08:30": "⏰ Через 30 мин отключение (до 12:30)"}


async def test_outage_reminders_can_be_turned_off(bot, engine: Engine, repo: Repo) -> None:
    await repo.update_user_settings(1, remind_off=0)
    await store(repo, schedule_day(off=range(32, 34), possible=range(30, 32)))

    sent = await reminders_by_minute(bot, engine, at(14, 0), 3 * 60, chat_id=1)

    assert sent == {"16:30": "⏰ Через 30 мин должны дать свет"}  # possible ones go too


async def test_possible_outage_reminders_can_be_turned_off(bot, engine: Engine, repo: Repo) -> None:
    await repo.update_user_settings(1, remind_possible=False)
    # possible 15:00-16:00, then off 16:00-17:00
    await store(repo, schedule_day(off=range(32, 34), possible=range(30, 32)))

    sent = await reminders_by_minute(bot, engine, at(14, 0), 3 * 60, chat_id=1)

    assert sent == {
        "15:30": "⏰ Через 30 мин отключение (до 17:00)",  # possible → off is an outage start
        "16:30": "⏰ Через 30 мин должны дать свет",
    }
    possible = [m.chat_id for m in reminders(bot) if "возможно" in m.text]
    assert possible == [2, 3]


async def test_a_stored_plan_2_reminder_setting_drives_both_reminders(
    bot, engine: Engine, repo: Repo
) -> None:
    await repo.set_settings(1, {"remind_minutes": 15, "language": "ru"})  # as v2 stored it
    await store(repo, schedule_day())

    sent = await reminders_by_minute(bot, engine, at(8, 0), 5 * 60, chat_id=1)

    assert sent == {
        "08:45": "⏰ Через 15 мин отключение (до 12:30)",
        "12:15": "⏰ Через 15 мин должны дать свет",
    }


async def test_each_user_is_reminded_in_their_own_language(
    bot, engine: Engine, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repo.update_user_settings(2, language="uk")
    await store(repo, schedule_day())
    langs: dict[int, str | None] = {}
    remind = engine._notifier.remind

    async def spy(due: list[tuple[Recipient, Any]], now: datetime) -> int:
        langs.update((r.address.chat_id, r.settings.language) for r, _ in due)
        return await remind(due, now)

    monkeypatch.setattr(engine._notifier, "remind", spy)

    await engine.send_reminders(at(8, 30))

    assert langs == {1: "ru", 2: "uk", 3: "ru"}  # passed in, not read again per reminder
    sent = {m.chat_id: m.text for m in bot.requests_of(SendMessage)}
    assert sent == {
        1: RU.REMIND_OFF.format(minutes=30, end="12:30"),
        2: UK.REMIND_OFF.format(minutes=30, end="12:30"),
        3: RU.REMIND_OFF.format(minutes=30, end="12:30"),
    }


# --- send_digests -------------------------------------------------------------

LABEL = f"{STREET}, 1"


def digests(bot) -> list[SendMessage]:
    return [m for m in bot.requests_of(SendMessage) if m.text.startswith("🕐")]


async def scheduled(repo: Repo, chat_id: int, *times: time, **settings: Any) -> None:
    """Give `chat_id` scheduled digests at `times` (and other `settings`)."""
    await repo.update_user_settings(
        chat_id, schedule_mode=ScheduleMode.SCHEDULED, digest_times=times, **settings
    )


async def test_a_digest_is_sent_once_at_its_time_and_pinned(
    bot, engine: Engine, repo: Repo
) -> None:
    await repo.upsert_schedule_day(schedule_day(), at(6, 58))
    await scheduled(repo, 1, time(7))

    await engine.send_digests(at(6, 59))
    assert bot.requests == []

    await engine.send_digests(at(7, 0))
    await engine.send_digests(at(7, 1))

    assert bot.calls == [SendMessage, PinChatMessage]  # once, to user 1 only, then pinned
    (sent,) = bot.requests_of(SendMessage)
    heading = texts.DIGEST_HEADING.format(time="07:00")
    expected = render_schedule_message(
        heading,
        LABEL,
        schedule_day(),
        None,
        at(7, 0),
        style=style_for(UserSettings(language="ru")),
        updated_at=at(6, 58),
    )
    assert (sent.chat_id, sent.text) == (1, expected)
    assert sent.disable_notification is None  # with sound
    (pin,) = bot.requests_of(PinChatMessage)
    [address] = await repo.addresses_of(1)
    record = await repo.get_pin(address.id)
    assert (pin.chat_id, pin.message_id) == (1, record.message_id)
    assert (record.heading, record.kind) == (heading, PinKind.DIGEST)


async def test_a_late_tick_sends_a_digest_within_15_min_and_never_later(
    bot, engine: Engine, repo: Repo
) -> None:
    await store(repo, schedule_day())
    await scheduled(repo, 1, time(7))
    await scheduled(repo, 2, time(7, 5))

    await engine.send_digests(at(7, 16))  # e.g. the first tick after a restart

    assert [m.chat_id for m in digests(bot)] == [2]  # 11 min late; user 1's is 16 min late
    bot.requests.clear()
    for minute in range(17, 60):
        await engine.send_digests(at(7, minute))
    assert bot.requests == []


async def test_a_failed_digest_is_retried_on_the_next_tick(bot, engine: Engine, repo: Repo) -> None:
    await store(repo, schedule_day())
    await scheduled(repo, 1, time(7))
    bot.add_result_for(SendMessage, ok=False, error_code=400, description="Bad Request: oops")

    await engine.send_digests(at(7, 0))
    assert bot.requests_of(PinChatMessage) == []  # nothing sent, nothing pinned
    await engine.send_digests(at(7, 1))
    await engine.send_digests(at(7, 2))

    assert [m.chat_id for m in digests(bot)] == [1, 1]  # the failed try and one retry
    assert [p.chat_id for p in bot.requests_of(PinChatMessage)] == [1]


async def test_the_digest_carries_tomorrow_only_in_digest_mode(
    bot, engine: Engine, repo: Repo
) -> None:
    await store(repo, schedule_day(), schedule_day(off=range(4), day=TOMORROW))  # published
    await scheduled(repo, 1, time(21, 30), tomorrow_mode=TomorrowMode.DIGEST)
    await scheduled(repo, 2, time(21, 30))  # tomorrow's schedule comes at once
    await scheduled(repo, 3, time(21, 30), tomorrow_mode=TomorrowMode.OFF)

    await engine.send_digests(at(21, 30))

    sent = {m.chat_id: m.text for m in digests(bot)}
    assert sorted(sent) == GROUP_57
    assert sent[1].index("Сегодня, 13 октября") < sent[1].index("Завтра, 14 октября")
    assert "❌ 00:00–02:00" in sent[1]
    assert "Завтра" not in sent[2]
    assert "Завтра" not in sent[3]


async def test_scheduled_only_users_get_the_schedule_with_their_digests_only(
    bot, engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    # «🕐 Только по расписанию»: no change notices, tomorrow inside the digests
    await scheduled(repo, 1, time(21, 30), today_changes=False, tomorrow_mode=TomorrowMode.DIGEST)
    await engine.poll_yasno(T0)
    yasno.payload["57.1"]["today"]["slots"] = CHANGED_57  # adds 16:00-18:00
    yasno.etag = '"v2"'
    await engine.poll_yasno(T0 + minutes(2))
    yasno.payload["57.1"]["tomorrow"].update(
        status="ScheduleApplies",
        slots=[
            {"start": 0, "end": 120, "type": "Definite"},
            {"start": 120, "end": 1440, "type": "NotPlanned"},
        ],
    )
    yasno.etag = '"v3"'
    await engine.poll_yasno(at(20, 30))  # tomorrow is published

    pushed = [m.chat_id for m in notifications(bot)]
    assert pushed.count(2) == 2  # the change and tomorrow's schedule
    assert 1 not in pushed  # only its pinned message followed
    assert 1 in {e.chat_id for e in bot.requests_of(EditMessageText)}
    bot.requests.clear()

    await engine.send_digests(at(21, 30))

    (sent,) = notifications(bot)
    assert sent.chat_id == 1
    assert sent.text.startswith(texts.DIGEST_HEADING.format(time="21:30") + "\n\n")
    assert "❌ 16:00–18:00" in sent.text  # today's change
    assert "Завтра, 14 октября" in sent.text
    assert "❌ 00:00–02:00" in sent.text


@pytest.mark.parametrize(
    ("day", "digest_at", "sent_at"),
    [
        # 04:00 EEST becomes 03:00 EET: the first 03:30 counts, the repeated one does not
        (date(2026, 10, 25), time(3, 30), ["03:30 +0300"]),
        (date(2026, 10, 25), time(4, 0), ["04:00 +0200"]),
        # 03:00 EET becomes 04:00 EEST: the skipped 03:30 is read as 04:30 summer time
        (date(2027, 3, 28), time(3, 30), ["04:30 +0300"]),
        (date(2027, 3, 28), time(4, 20), ["04:20 +0300"]),
    ],
)
async def test_digests_are_sent_once_across_dst_changes(
    bot, engine: Engine, repo: Repo, day: date, digest_at: time, sent_at: list[str]
) -> None:
    await scheduled(repo, 1, digest_at)
    start = datetime.combine(day, time(1), KYIV).astimezone(UTC)

    sent: list[str] = []
    for step in range(5 * 60):  # every real minute for 5 h from 01:00
        now = (start + minutes(step)).astimezone(KYIV)
        before = len(digests(bot))
        await engine.send_digests(now)
        if len(digests(bot)) > before:
            sent.append(f"{now:%H:%M %z}")

    assert sent == sent_at


# --- planned schedule ---------------------------------------------------------

UNKNOWN_DAY = (SlotState.UNKNOWN,) * SLOTS_PER_DAY


def mirror_day(off: Iterable[int], group: str = "57.1", day: date = TODAY) -> ScheduleDay:
    """The planned copy of a mirror day that is off in slots `off`."""
    return replace(schedule_day(off, day=day, group=group), source=MIRROR_SOURCE)


async def test_a_published_day_becomes_the_planned_schedule(engine: Engine, repo: Repo) -> None:
    await engine.poll_yasno(T0)

    assert await engine.planned("57.1", TODAY) == schedule_day()  # YASNO: off 09:00-12:30
    record = await repo.get_planned_record("57.1", TODAY)
    assert (record.day.source, record.captured_at) == (YASNO_SOURCE, T0)
    assert await engine.planned("57.1", TOMORROW) is None  # tomorrow is still waiting


async def test_a_day_without_outages_is_planned_as_power_all_day(
    engine: Engine, yasno: FakeYasno
) -> None:
    yasno.payload["57.1"]["today"].update(status="NoOutages", slots=[])

    await engine.poll_yasno(T0)

    assert await engine.planned("57.1", TODAY) == schedule_day(off=())


@pytest.mark.parametrize(
    "status",
    [
        "EmergencyShutdowns",  # as on 2026-10-14, with empty slots
        "WaitingForSchedule",
        "ScheduleApplies",  # but empty
    ],
)
async def test_a_day_without_a_schedule_keeps_the_earlier_planned_copy(
    engine: Engine, repo: Repo, yasno: FakeYasno, status: str
) -> None:
    await engine.poll_yasno(T0)
    planned = await repo.get_planned_record("57.1", TODAY)
    assert planned is not None
    yasno.payload["57.1"]["today"].update(status=status, slots=[])
    yasno.etag = '"v2"'

    await engine.poll_yasno(T0 + minutes(2))

    assert (await repo.get_schedule_day("57.1", TODAY)).slots == UNKNOWN_DAY
    assert await repo.get_planned_record("57.1", TODAY) == planned  # not even re-stamped


async def test_a_schedule_only_a_forced_fetch_stored_is_planned_when_the_emergency_starts(
    engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    await engine.poll_yasno(T0)
    yasno.payload["57.1"]["today"]["slots"] = CHANGED_57  # adds 16:00-18:00
    yasno.etag = '"v2"'
    assert await fetch_schedule(yasno, repo, T0 + minutes(1))  # «Обновить» stores it itself
    yasno_emergency(yasno)
    yasno.etag = '"v3"'
    seen: list[ScheduleDay | None] = []  # the plan when the notifier hears of the emergency
    original = engine._notifier.schedule_changes

    async def spy(batch, now) -> None:
        for _, new in batch:
            if new.status is DayStatus.EMERGENCY:
                seen.append(await engine.planned(new.group_key, new.day))
        await original(batch, now)

    engine._notifier.schedule_changes = spy  # type: ignore[method-assign]

    await engine.poll_yasno(T0 + minutes(3))

    expected = schedule_day(off=[*range(18, 25), *range(32, 36)])
    assert await engine.planned("57.1", TODAY) == expected
    assert (await repo.get_planned_record("57.1", TODAY)).captured_at == T0 + minutes(1)
    assert seen == [expected]  # already up to date for the emergency message


async def test_the_mirror_fills_the_plan_of_an_emergency_day_yasno_never_published(
    engine: Engine, repo: Repo, yasno: FakeYasno, mirror: FakeMirror
) -> None:
    yasno_emergency(yasno)  # from the first poll on, so YASNO never showed today's plan
    await engine.poll_yasno(T0)
    assert await engine.planned("57.1", TODAY) is None
    mirror.payload = mirror_payload({"57.1": hours(off={10, 11, 12}), "53.1": hours(off={1, 2})})

    await engine.poll_mirror(T0)  # a cross-check

    assert await engine.planned("57.1", TODAY) == mirror_day(off=range(18, 24))  # 09:00-12:00
    assert (await repo.get_schedule_day("57.1", TODAY)).status is DayStatus.EMERGENCY
    # 53.1 has no emergency: its plan stays YASNO's, whatever the mirror says
    assert await engine.planned("53.1", TODAY) == await repo.get_schedule_day("53.1", TODAY)

    off_9_to_12 = [
        {"start": 0, "end": 540, "type": "NotPlanned"},
        {"start": 540, "end": 720, "type": "Definite"},
        {"start": 720, "end": 1440, "type": "NotPlanned"},
    ]
    yasno.payload["57.1"]["today"].update(status="ScheduleApplies", slots=off_9_to_12)
    yasno.etag = '"v2"'  # the emergency is over, with the plan the mirror had
    await engine.poll_yasno(T0 + minutes(2))

    assert await engine.planned("57.1", TODAY) == schedule_day(off=range(18, 24))  # YASNO's


@pytest.mark.parametrize(
    ("update", "source"),
    [
        ("12.10.2026 20:40", YASNO_SOURCE),  # DTEK's data predates YASNO's 08:00 copy
        ("13.10.2026 08:30", MIRROR_SOURCE),  # DTEK updated it after YASNO's copy
        (None, YASNO_SOURCE),  # unknown age: YASNO, the primary source, stays
        ("2026-10-13T08:30", YASNO_SOURCE),  # not DTEK's format: unknown age too
    ],
)
async def test_the_mirror_replaces_only_an_older_yasno_plan(
    engine: Engine, yasno: FakeYasno, mirror: FakeMirror, update: str | None, source: str
) -> None:
    await engine.poll_yasno(T0)  # the plan from YASNO at 08:00: off 09:00-12:30
    yasno_emergency(yasno)
    yasno.etag = '"v2"'
    await engine.poll_yasno(T0 + minutes(40))
    mirror.payload = mirror_payload({"57.1": hours(off={17, 18})}, update=update)

    await engine.poll_mirror(T0 + minutes(45))

    expected = schedule_day() if source == YASNO_SOURCE else mirror_day(off=range(32, 36))
    assert await engine.planned("57.1", TODAY) == expected


async def test_plan_freshness_compares_real_time_across_the_dst_change(
    engine: Engine, repo: Repo, mirror: FakeMirror
) -> None:
    dst_day = date(2026, 10, 25)  # 04:00 EEST becomes 03:00 EET: 03:00-04:00 repeats
    captured = datetime(2026, 10, 25, 3, 10, fold=1, tzinfo=KYIV)  # the second 03:10, 01:10 UTC
    await repo.upsert_planned_day(schedule_day(day=dst_day), YASNO_SOURCE, captured)
    await store(repo, schedule_day(day=dst_day, status=DayStatus.EMERGENCY))
    # DTEK's update at the first 03:20 (00:20 UTC) is older than YASNO's copy.
    mirror.payload = mirror_payload(
        {"57.1": hours(off={17, 18})}, day=dst_day, update="25.10.2026 03:20"
    )

    await engine.poll_mirror(datetime(2026, 10, 25, 3, 30, fold=1, tzinfo=KYIV))

    assert await engine.planned("57.1", dst_day) == schedule_day(day=dst_day)


async def test_the_mirror_fallback_plans_its_days_and_the_held_emergency_days(
    engine: Engine, yasno: FakeYasno, mirror: FakeMirror
) -> None:
    yasno_emergency(yasno)
    await engine.poll_yasno(T0)
    mirror.payload = mirror_payload({"57.1": hours(off={10, 11, 12}), "53.1": hours(off={1, 2})})
    yasno.error = SourceError("HTTP 503")
    for minute in range(2, 12, 2):
        await engine.poll_yasno(T0 + minutes(minute))

    await engine.poll_mirror(T0 + minutes(11))  # the mirror is the data source now

    assert await engine.planned("57.1", TODAY) == mirror_day(off=range(18, 24))  # held back
    assert await engine.planned("53.1", TODAY) == mirror_day(off=range(4), group="53.1")


async def test_an_empty_mirror_day_never_becomes_the_plan(
    engine: Engine, yasno: FakeYasno, mirror: FakeMirror
) -> None:
    await engine.poll_yasno(T0)
    yasno_emergency(yasno)
    yasno.etag = '"v2"'
    await engine.poll_yasno(T0 + minutes(2))
    mirror.payload = mirror_payload({"57.1": {}}, update="13.10.2026 09:00")  # no known hours

    await engine.poll_mirror(T0 + minutes(5))

    assert await engine.planned("57.1", TODAY) == schedule_day()


# --- announce_update ----------------------------------------------------------

BLOCKED = "Forbidden: bot was blocked by the user"


@pytest.fixture
def release() -> datetime:
    """The update's release date: users who registered before it are told of it."""
    return jobs_module.ANNOUNCE_BEFORE


def announcements(bot) -> list[SendMessage]:
    return [m for m in bot.requests_of(SendMessage) if m.text in Texts.ANNOUNCE_PLAN6.variants]


async def test_the_update_is_announced_once_to_each_earlier_user(
    bot,
    engine: Engine,
    repo: Repo,
    sleeps: list[float],
    release: datetime,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.engine.jobs")
    await repo.add_user(5, T0, language="ru")  # no address yet: told too

    await engine.announce_update(release)

    assert bot.calls == [SendMessage] * 5  # not a schedule message: never pinned
    sent = bot.requests_of(SendMessage)
    assert [m.chat_id for m in sent] == [*EVERYONE, 5]
    for message in sent:
        assert message.text == texts.ANNOUNCE_PLAN6
        assert message.disable_notification is True  # silent, whatever the hour
        assert message.reply_markup == keyboards.main_menu(texts)  # the new «📍 Адреса» button
    assert sleeps == [0.05] * 4  # between users
    assert "Update announcement: 5 sent, 0 not sent" in caplog.text
    bot.requests.clear()

    await engine.announce_update(release + minutes(30))  # the next start

    assert bot.requests == []


async def test_the_update_is_announced_in_each_users_language(
    bot, engine: Engine, repo: Repo, release: datetime
) -> None:
    await repo.update_user_settings(2, language="uk")
    await repo.add_user(5, T0)  # registered before languages: nothing stored yet

    await engine.announce_update(release)

    sent = {m.chat_id: m for m in announcements(bot)}
    assert sorted(sent) == [*EVERYONE, 5]
    for chat_id, t in ((1, RU), (2, UK), (5, UK)):
        message = sent[chat_id]
        assert (message.text, message.reply_markup) == (t.ANNOUNCE_PLAN6, keyboards.main_menu(t))


def test_the_release_key_is_per_chat() -> None:
    assert ANNOUNCE_KEY == "announce:plan6"
    assert not any(ANNOUNCE_KEY.startswith(prefix) for prefix in ADDRESS_KEY_PREFIXES)


async def test_a_user_told_of_plan3_is_told_of_plan6_once(
    bot, engine: Engine, repo: Repo, release: datetime
) -> None:
    await repo.mark_delivered("announce:plan3", 1, T0)

    await engine.announce_update(release)

    sent = [m for m in announcements(bot) if m.chat_id == 1]
    assert [m.text for m in sent] == [texts.ANNOUNCE_PLAN6]
    bot.requests.clear()

    await engine.announce_update(release + minutes(30))  # the next start

    assert bot.requests == []


async def test_users_who_registered_after_the_release_are_not_told(
    bot, engine: Engine, repo: Repo, release: datetime
) -> None:
    await repo.add_user(5, release + minutes(1), language="ru")  # /start gave them the keyboard

    await engine.announce_update(release + minutes(2))

    assert [m.chat_id for m in announcements(bot)] == EVERYONE


async def test_a_failed_announcement_is_retried_on_the_next_start_unless_the_bot_is_blocked(
    bot, engine: Engine, release: datetime
) -> None:
    bot.add_result_for(SendMessage, ok=False, error_code=403, description=BLOCKED)  # chat 1
    bot.add_result_for(SendMessage, ok=False, error_code=500, description="Server Error")  # 2

    await engine.announce_update(release)
    bot.requests.clear()
    await engine.announce_update(release + minutes(30))  # the next start

    assert [m.chat_id for m in announcements(bot)] == [2]  # chat 1 blocked the bot


async def test_the_update_is_announced_only_in_the_days_after_the_release(
    bot, engine: Engine, release: datetime
) -> None:
    # Real elapsed time, not wall-clock days: the window may span the DST change.
    end = (release.astimezone(UTC) + jobs_module.ANNOUNCE_FOR).astimezone(KYIV)
    await engine.announce_update(end)
    assert bot.requests == []

    await engine.announce_update(end - minutes(1))
    assert [m.chat_id for m in announcements(bot)] == EVERYONE


async def test_a_restart_after_the_announcement_marks_are_pruned_sends_nothing(
    bot, engine: Engine, repo: Repo, release: datetime
) -> None:
    deploy = release - timedelta(days=1)  # the earliest deploy ANNOUNCE_BEFORE allows for
    await engine.announce_update(deploy)
    pruning = deploy + DELIVERY_RETENTION + timedelta(seconds=30)  # the first run forgetting them
    await engine.midnight_rollover(pruning)
    assert not await repo.unmark_delivered(ANNOUNCE_KEY, 1)  # forgotten
    bot.requests.clear()

    await engine.announce_update(pruning + minutes(1))  # a restart

    assert bot.requests == []


# --- scheduling ---------------------------------------------------------------


async def test_schedule_adds_every_job_in_kyiv_time(engine: Engine) -> None:
    scheduler = AsyncIOScheduler(timezone=KYIV)

    engine.schedule(scheduler)

    jobs = {job.id: job for job in scheduler.get_jobs()}
    intervals = {
        "poll_yasno": timedelta(seconds=120),
        "poll_tg": timedelta(seconds=90),
        "poll_mirror": timedelta(minutes=5),
        "stale_watch": timedelta(minutes=5),
        "reresolve_groups": timedelta(hours=6),
        "send_reminders": timedelta(seconds=60),
        "send_digests": timedelta(seconds=60),
    }
    assert set(jobs) == {*intervals, "midnight_rollover", "announce_update"}
    for job_id, interval in intervals.items():
        assert jobs[job_id].trigger.interval == interval
    rollover = jobs["midnight_rollover"].trigger
    assert str(rollover) == "cron[hour='0', minute='0', second='30']"
    assert rollover.timezone == KYIV
    announce = jobs["announce_update"].trigger
    assert isinstance(announce, DateTrigger)  # once
    assert announce.run_date == T0 + timedelta(seconds=20)
    assert announce.run_date.tzinfo == KYIV


async def test_the_dtek_house_jobs_run_when_its_client_is_wired(
    make_engine: Callable[..., Engine],
) -> None:
    unwired, wired = AsyncIOScheduler(timezone=KYIV), AsyncIOScheduler(timezone=KYIV)

    make_engine().schedule(unwired)
    make_engine(dtek=FakeDtek()).schedule(wired)

    assert unwired.get_job("poll_dtek_house") is None
    assert unwired.get_job("deliver_dtek_changes") is None
    job = wired.get_job("poll_dtek_house")
    assert job is not None
    assert job.trigger.interval == timedelta(seconds=30)
    assert job.trigger.jitter is None  # the client already jitters its gap
    assert job.trigger.timezone == KYIV
    assert job.next_run_time == T0 + timedelta(seconds=60)
    deliver = wired.get_job("deliver_dtek_changes")  # the notices of the poll's changes
    assert deliver is not None
    assert deliver.trigger.interval == timedelta(seconds=15)
    assert deliver.trigger.timezone == KYIV
    assert deliver.next_run_time == T0 + timedelta(seconds=20)


async def test_a_pinned_digest_without_tomorrow_gets_it_on_the_next_refresh(
    bot, engine: Engine, repo: Repo
) -> None:
    await store(repo, schedule_day(), schedule_day(off=range(4), day=TOMORROW))  # published
    await scheduled(repo, 2, time(21, 30))  # tomorrow comes at once, not with digests
    await engine.refresh_pinned(at(21, 0))  # everyone has a pinned message
    bot.requests.clear()

    await engine.send_digests(at(21, 30))
    (digest,) = digests(bot)
    assert "Завтра" not in digest.text
    bot.requests.clear()

    await engine.refresh_pinned(at(21, 32))

    (edit,) = bot.requests_of(EditMessageText)
    assert edit.chat_id == 2
    assert edit.text.startswith(texts.DIGEST_HEADING.format(time="21:30") + "\n\n")
    assert "Завтра, 14 октября" in edit.text
    bot.requests.clear()
    await engine.refresh_pinned(at(21, 34))
    assert bot.requests == []


async def test_refresh_leaves_a_just_saved_address_to_pin_its_own_schedule(
    bot, engine: Engine, repo: Repo, add_address: AddAddress
) -> None:
    await store(repo, schedule_day())
    await add_address(repo, 5, bank="left", resolved_at=T0)  # saved just now

    await engine.refresh_pinned(T0 + timedelta(seconds=10))

    assert 5 not in {m.chat_id for m in bot.requests_of(SendMessage)}  # its flow pins its reply
    bot.requests.clear()
    await engine.refresh_pinned(T0 + minutes(3))  # e.g. its own pin failed
    assert [m.chat_id for m in bot.requests_of(SendMessage)] == [5]


async def test_a_digest_footer_counts_a_not_modified_poll_as_confirmation(
    bot, engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    await scheduled(repo, 1, time(21, 30))
    await engine.poll_yasno(at(14, 2))  # 200
    yasno.not_modified = True
    await engine.poll_yasno(at(21, 28))  # 304: unchanged since 14:02
    bot.requests.clear()

    await engine.send_digests(at(21, 30))

    (digest,) = digests(bot)
    assert digest.text.endswith(texts.UPDATED_AT.format(time="21:28"))
    assert (await repo.get_schedule_record("57.1", TODAY)).fetched_at == at(14, 2)


class _BadGatewayFor(BaseRequestMiddleware):
    """Telegram's front proxy answers the `nth` `method` request (default: the first
    message) to `chat_id` with an HTML 502 page; the request is not recorded."""

    def __init__(self, chat_id: int, method: type = SendMessage, nth: int = 1) -> None:
        self.chat_id, self.method, self.left = chat_id, method, nth

    async def __call__(self, make_request: Any, bot: Any, method: Any) -> Any:
        if self.left and isinstance(method, self.method) and method.chat_id == self.chat_id:
            self.left -= 1
            if not self.left:
                page = "<html><body>" + "<h1>502 Bad Gateway</h1>" * 20 + "</body></html>"
                bot.session.check_response(bot=bot, method=method, status_code=502, content=page)
        return await make_request(bot, method)


async def test_an_undecodable_answer_neither_stops_the_announcement_nor_loses_it(
    bot, engine: Engine, release: datetime
) -> None:
    bot.session.middleware(_BadGatewayFor(2))

    await engine.announce_update(release)
    assert [m.chat_id for m in announcements(bot)] == [1, 3, 4]  # chat 2 got an HTML answer
    bot.requests.clear()

    await engine.announce_update(release + minutes(30))  # the next start
    assert [m.chat_id for m in announcements(bot)] == [2]


async def test_an_undecodable_pin_answer_loses_no_message_of_the_poll(
    bot, engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    await engine.poll_yasno(T0)
    bot.requests.clear()
    yasno.payload["57.1"]["today"]["slots"] = CHANGED_57
    yasno.payload["57.1"]["tomorrow"].update(
        status="ScheduleApplies",
        slots=[
            {"start": 0, "end": 120, "type": "Definite"},
            {"start": 120, "end": 1440, "type": "NotPlanned"},
        ],
    )
    yasno.etag = '"v2"'
    bot.session.middleware(_BadGatewayFor(1, PinChatMessage))  # the pin of today's message

    await engine.poll_yasno(T0 + minutes(2))

    for chat_id in GROUP_57:
        sent = [m for m in bot.requests_of(SendMessage) if m.chat_id == chat_id]
        assert [m.text.startswith(texts.TODAY_CHANGED) for m in sent] == [True, False]
        assert sent[1].text.startswith(texts.TOMORROW_PUBLISHED)
        assert [m.disable_notification for m in sent] == [True, None]  # the last one rings
    assert (await repo.get_pin((await primary(repo, 1)).id)).kind == PinKind.TOMORROW
    assert (await repo.get_source_state(YASNO_SOURCE)).etag == '"v2"'


async def test_refresh_pinned_goes_on_after_an_undecodable_answer(
    bot, engine: Engine, repo: Repo, caplog: pytest.LogCaptureFixture
) -> None:
    await engine.poll_yasno(T0)
    await repo.upsert_schedule_day(schedule_day(off=range(30, 34)), T0)  # stored behind its back
    bot.requests.clear()
    bot.session.middleware(_BadGatewayFor(1, EditMessageText))

    await engine.refresh_pinned(T0 + minutes(2))

    assert [e.chat_id for e in bot.requests_of(EditMessageText)] == [2, 3]  # 1 got HTML
    assert "Pinned message of address 1 in chat 1 not updated" in caplog.text
    assert "</html>" not in caplog.text  # only the start of the page is logged
    bot.requests.clear()
    await engine.refresh_pinned(T0 + minutes(4))  # chat 1's edit is retried
    assert [e.chat_id for e in bot.requests_of(EditMessageText)] == [1]


async def test_an_undecodable_lift_answer_does_not_stop_the_other_chats_lift(
    bot, engine: Engine, repo: Repo, caplog: pytest.LogCaptureFixture
) -> None:
    await store(repo, schedule_day())
    await engine.refresh_pinned(T0)
    home_1, home_2 = await primary(repo, 1), await primary(repo, 2)
    old_1 = await repo.get_pin(home_1.id)
    await add_second(repo, 1, "57.1", name=WORK)
    await add_second(repo, 2, "57.1", name=DACHA)
    bot.requests.clear()
    # Chat 1's messages in this pass: its second address's pin, then the lift.
    bot.session.middleware(_BadGatewayFor(1, SendMessage, nth=2))

    await engine.refresh_pinned(T0 + minutes(2))

    assert (await repo.get_pin(home_1.id)).message_id == old_1.message_id  # not lifted
    assert "Primary pin of chat 1 not lifted" in caplog.text
    assert "</html>" not in caplog.text
    lifted = [m for m in bot.requests_of(SendMessage) if m.chat_id == 2][-1]
    assert named(lifted) == (name_line(home_2), texts.PIN_HEADING_NEUTRAL)
    pin_2 = [p for p in bot.requests_of(PinChatMessage) if p.chat_id == 2][-1]
    assert (await repo.get_pin(home_2.id)).message_id == pin_2.message_id


async def test_a_stale_or_too_late_release_date_is_a_warning(
    bot, engine: Engine, release: datetime, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.engine.jobs")

    await engine.announce_update(release + timedelta(days=6))  # deployed after the window
    await engine.announce_update(release - timedelta(days=2))  # its marks could be pruned early

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("over since" in w for w in warnings)
    assert any("over a day ahead" in w for w in warnings)


# --- history ------------------------------------------------------------------

UPDATED_ON = datetime(2026, 10, 12, 17, 48, 14, tzinfo=UTC)  # every group's updatedOn
INTRADAY = "💡Київ: оновлені графіки відключень на сьогодні"
NON_KYIV = "‼️Дніпропетровщина: екстрені відключення застосовані"


async def history(repo: Repo, kind: HistoryKind) -> list[HistoryEvent]:
    return [stored.event for stored in await repo.history_events(kind)]


def tg_post(post_id: int, at: datetime, kind: str, **payload: Any) -> HistoryEvent:
    """The history row of a recognised Kyiv post (never its text)."""
    payload = {"districts": [], "partial": False, "stale": False, **payload, "class": kind}
    ref = f"{CHANNEL}/{post_id}"
    return HistoryEvent(HistoryKind.TG_POST, at, TG_SOURCE, "kyiv", ref, payload, f"tg:{ref}")


def emergency_event(
    kind: HistoryKind, at: datetime, post_id: int | None, started: datetime, *, announced: bool
) -> HistoryEvent:
    """The history row of a Kyiv emergency event."""
    ref = None if post_id is None else f"{CHANNEL}/{post_id}"
    started_at = started.isoformat()
    payload = {"started_at": started_at, "announced": announced}
    return HistoryEvent(kind, at, TG_SOURCE, "kyiv", ref, payload, f"em:kyiv:{started_at}:{kind}")


async def test_the_first_yasno_poll_records_every_day_as_a_version(
    engine: Engine, repo: Repo, yasno: FakeYasno, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.engine.jobs")

    await engine.poll_yasno(T0)

    versions = await repo.schedule_versions(source=YASNO_SOURCE)
    days = from_yasno(yasno.payload)
    assert [v.day for v in versions] == days
    assert {(v.seen_at, v.source_updated_at, v.origin) for v in versions} == {
        (T0, UPDATED_ON, "live")
    }
    assert all(v.source_updated_at.tzinfo == KYIV for v in versions)
    n = len(days)
    assert f"YASNO poll ok: {n} days, {n} changed, {n} versions recorded" in caplog.text


async def test_unchanged_yasno_data_adds_no_versions(
    engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    await engine.poll_yasno(T0)
    first = await repo.history_counts()

    yasno.not_modified = True
    await engine.poll_yasno(T0 + minutes(2))  # 304
    assert await repo.history_counts() == first

    yasno.not_modified = False
    await engine.poll_yasno(T0 + minutes(4))  # 200 with the same content
    assert await repo.history_counts() == first


async def test_a_changed_day_adds_exactly_one_version(
    engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    await engine.poll_yasno(T0)
    before = len(await repo.schedule_versions())
    yasno.payload["57.1"]["today"]["slots"] = CHANGED_57  # adds 16:00-18:00
    yasno.etag = '"v2"'

    await engine.poll_yasno(T0 + minutes(2))

    assert len(await repo.schedule_versions()) == before + 1
    old, new = await repo.schedule_versions("57.1", TODAY, YASNO_SOURCE)
    assert (old.day, old.seen_at) == (schedule_day(), T0)
    assert new.day == schedule_day(off=[*range(18, 25), *range(32, 36)])
    assert new.seen_at == T0 + minutes(2)


async def test_tomorrow_being_published_follows_its_waiting_version(
    engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    await engine.poll_yasno(T0)
    yasno.payload["57.1"]["tomorrow"].update(
        status="ScheduleApplies",
        slots=[
            {"start": 0, "end": 120, "type": "Definite"},
            {"start": 120, "end": 1440, "type": "NotPlanned"},
        ],
    )
    yasno.etag = '"v2"'

    await engine.poll_yasno(at(20, 30))

    versions = await repo.schedule_versions("57.1", TOMORROW, YASNO_SOURCE)
    assert [(v.day.status, v.seen_at) for v in versions] == [
        (DayStatus.WAITING, T0),
        (DayStatus.SCHEDULE_APPLIES, at(20, 30)),
    ]


async def test_a_yasno_emergency_and_its_end_are_versions(
    engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    normal = deepcopy(yasno.payload)
    await engine.poll_yasno(T0)
    yasno_emergency(yasno)
    yasno.etag = '"v2"'
    await engine.poll_yasno(T0 + minutes(2))
    yasno.payload, yasno.etag = normal, '"v3"'

    await engine.poll_yasno(T0 + minutes(4))

    versions = await repo.schedule_versions("57.1", TODAY, YASNO_SOURCE)
    assert [(v.day.status, v.seen_at) for v in versions] == [
        (DayStatus.SCHEDULE_APPLIES, T0),
        (DayStatus.EMERGENCY, T0 + minutes(2)),
        (DayStatus.SCHEDULE_APPLIES, T0 + minutes(4)),
    ]


async def test_mirror_cross_checks_record_every_mirror_day_once(
    engine: Engine,
    repo: Repo,
    yasno: FakeYasno,
    mirror: FakeMirror,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.engine.jobs")
    yasno_emergency(yasno)  # 57.1's today is held back from the mirror
    await engine.poll_yasno(T0)
    mirror.payload = mirror_payload(
        {"57.1": hours(off={10, 11, 12}), "53.1": hours(off={1, 2})}, update="13.10.2026 07:40"
    )

    await engine.poll_mirror(T0)  # a cross-check

    versions = await repo.schedule_versions(source=MIRROR_SOURCE)
    assert [v.day for v in versions] == from_mirror(mirror.payload)
    assert sorted(v.day.group_key for v in versions) == ["53.1", "57.1"]  # the held day too
    updated = datetime(2026, 10, 13, 7, 40, tzinfo=KYIV)
    assert {(v.seen_at, v.source_updated_at) for v in versions} == {(T0, updated)}
    assert "History: 2 mirror versions recorded" in caplog.text
    caplog.clear()

    await engine.poll_mirror(T0 + minutes(5))  # due again: a user's group has an emergency

    assert len(mirror.calls) == 2
    assert len(await repo.schedule_versions(source=MIRROR_SOURCE)) == 2
    assert "mirror versions recorded" not in caplog.text


async def test_the_mirror_fallback_records_each_mirror_day_once(
    engine: Engine, repo: Repo, yasno: FakeYasno, mirror: FakeMirror
) -> None:
    yasno_emergency(yasno)
    await engine.poll_yasno(T0)
    yasno_versions = len(await repo.schedule_versions(source=YASNO_SOURCE))
    mirror.payload = mirror_payload({"57.1": hours(off={10, 11, 12}), "53.1": hours(off={1, 2})})
    yasno.error = SourceError("HTTP 503")
    for minute in range(2, 12, 2):
        await engine.poll_yasno(T0 + minutes(minute))

    await engine.poll_mirror(T0 + minutes(11))  # the mirror is the data source now

    assert (await repo.get_schedule_day("53.1", TODAY)).source == MIRROR_SOURCE  # stored
    versions = await repo.schedule_versions(source=MIRROR_SOURCE)
    assert sorted(v.day.group_key for v in versions) == ["53.1", "57.1"]  # once each
    assert all(v.source_updated_at is None for v in versions)  # no fact.update
    assert len(await repo.schedule_versions(source=YASNO_SOURCE)) == yasno_versions


async def test_kyiv_emergency_posts_and_events_are_recorded(
    engine: Engine, repo: Repo, feed: FakeFeed
) -> None:
    on_at, off_at = T0 - minutes(5), T0 + minutes(1)
    feed.posts = [post(4600, OTHER, T0 - minutes(40)), post(4601, ON_KYIV, on_at)]
    await engine.poll_tg(T0)
    feed.posts.append(post(4605, OFF_KYIV, off_at))

    await engine.poll_tg(T0 + minutes(1.5))

    assert await history(repo, HistoryKind.TG_POST) == [
        tg_post(4601, on_at, "emergency_on"),
        tg_post(4605, off_at, "emergency_off"),
    ]
    on, off = HistoryKind.EMERGENCY_ON, HistoryKind.EMERGENCY_OFF
    assert await history(repo, on) == [emergency_event(on, on_at, 4601, on_at, announced=True)]
    assert await history(repo, off) == [emergency_event(off, off_at, 4605, on_at, announced=True)]
    seen = {s.event.kind: s.seen_at for s in await repo.history_events()}
    assert (seen[on], seen[off]) == (T0, T0 + minutes(1.5))


async def test_a_finished_backlog_emergency_is_recorded_as_not_announced(
    bot, engine: Engine, repo: Repo, feed: FakeFeed
) -> None:
    on_at, off_at = T0 - minutes(180), T0 - minutes(60)
    feed.posts = [post(4600, ON_KYIV, on_at), post(4601, OFF_KYIV, off_at)]

    await engine.poll_tg(T0)  # e.g. the first start, or a restart after downtime

    assert bot.requests == []
    on, off = HistoryKind.EMERGENCY_ON, HistoryKind.EMERGENCY_OFF
    emergency = [s.event for s in await repo.history_events() if s.event.kind in {on, off}]
    assert emergency == [
        emergency_event(on, on_at, 4600, on_at, announced=False),
        emergency_event(off, off_at, 4601, on_at, announced=False),
    ]
    assert len(await history(repo, HistoryKind.TG_POST)) == 2


async def test_a_stale_accident_post_is_recorded_as_stale(
    bot, engine: Engine, repo: Repo, feed: FakeFeed
) -> None:
    posted = T0 - timedelta(hours=12, minutes=1)
    feed.posts = [post(4700, DISTRICT_ACCIDENT, posted)]

    await engine.poll_tg(T0)

    assert notifications(bot) == []
    districts = ["Дарницький", "Дніпровський", "Печерський"]  # sorted
    assert await history(repo, HistoryKind.TG_POST) == [
        tg_post(4700, posted, "district_accident", districts=districts, stale=True)
    ]


async def test_other_recognised_kyiv_posts_are_recorded_and_the_rest_are_not(
    engine: Engine, repo: Repo, feed: FakeFeed
) -> None:
    feed.posts = [
        post(4601, NEIGHBOURHOOD),
        post(4602, TOMORROW_PUBLISHED),
        post(4603, INTRADAY),
        post(4604, NON_KYIV),  # not Kyiv
        post(4605, OTHER),  # Kyiv, but not about outages
    ]

    await engine.poll_tg(T0)

    assert await history(repo, HistoryKind.TG_POST) == [
        tg_post(4601, T0, "attack"),
        tg_post(4602, T0, "tomorrow_published"),
        tg_post(4603, T0, "intraday"),
    ]
    assert {s.event.kind for s in await repo.history_events()} == {HistoryKind.TG_POST}


async def test_an_emergency_without_a_cancellation_is_recorded_as_unclear(
    engine: Engine, repo: Repo, feed: FakeFeed
) -> None:
    feed.posts = [post(4601, ON_KYIV)]
    await engine.poll_tg(T0)
    later = T0 + timedelta(hours=12, minutes=1)

    await engine.poll_tg(later)

    unclear = HistoryKind.EMERGENCY_UNCLEAR
    assert await history(repo, unclear) == [
        emergency_event(unclear, later, 4601, T0, announced=True)
    ]


async def test_a_restored_emergency_without_evidence_is_recorded_without_a_post(
    make_engine: Callable[[], Engine], repo: Repo
) -> None:
    await repo.set_emergency_state(
        EmergencyRecord(scope="kyiv", active=True, kind="on", started_at=T0, evidence=None)
    )
    engine = make_engine()
    await engine.load()
    later = T0 + timedelta(hours=12, minutes=1)

    await engine.poll_tg(later)

    unclear = HistoryKind.EMERGENCY_UNCLEAR
    assert await history(repo, unclear) == [
        emergency_event(unclear, later, None, T0, announced=True)
    ]


async def test_reading_the_same_posts_again_records_nothing_new(
    engine: Engine, repo: Repo, feed: FakeFeed
) -> None:
    feed.posts = [
        post(4600, ON_KYIV, T0 - minutes(30)),
        post(4601, OFF_KYIV, T0 - minutes(10)),
        post(4602, NEIGHBOURHOOD, T0 - minutes(5)),
    ]
    await engine.poll_tg(T0)
    first = await repo.history_events()
    assert len(first) == 5  # three posts, the emergency's start and its end
    await repo.set_last_post_id(CHANNEL, 4599)  # e.g. a crash before the post id was saved

    await engine.poll_tg(T0 + minutes(1.5))

    assert await repo.history_events() == first


async def test_post_texts_never_reach_the_database(
    engine: Engine, repo: Repo, feed: FakeFeed, tmp_path: Path
) -> None:
    by_id = {
        4600: OTHER,
        4601: ON_KYIV,
        4602: NEIGHBOURHOOD,
        4603: DISTRICT_ACCIDENT,
        4604: TOMORROW_PUBLISHED,
        4605: NON_KYIV,
        4606: OFF_KYIV,
    }
    feed.posts = [
        post(i, f"{text} zq-marker-{i}", T0 - minutes(10) + minutes(i - 4600))
        for i, text in by_id.items()
    ]

    await engine.poll_tg(T0)

    assert len(await history(repo, HistoryKind.TG_POST)) == 5  # still recognised
    with closing(sqlite3.connect(tmp_path / "svitlo.db")) as conn:
        dump = "\n".join(conn.iterdump())
    assert f"{CHANNEL}/4603" in dump  # the dump holds the history rows
    assert "zq-marker" not in dump


async def test_each_start_records_where_every_source_left_off(
    make_engine: Callable[[], Engine], repo: Repo
) -> None:
    await repo.record_source_ok(YASNO_SOURCE, T0 - minutes(30))

    await make_engine().load()

    last_ok = {
        "yasno_last_ok_at": (T0 - minutes(30)).isoformat(),
        "mirror_last_ok_at": None,  # never answered
        "tg_last_ok_at": None,
        "dtek_house_last_ok_at": None,  # wired or not: «not watching» stays readable
    }
    started = HistoryEvent(HistoryKind.BOT_START, T0, "bot", payload=last_ok)
    assert await history(repo, HistoryKind.BOT_START) == [started]

    await make_engine().load()  # the next start

    assert await history(repo, HistoryKind.BOT_START) == [started, started]


async def test_feed_outages_are_recorded_once_each_way(
    engine: Engine, repo: Repo, feed: FakeFeed
) -> None:
    feed.error = FeedUnavailable("all feed hosts failed")
    await engine.poll_tg(T0)
    await engine.poll_tg(T0 + minutes(1.5))
    feed.error = None

    await engine.poll_tg(T0 + minutes(3))

    (down,) = await history(repo, HistoryKind.SOURCE_DOWN)
    assert (down.source, down.at) == (TG_SOURCE, T0)
    assert down.payload == {"error": "all feed hosts failed", "last_ok_at": None}
    (up,) = await history(repo, HistoryKind.SOURCE_UP)
    assert (up.source, up.at, up.payload["failures"]) == (TG_SOURCE, T0 + minutes(3), 2)


async def test_posts_are_recorded_after_the_messages_and_before_the_last_post_id(
    engine: Engine, repo: Repo, feed: FakeFeed, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def spy(owner: Any, name: str) -> None:
        original = getattr(owner, name)

        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return await original(*args, **kwargs)

        monkeypatch.setattr(owner, name, wrapper)

    for owner, name in [
        (engine._notifier, "emergency"),
        (engine._notifier, "district_accident"),
        (repo, "record_events"),
        (repo, "set_last_post_id"),
    ]:
        spy(owner, name)
    feed.posts = [post(4601, ON_KYIV, T0 - minutes(5)), post(4602, DISTRICT_ACCIDENT, T0)]

    await engine.poll_tg(T0)

    assert calls == ["emergency", "district_accident", "record_events", "set_last_post_id"]


async def test_broken_history_never_stops_notifications(
    bot,
    engine: Engine,
    repo: Repo,
    yasno: FakeYasno,
    feed: FakeFeed,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await engine.poll_yasno(T0)
    with closing(sqlite3.connect(tmp_path / "svitlo.db")) as conn:
        conn.executescript("DROP TABLE schedule_versions; DROP TABLE history_events;")
    bot.requests.clear()
    yasno.payload["57.1"]["today"]["slots"] = CHANGED_57
    yasno.etag = '"v2"'

    await engine.poll_yasno(T0 + minutes(2))

    assert [m.chat_id for m in notifications(bot)] == GROUP_57
    assert sorted(p.chat_id for p in bot.requests_of(PinChatMessage)) == GROUP_57
    bot.requests.clear()
    feed.posts = [post(4601, ON_KYIV, T0 + minutes(3))]

    await engine.poll_tg(T0 + minutes(4))

    assert sorted(m.chat_id for m in notifications(bot)) == EVERYONE
    assert sorted(p.chat_id for p in bot.requests_of(PinChatMessage)) == EVERYONE
    assert await repo.get_last_post_id(CHANNEL) == 4601
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("History not recorded" in w for w in warnings)


async def test_midnight_logs_how_much_history_is_stored(
    engine: Engine, repo: Repo, yasno: FakeYasno, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.engine.jobs")
    await engine.load()
    await engine.poll_yasno(T0)

    await engine.midnight_rollover(datetime(2026, 10, 14, 0, 0, 30, tzinfo=KYIV))

    n = len(from_yasno(yasno.payload))
    assert f"History: {n} schedule versions, 1 events" in caplog.text


async def test_midnight_survives_broken_history(
    engine: Engine, repo: Repo, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with closing(sqlite3.connect(tmp_path / "svitlo.db")) as conn:
        conn.executescript("DROP TABLE schedule_versions; DROP TABLE history_events;")

    await engine.midnight_rollover(datetime(2026, 10, 14, 0, 0, 30, tzinfo=KYIV))

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("History not counted" in w for w in warnings)


# --- DTEK per-house status (v8; shown to users since v9) ---------------------


def test_the_history_covers_the_watched_sources_and_dtek_only() -> None:
    """Air-raid alerts and Ukrenergo's channel are no longer collected (2026-10-24): no
    job, no source, and every new BOT_START leaves them out."""
    assert HISTORY_SOURCES == (YASNO_SOURCE, MIRROR_SOURCE, TG_SOURCE, DTEK_HOUSE_SOURCE)
    for gone in ("poll_alerts", "poll_ukrenergo", "ALERTS_SOURCE", "UKRENERGO_SOURCE"):
        assert not hasattr(jobs_module, gone) and not hasattr(Engine, gone), gone


def test_the_dtek_house_source_has_a_stale_rule_of_its_own() -> None:
    assert dtek_history.SOURCE == DTEK_HOUSE_SOURCE  # two literals, one source
    assert DTEK_HOUSE_SOURCE in HISTORY_SOURCES  # every BOT_START says where it left off
    assert DTEK_HOUSE_SOURCE not in SOURCES  # not the 30 min rule: an hour, while watching
    assert jobs_module.DTEK_STALE_AFTER == timedelta(hours=1)


async def dtek_rows(repo: Repo) -> list[HistoryEvent]:
    return await history(repo, HistoryKind.DTEK_POLL)


async def test_the_dtek_house_poll_sends_nothing_itself_and_shutdown_writes_its_partial_hour(
    bot, make_engine: Callable[..., Engine], repo: Repo
) -> None:
    dtek = FakeDtek()
    engine = make_engine(dtek=dtek)
    scheduler = AsyncIOScheduler(timezone=KYIV)
    scheduler.start(paused=True)
    for second in range(0, 91, 30):
        await engine.poll_dtek_house(T0 + timedelta(seconds=second))
    assert await dtek_rows(repo) == []  # the hour is not over

    await engine.shutdown(scheduler)

    assert dtek.calls == ["streets", STREET]  # the addresses' one street
    (row,) = await dtek_rows(repo)
    assert (row.at, row.source, row.key) == (
        T0,
        DTEK_HOUSE_SOURCE,
        "dtekpoll:2026-10-13T05:00:00+00:00",
    )
    assert row.payload["window_end"] == T0.isoformat()  # the engine's clock at shutdown
    assert (row.payload["ok"], row.payload["streets"], row.payload["houses"]) == (2, 1, 2)
    assert set(row.payload) == set(dtek_history.POLL_KEYS)
    assert not scheduler.running
    assert bot.requests == []
    statuses = await repo.all_dtek_statuses()  # every address's row, from the 30 s ask
    assert {status.checked_at for status in statuses.values()} == {T0 + timedelta(seconds=30)}
    assert len(statuses) == len(USERS)


async def test_the_engine_hands_handlers_the_pollers_on_demand_check(
    make_engine: Callable[..., Engine], repo: Repo
) -> None:
    dtek = FakeDtek()
    engine = make_engine(dtek=dtek)
    await engine.poll_dtek_house(T0)  # the catalogue
    ids = [address.id for address in await repo.all_addresses()]
    check = engine.dtek_check
    assert check is not None

    await check(ids)  # at the engine's clock

    assert dtek.calls == ["streets", STREET]
    statuses = await repo.dtek_statuses(ids)
    assert {status.checked_at for status in statuses.values()} == {T0}


async def test_an_engine_without_a_dtek_client_asks_nothing_and_writes_no_row(
    bot, engine: Engine, repo: Repo
) -> None:
    scheduler = AsyncIOScheduler(timezone=KYIV)
    scheduler.start(paused=True)

    await engine.poll_dtek_house(T0)
    await engine.shutdown(scheduler)

    assert engine.dtek_check is None  # handlers answer from the stored rows only
    assert await dtek_rows(repo) == []
    assert await repo.all_dtek_statuses() == {}
    assert await repo.get_source_state(DTEK_HOUSE_SOURCE) == SourceState(DTEK_HOUSE_SOURCE)
    assert bot.requests == []


async def dtek_between(engine: Engine, repo: Repo, start: float, end: float) -> None:
    """Run the DTEK poll every 30 s from `start` to `end` hours after T0 (the end left out),
    with every other source fine and `stale_watch` every 5 min."""
    for second in range(int(start * 3600), int(end * 3600), 30):
        now = T0 + timedelta(seconds=second)
        await engine.poll_dtek_house(now)
        if second % 300 == 0:
            for source in SOURCES:
                await repo.record_source_ok(source, now)
            await engine.stale_watch(now)


@pytest.mark.parametrize("reason", ["stub", "forbidden"])  # a 403 stops the polling
async def test_dtek_house_failing_for_an_hour_alerts_the_admin_once(
    bot, make_engine: Callable[..., Engine], repo: Repo, reason: str
) -> None:
    engine = make_engine(dtek=FakeDtek(DtekBlocked(reason)))

    await dtek_between(engine, repo, 0, 1)
    assert bot.requests == []  # an hour is not over yet at 09:00
    await dtek_between(engine, repo, 1, 2)

    (alert,) = bot.requests_of(SendMessage)
    assert alert.chat_id == ADMIN  # users never get a source alert
    assert alert.disable_notification is None  # admin alerts ring
    assert UK.SOURCE_NAMES[DTEK_HOUSE_SOURCE] in alert.text  # the admin chat has no language
    assert "65 хв" in alert.text  # at 09:05
    assert UK.ADMIN_NEVER_OK in alert.text
    assert f"({reason})" in alert.text
    (down,) = [e for e in await history(repo, HistoryKind.SOURCE_DOWN) if e.source == "dtek_house"]
    assert down.at == T0


async def test_the_dtek_house_alert_counts_from_its_last_answer(
    bot, make_engine: Callable[..., Engine], repo: Repo
) -> None:
    dtek = FakeDtek()
    engine = make_engine(dtek=dtek)
    await dtek_between(engine, repo, 0, 0.25)  # the catalogue, then the street at 08:00:30
    dtek.error = DtekBlocked("stub")

    await dtek_between(engine, repo, 0.25, 1)
    assert bot.requests == []
    await dtek_between(engine, repo, 1, 1.5)

    (alert,) = bot.requests_of(SendMessage)
    assert alert.chat_id == ADMIN
    assert "13.10 08:00" in alert.text  # its last answer
    assert "64 хв" in alert.text  # at 09:05


async def test_dtek_house_with_no_street_to_ask_raises_no_stale_alert(
    bot, make_engine: Callable[..., Engine], repo: Repo
) -> None:
    """Every saved address is on a street DTEK does not list: only the daily catalogue is
    asked, so its last answer grows old with nothing wrong."""
    dtek = FakeDtek(listed=False)
    engine = make_engine(dtek=dtek)

    await dtek_between(engine, repo, 0, 3)

    assert dtek.calls == ["streets"]
    assert bot.requests == []


DTEK_ACCIDENT = {
    "sub_type": "Аварійні ремонтні роботи",
    "start_date": "07:10 13.10.2026",
    "end_date": "11:10 13.10.2026",
    "type": "2",
    "sub_type_reason": ["GPV57.1"],
    "voluntarily": None,
    "cek": None,
}
NO_REF_KEY = "HISTORY_REF_KEY is not set: DTEK house refs change on every restart"


async def test_the_configured_ref_key_names_the_houses_in_the_dtek_rows(
    bot, make_engine: Callable[..., Engine], repo: Repo, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    key = SecretStr("zq-engine-ref-key")
    engine = make_engine(dtek=FakeDtek(value=DTEK_ACCIDENT), history_ref_key=key)

    for second in (0, 30):  # the catalogue, then the addresses' one street
        await engine.poll_dtek_house(T0 + timedelta(seconds=second))

    rows = await history(repo, HistoryKind.DTEK_OUTAGE)
    # The four chats live in house 1: three in group 57.1, one in 53.1.
    assert sorted((row.scope, row.ref) for row in rows) == sorted(
        (group, house_ref(b"zq-engine-ref-key", TrackedHouse(STREET, house_key("1"), group, "1")))
        for group in ("57.1", "53.1")
    )
    assert {row.payload["phase"] for row in rows} == {"open"}
    assert "zq-engine-ref-key" not in caplog.text
    assert NO_REF_KEY not in caplog.text
    assert bot.requests == []


async def test_a_wired_engine_without_a_ref_key_warns_once(
    make_engine: Callable[..., Engine], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    make_engine()  # DTEK not collected: no refs to make
    make_engine(dtek=FakeDtek(), history_ref_key=SecretStr("zq-engine-ref-key"))
    assert NO_REF_KEY not in caplog.text

    engine = make_engine(dtek=FakeDtek())
    for second in range(0, 91, 30):
        await engine.poll_dtek_house(T0 + timedelta(seconds=second))

    warnings = [r for r in caplog.records if "HISTORY_REF_KEY" in r.getMessage()]
    assert [(r.levelno, r.getMessage()) for r in warnings] == [(logging.WARNING, NO_REF_KEY)]


# --- DTEK notices (v9) ------------------------------------------------------------

D23 = date(2026, 10, 23)
CITY_SUB_TYPE = "Екстренні відключення (Аварійне без застосування графіку погодинних відключень)"


def on_23(hour: int, minute: int = 0) -> datetime:
    return datetime.combine(D23, time(hour, minute), KYIV)


def dtek_value(start: str, end: str, sub_type: str = "Аварійні ремонтні роботи") -> dict[str, Any]:
    """House 1's raw getHomeNum value with a record, its times as DTEK writes them."""
    return {**DTEK_ACCIDENT, "sub_type": sub_type, "start_date": start, "end_date": end}


async def asked(engine: Engine, dtek: FakeDtek, start: datetime) -> datetime:
    """Run the DTEK poll every 30 s from `start` until it asks house 1's street, then the
    delivery job 15 s later; returns when the street was asked."""
    for i in range(40):
        now = start + timedelta(seconds=30 * i)
        before = len(dtek.calls)
        await engine.poll_dtek_house(now)
        if STREET in dtek.calls[before:]:
            await engine.deliver_dtek_changes(now + timedelta(seconds=15))
            return now
    raise AssertionError(f"house 1's street not asked from {start}")


async def test_the_2026_10_23_records_at_the_owners_house_reach_its_users(
    bot, make_engine: Callable[..., Engine], repo: Repo
) -> None:
    """2026-10-23 at a real house: an accident at 10:47; an emergency record
    in its place at 11:36 (one notice of the new cause); its ETA moved 15:47 → 19:35 → 23:20
    (a notice each); DTEK closed it at 21:04, while the plan says power is on. Then, as the
    2026-10-24 review asked, DTEK lists the closed record again with the same ETA (told, as
    nobody would know otherwise) and closes it once more (told again).

    Every chat lives in house 1: chats 1-3 (Russian) and 5 (Ukrainian) in group 57.1, chat 4
    (Russian) in 53.1, whose day is not stored: its closings make no claim about power."""
    resolved_at = T0 - timedelta(hours=7)
    await repo.add_user(5, resolved_at, language="uk")
    await repo.add_address(5, Location(STREET, "1", 450, "57.1", None, resolved_at))
    dtek = FakeDtek(value=dtek_value("10:47 23.10.2026", "14:51 23.10.2026"))
    engine = make_engine(dtek=dtek)
    await store(repo, schedule_day(range(14, 21), day=D23))  # off 07:00-10:30, then on
    city_23_20 = dtek_value("11:36 23.10.2026", "23:20 23.10.2026", CITY_SUB_TYPE)

    await asked(engine, dtek, on_23(10, 50))  # the catalogue, then the street at 10:50:30
    dtek.value = dtek_value("11:36 23.10.2026", "15:47 23.10.2026", CITY_SUB_TYPE)
    await asked(engine, dtek, on_23(11, 40))  # the 5 min hot ask sees the replacement
    dtek.value = dtek_value("11:36 23.10.2026", "19:35 23.10.2026", CITY_SUB_TYPE)
    await asked(engine, dtek, on_23(14))
    dtek.value = city_23_20
    await asked(engine, dtek, on_23(19))
    dtek.value = None  # no record: gone over 2 h before its ETA, so closed at once
    await asked(engine, dtek, on_23(21, 4))
    dtek.value = city_23_20  # the closed record is back, its ETA unchanged
    await asked(engine, dtek, on_23(21, 20))
    dtek.value = None  # gone again over 10 min before its ETA: closed again
    await asked(engine, dtek, on_23(21, 50))

    told_ru = [
        "🔴 <b>Авария по вашему адресу</b> (ДТЭК): света нет с 10:47, ориентировочно до 14:51.",
        "🔴 <b>ДТЭК изменил причину</b>: экстренные отключения, света нет, ориентировочно до "
        "15:47.",
        "🔁 <b>ДТЭК перенёс время включения</b>: света нет, ориентировочно до 19:35 "
        "(было до 15:47).",
        "🔁 <b>ДТЭК перенёс время включения</b>: света нет, ориентировочно до 23:20 "
        "(было до 19:35).",
    ]
    closed_ru = "🟢 <b>ДТЭК закрыл экстренные отключения (были с 11:36)</b>"
    back_ru = (
        "🔴 <b>ДТЭК снова показывает экстренные отключения по вашему адресу</b>: света нет, "
        "ориентировочно до 23:20."
    )
    sent = bot.requests_of(SendMessage)
    for chat_id in GROUP_57:
        on = f"{closed_ru} — свет должен быть."
        assert [m.text for m in sent if m.chat_id == chat_id] == [*told_ru, on, back_ru, on]
    unknown = "❔ <b>ДТЭК закрыл экстренные отключения (были с 11:36)</b>, но данных о графике нет."
    assert [m.text for m in sent if m.chat_id == 4] == [*told_ru, unknown, back_ru, unknown]
    closed_uk = "🟢 <b>ДТЕК закрив екстрені відключення (були з 11:36)</b> — світло має бути."
    assert [m.text for m in sent if m.chat_id == 5] == [
        "🔴 <b>Аварія за вашою адресою</b> (ДТЕК): світла немає з 10:47, орієнтовно до 14:51.",
        "🔴 <b>ДТЕК змінив причину</b>: екстрені відключення, світла немає, орієнтовно до 15:47.",
        "🔁 <b>ДТЕК переніс час увімкнення</b>: світла немає, орієнтовно до 19:35 (було до 15:47).",
        "🔁 <b>ДТЕК переніс час увімкнення</b>: світла немає, орієнтовно до 23:20 (було до 19:35).",
        closed_uk,
        "🔴 <b>ДТЕК знову показує екстрені відключення за вашою адресою</b>: світла немає, "
        "орієнтовно до 23:20.",
        closed_uk,
    ]
    assert all(m.disable_notification is None for m in sent)  # each one rings
    assert not any("свет есть" in m.text.casefold() for m in sent)
    assert bot.requests_of(PinChatMessage) == []


async def test_the_delivery_job_always_drains_the_queue(
    bot, make_engine: Callable[..., Engine], repo: Repo
) -> None:
    """The queue lives in memory and is unbounded: a change nobody is told of goes too."""
    stabilization = "Стабілізаційне відключення (згідно графіку погодинних відключень)"
    dtek = FakeDtek(value=dtek_value("07:10 13.10.2026", "11:10 13.10.2026", stabilization))
    engine = make_engine(dtek=dtek)
    poller = engine._dtek
    assert poller is not None
    await asked(engine, dtek, T0)

    assert poller.drain_changes() == []  # drained, though a stabilization record tells nobody
    assert bot.requests == []
    await make_engine().deliver_dtek_changes(T0)  # without a client: nothing to drain


async def test_a_change_after_a_restart_is_not_told_again(
    bot, make_engine: Callable[..., Engine], repo: Repo
) -> None:
    dtek = FakeDtek(value=DTEK_ACCIDENT)
    await asked(make_engine(dtek=dtek), dtek, T0)
    told = len(bot.requests_of(SendMessage))

    restarted = make_engine(dtek=dtek)  # the record is restored, not opened again
    await asked(restarted, dtek, T0 + timedelta(minutes=5))

    assert told == len(EVERYONE)
    assert len(bot.requests_of(SendMessage)) == told


SEND_FAILS = {"ok": False, "error_code": 500, "description": "Internal Server Error"}


async def test_a_dtek_notice_whose_send_failed_is_told_on_the_next_run(
    bot, make_engine: Callable[..., Engine], repo: Repo
) -> None:
    dtek = FakeDtek(value=DTEK_ACCIDENT)
    engine = make_engine(dtek=dtek)
    bot.add_result_for(SendMessage, **SEND_FAILS)  # the first send: chat 1's notice

    now = await asked(engine, dtek, T0)  # delivered 15 s after the ask
    assert [m.chat_id for m in bot.requests_of(SendMessage)] == EVERYONE
    bot.requests.clear()

    await engine.deliver_dtek_changes(now + timedelta(seconds=30))
    (retried,) = bot.requests_of(SendMessage)
    assert (retried.chat_id, retried.text) == (
        1,
        "🔴 <b>Авария по вашему адресу</b> (ДТЭК): света нет с 07:10, ориентировочно до 11:10.",
    )
    bot.requests.clear()

    await engine.deliver_dtek_changes(now + timedelta(seconds=45))
    assert bot.requests == []  # told: nothing left to retry


class _SendFailsFor(BaseRequestMiddleware):
    """Every message to `chat_id` fails with Telegram's 500 and is not recorded; `tries`
    counts them."""

    def __init__(self, chat_id: int) -> None:
        self.chat_id, self.tries = chat_id, 0

    async def __call__(self, make_request: Any, bot: Any, method: Any) -> Any:
        if isinstance(method, SendMessage) and method.chat_id == self.chat_id:
            self.tries += 1
            answer = '{"ok": false, "error_code": 500, "description": "Internal Server Error"}'
            bot.session.check_response(bot=bot, method=method, status_code=500, content=answer)
        return await make_request(bot, method)


async def test_a_dtek_notice_still_failing_after_10_min_is_dropped_with_one_log_line(
    bot, make_engine: Callable[..., Engine], repo: Repo, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="svitlo.engine.jobs")
    dtek = FakeDtek(value=DTEK_ACCIDENT)
    engine = make_engine(dtek=dtek)
    fails = _SendFailsFor(1)
    bot.session.middleware(fails)

    first = await asked(engine, dtek, T0) + timedelta(seconds=15)  # the first try
    for later in (minutes(5), minutes(9) + timedelta(seconds=45)):
        await engine.deliver_dtek_changes(first + later)
    assert fails.tries == 3
    assert [m.chat_id for m in bot.requests_of(SendMessage)] == [2, 3, 4]  # told at once
    caplog.clear()

    await engine.deliver_dtek_changes(first + minutes(10))  # given up, not tried again
    await engine.deliver_dtek_changes(first + minutes(10) + timedelta(seconds=15))

    assert fails.tries == 3
    assert len(bot.requests_of(SendMessage)) == 3
    jobs_lines = [r for r in caplog.records if r.name == "svitlo.engine.jobs"]
    assert [(r.levelno, r.getMessage()) for r in jobs_lines] == [
        (logging.INFO, "DTEK notices dropped after failing for 10 min: changes=1 attempts=3")
    ]


async def test_shutdown_tells_the_dtek_changes_still_queued_then_writes_the_hour(
    bot, make_engine: Callable[..., Engine], repo: Repo
) -> None:
    engine = make_engine(dtek=FakeDtek(value=DTEK_ACCIDENT))
    scheduler = AsyncIOScheduler(timezone=KYIV)
    scheduler.start(paused=True)
    for second in (0, 30):  # the catalogue, then the street: the open is queued
        await engine.poll_dtek_house(T0 + timedelta(seconds=second))
    assert bot.requests == []

    await engine.shutdown(scheduler)

    assert [m.chat_id for m in bot.requests_of(SendMessage)] == EVERYONE
    assert len(await dtek_rows(repo)) == 1
    assert not scheduler.running


@pytest.mark.parametrize("trouble", ["hangs", "raises"])
async def test_the_last_dtek_delivery_at_shutdown_is_bounded_and_logged(
    make_engine: Callable[..., Engine],
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    trouble: str,
) -> None:
    monkeypatch.setattr(jobs_module, "DTEK_LAST_DELIVERY_S", 0.05)
    engine = make_engine(dtek=FakeDtek(value=DTEK_ACCIDENT))
    for second in (0, 30):
        await engine.poll_dtek_house(T0 + timedelta(seconds=second))

    async def broken(changes: object, now: datetime, **kwargs: object) -> list[object]:
        if trouble == "raises":
            raise RuntimeError("zq-secret 12345")
        await asyncio.Event().wait()  # never set
        return []

    monkeypatch.setattr(engine._notifier, "dtek_changes", broken)
    scheduler = AsyncIOScheduler(timezone=KYIV)
    scheduler.start(paused=True)

    await engine.shutdown(scheduler)

    error = "TimeoutError" if trouble == "hangs" else "RuntimeError"
    assert f"Last DTEK notices not delivered: {error}" in caplog.text
    assert "zq-secret" not in caplog.text  # the type only: an error text may name a chat
    assert len(await dtek_rows(repo)) == 1  # the partial hour is written all the same
    assert not scheduler.running


class _RaisesOnce(BaseRequestMiddleware):
    """The first message sent raises `error` instead of reaching Telegram (a database error
    in the middle of a delivery); it is not recorded."""

    def __init__(self, error: BaseException) -> None:
        self.error: BaseException | None = error

    async def __call__(self, make_request: Any, bot: Any, method: Any) -> Any:
        if isinstance(method, SendMessage) and self.error is not None:
            error, self.error = self.error, None
            raise error
        return await make_request(bot, method)


async def queued_open(engine: Engine) -> datetime:
    """Poll the catalogue, then house 1's street with its accident: the open is queued and
    nothing is delivered. Returns when the first delivery runs."""
    for second in (0, 30):
        await engine.poll_dtek_house(T0 + timedelta(seconds=second))
    return T0 + timedelta(seconds=45)


async def test_a_dtek_delivery_that_raises_keeps_its_changes_and_tells_them_on_the_next_run(
    bot, make_engine: Callable[..., Engine], repo: Repo
) -> None:
    """The error stops the run after the claims of chat 1's notice; they are released, so
    the next run tells every address, chat 1 included, and the run after it nobody."""
    engine = make_engine(dtek=FakeDtek(value=DTEK_ACCIDENT))
    bot.session.middleware(_RaisesOnce(sqlite3.OperationalError("database is locked")))
    first = await queued_open(engine)

    with pytest.raises(sqlite3.OperationalError):
        await engine.deliver_dtek_changes(first)
    assert bot.requests_of(SendMessage) == []

    await engine.deliver_dtek_changes(first + timedelta(seconds=15))
    assert [m.chat_id for m in bot.requests_of(SendMessage)] == EVERYONE
    bot.requests.clear()
    await engine.deliver_dtek_changes(first + timedelta(seconds=30))
    assert bot.requests == []


async def test_runs_the_notifier_raised_on_count_as_attempts_when_their_changes_are_dropped(
    make_engine: Callable[..., Engine],
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="svitlo.engine.jobs")
    engine = make_engine(dtek=FakeDtek(value=DTEK_ACCIDENT))
    first = await queued_open(engine)

    async def broken(changes: object, now: datetime, **kwargs: object) -> list[object]:
        raise RuntimeError("down")

    monkeypatch.setattr(engine._notifier, "dtek_changes", broken)
    for later in (timedelta(0), minutes(5), minutes(9) + timedelta(seconds=45)):
        with pytest.raises(RuntimeError):
            await engine.deliver_dtek_changes(first + later)
    caplog.clear()

    await engine.deliver_dtek_changes(first + minutes(10))  # given up, not tried again

    # The opens of house 1 in groups 57.1 and 53.1, three runs each.
    jobs_lines = [r for r in caplog.records if r.name == "svitlo.engine.jobs"]
    assert [(r.levelno, r.getMessage()) for r in jobs_lines] == [
        (logging.INFO, "DTEK notices dropped after failing for 10 min: changes=2 attempts=6")
    ]


async def test_a_failed_dtek_notice_is_not_told_late_once_its_house_has_newer_news(
    bot, make_engine: Callable[..., Engine], repo: Repo
) -> None:
    """Chat 1's «opened» failed; when the next run also brings the closing of that record,
    chat 1 gets the closing only, like everybody else."""
    dtek = FakeDtek(value=DTEK_ACCIDENT)
    engine = make_engine(dtek=dtek)
    bot.add_result_for(SendMessage, **SEND_FAILS)  # the first send: chat 1's notice
    now = await asked(engine, dtek, T0)
    bot.requests.clear()
    dtek.value = None  # gone long before its estimated end: closed at once

    await asked(engine, dtek, now + minutes(5))  # the hot ask, then the delivery

    sent = bot.requests_of(SendMessage)
    assert [m.chat_id for m in sent] == EVERYONE
    closing = "<b>ДТЭК закрыл аварию (была с 07:10)</b>"  # 🟢 by the plan, ❔ without one
    assert all(m.text.startswith((f"🟢 {closing}", f"❔ {closing}")) for m in sent)


# --- several addresses per chat -------------------------------------------------

WORK, DACHA = "💼 Работа", "🏡 Дача"


async def add_second(
    repo: Repo,
    chat_id: int,
    group: str,
    *,
    name: str,
    street: str = "бул. Українки Лесі",
    house: str = "5",
    bank: Bank | None = None,
    resolved_at: datetime = T0 - timedelta(hours=7),
) -> Address:
    """Add another address to `chat_id`, after its others."""
    added = await repo.add_address(
        chat_id, Location(street, house, None, group, bank, resolved_at), name=name
    )
    assert added is not None
    return added


def name_line(address: Address, siblings: int = 2) -> str:
    """The first line of a (Russian) message about `address`."""
    tag = address_tag(address, siblings, "ru")
    assert tag is not None
    return Texts.ADDRESS_TAG.format(name=tag)


def named(message: SendMessage | EditMessageText) -> tuple[str, str]:
    """(the first line, the heading under it up to the first blank line)."""
    first, _, rest = message.text.partition("\n")
    return first, rest.partition("\n\n")[0]


async def primary(repo: Repo, chat_id: int) -> Address:
    return (await repo.addresses_of(chat_id))[0]


async def test_reminders_for_two_groups_carry_their_own_ends_and_ring_once(
    bot, engine: Engine, repo: Repo
) -> None:
    work = await add_second(repo, 1, "53.1", name=WORK)
    home = await primary(repo, 1)
    await store(repo, schedule_day(), schedule_day(off=range(18, 22), group="53.1"))

    await engine.send_reminders(at(8, 30))  # both are off from 09:00

    chat_1 = [m for m in bot.requests_of(SendMessage) if m.chat_id == 1]
    assert [(m.text, m.disable_notification) for m in chat_1] == [
        (tagged(RU.REMIND_OFF.format(minutes=30, end="11:00"), address_tag(work, 2, "ru")), True),
        (tagged(RU.REMIND_OFF.format(minutes=30, end="12:30"), address_tag(home, 2, "ru")), None),
    ]
    others = {m.chat_id: m.text for m in bot.requests_of(SendMessage) if m.chat_id != 1}
    assert others == {
        2: RU.REMIND_OFF.format(minutes=30, end="12:30"),
        3: RU.REMIND_OFF.format(minutes=30, end="12:30"),
        4: RU.REMIND_OFF.format(minutes=30, end="11:00"),
    }


async def test_digests_go_to_each_address_with_notifications_on_primary_last(
    bot, engine: Engine, repo: Repo
) -> None:
    work = await add_second(repo, 1, "53.1", name=WORK)
    dacha = await add_second(repo, 1, "57.1", name=DACHA, street="вул. 1-а Лінія", house="7")
    await repo.set_address_notify(1, dacha.id, False)
    home = await primary(repo, 1)
    await store(repo, schedule_day(), schedule_day(off=range(30, 34), group="53.1"))
    await scheduled(repo, 1, time(7))

    await engine.send_digests(at(7, 0))

    heading = texts.DIGEST_HEADING.format(time="07:00")
    sent = bot.requests_of(SendMessage)
    assert [named(m) for m in sent] == [
        (name_line(work, 3), heading),
        (name_line(home, 3), heading),
    ]
    assert "группа 53.1" in sent[0].text
    assert [m.disable_notification for m in sent] == [True, None]
    assert bot.calls == [SendMessage, PinChatMessage] * 2
    assert await repo.get_pin(dacha.id) is None
    bot.requests.clear()

    await engine.send_digests(at(7, 1))

    assert bot.requests == []


async def test_one_poll_changing_two_groups_sends_each_chat_its_primary_last(
    bot, engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    work = await add_second(repo, 1, "53.1", name=WORK)
    home = await primary(repo, 1)
    await engine.poll_yasno(T0)
    bot.requests.clear()
    yasno.payload["57.1"]["today"]["slots"] = CHANGED_57
    yasno.payload["53.1"]["today"]["slots"] = CHANGED_57
    yasno.etag = '"v2"'

    await engine.poll_yasno(T0 + minutes(2))

    chat_1 = [m for m in bot.requests_of(SendMessage) if m.chat_id == 1]
    assert [named(m) for m in chat_1] == [
        (name_line(work), texts.TODAY_CHANGED),
        (name_line(home), texts.TODAY_CHANGED),
    ]
    assert [m.disable_notification for m in chat_1] == [True, None]
    assert sorted(m.chat_id for m in notifications(bot)) == EVERYONE  # one ring per chat
    assert UnpinChatMessage in bot.calls and len(bot.requests_of(SendMessage)) == 5  # no lift


async def test_refresh_pinned_goes_round_robin_with_each_chats_primary_last(
    bot, engine: Engine, repo: Repo
) -> None:
    await add_second(repo, 1, "57.1", name=WORK)
    dacha = await add_second(repo, 2, "57.1", name=DACHA, street="вул. 1-а Лінія", house="7")
    await store(repo, schedule_day())

    await engine.refresh_pinned(T0)

    assert [m.chat_id for m in bot.requests_of(SendMessage)] == [1, 2, 1, 2, 3, 4]
    assert bot.calls == [SendMessage, PinChatMessage] * 6  # no lift: every primary went last
    bot.requests.clear()
    dacha_pin = (await repo.get_pin(dacha.id)).message_id
    await repo.set_address_pin(2, dacha.id, False)

    await engine.refresh_pinned(T0 + minutes(2))

    (unpin,) = bot.requests
    assert isinstance(unpin, UnpinChatMessage)
    assert (unpin.chat_id, unpin.message_id) == (2, dacha_pin)
    assert await repo.get_pin(dacha.id) is None


async def test_a_just_added_address_waits_out_its_grace_then_the_primary_is_lifted(
    bot, engine: Engine, repo: Repo
) -> None:
    await store(repo, schedule_day())
    await engine.refresh_pinned(T0)
    home = await primary(repo, 1)
    home_pin = (await repo.get_pin(home.id)).message_id
    bot.requests.clear()
    added_at = T0 + minutes(1)
    work = await add_second(repo, 1, "57.1", name=WORK, resolved_at=added_at)

    await engine.refresh_pinned(added_at + minutes(1))  # its flow is pinning its own message

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert (edit.message_id, named(edit)) == (
        home_pin,
        (name_line(home), texts.PIN_HEADING_NEUTRAL),
    )
    bot.requests.clear()

    await engine.refresh_pinned(added_at + minutes(3))  # e.g. its own pin failed

    assert bot.calls == [
        SendMessage,
        PinChatMessage,
        SendMessage,
        PinChatMessage,
        UnpinChatMessage,
    ]
    sent, _, lifted, lifted_pin, unpin = bot.requests
    assert named(sent) == (name_line(work), texts.PIN_HEADING_NEUTRAL)
    assert named(lifted) == (name_line(home), texts.PIN_HEADING_NEUTRAL)
    assert lifted.disable_notification is True
    assert (await repo.get_pin(home.id)).message_id == lifted_pin.message_id
    assert unpin.message_id == home_pin


async def test_a_refresh_pass_sending_two_secondaries_lifts_the_primary_once(
    bot, engine: Engine, repo: Repo
) -> None:
    await store(repo, schedule_day())
    await engine.refresh_pinned(T0)
    bot.requests.clear()
    await add_second(repo, 1, "57.1", name=WORK)
    await add_second(repo, 1, "57.1", name=DACHA, street="вул. 1-а Лінія", house="7")

    await engine.refresh_pinned(T0 + minutes(2))

    assert bot.calls == [
        SendMessage,  # Дача
        PinChatMessage,
        SendMessage,  # Работа
        PinChatMessage,
        EditMessageText,  # Дом gains its name line
        SendMessage,  # the lift of Дом
        PinChatMessage,
        UnpinChatMessage,
    ]
    assert {r.chat_id for r in bot.requests} == {1}


async def test_reresolve_tells_only_the_address_that_moved_and_lifts_the_primary(
    bot, engine: Engine, repo: Repo, yasno: FakeYasno
) -> None:
    await repo.delete_address(4, (await primary(repo, 4)).id)  # it would move to 57.1 too
    work = await add_second(repo, 1, "57.1", name=WORK)
    await engine.poll_yasno(T0)  # pins every address, each chat's primary last
    home = await primary(repo, 1)
    home_pin = (await repo.get_pin(home.id)).message_id
    bot.requests.clear()
    yasno.houses[("бул. Українки Лесі", "5")] = "53.1"

    await engine.reresolve_groups(T0 + minutes(1))

    assert (await repo.get_address(1, work.id)).group_key == "53.1"
    assert bot.calls == [
        SendMessage,
        PinChatMessage,
        UnpinChatMessage,
        SendMessage,
        PinChatMessage,
        UnpinChatMessage,
    ]
    notice, notice_pin, _, lifted, _, unpin = bot.requests
    assert named(notice) == (name_line(work), texts.GROUP_CHANGED.format(old="57.1", new="53.1"))
    assert notice.disable_notification is None
    record = await repo.get_pin(work.id)
    assert (record.message_id, record.kind) == (notice_pin.message_id, PinKind.GROUP)
    assert named(lifted) == (name_line(home), texts.PIN_HEADING_NEUTRAL)
    assert unpin.message_id == home_pin


async def test_reresolve_skips_an_address_deleted_while_it_waits(
    bot, engine: Engine, repo: Repo, yasno: FakeYasno, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = await add_second(repo, 1, "57.1", name=WORK)

    async def sleep_and_delete(seconds: float) -> None:
        await repo.delete_address(1, work.id)

    monkeypatch.setattr(jobs_module, "sleep", sleep_and_delete)

    await engine.reresolve_groups(T0 + minutes(1))

    assert yasno.resolved == [(STREET, "1", 450)] * 4  # never Работа's labels


async def test_an_emergency_in_a_group_only_a_second_address_has_speeds_up_the_mirror(
    engine: Engine, repo: Repo, yasno: FakeYasno, mirror: FakeMirror
) -> None:
    await add_second(repo, 1, "1.1", name=DACHA)
    yasno_emergency(yasno, "1.1")
    await engine.poll_yasno(T0)

    for minute in range(0, 31, 5):
        await engine.poll_mirror(T0 + minutes(minute))

    assert [c - T0 for c in mirror.calls] == [minutes(m) for m in range(0, 31, 5)]


async def test_midnight_edits_each_addresss_pinned_message_and_lifts_nothing(
    bot, engine: Engine, repo: Repo
) -> None:
    await add_second(repo, 1, "57.1", name=WORK)
    await add_second(repo, 4, "57.1", name=DACHA, street="вул. 1-а Лінія", house="7")
    await engine.poll_yasno(T0)
    pins = {p.message_id for p in bot.requests_of(PinChatMessage)}
    bot.requests.clear()

    await engine.midnight_rollover(datetime(2026, 10, 14, 0, 0, 30, tzinfo=KYIV))

    assert set(bot.calls) == {EditMessageText}
    assert sorted(e.message_id for e in bot.requests_of(EditMessageText)) == sorted(pins)
    assert len(pins) == 6


async def test_every_delivery_key_of_an_address_names_it_and_per_chat_keys_do_not(
    bot,
    make_engine: Callable[..., Engine],
    repo: Repo,
    yasno: FakeYasno,
    feed: FakeFeed,
    tmp_path: Path,
) -> None:
    dtek = FakeDtek(value=DTEK_ACCIDENT)
    engine = make_engine(dtek=dtek)
    await add_second(repo, 1, "57.1", name=WORK)
    await add_second(repo, 4, "57.1", name=DACHA, street="вул. 1-а Лінія", house="7", bank="right")
    await scheduled(repo, 1, time(9))
    await engine.poll_yasno(T0)
    yasno.payload["57.1"]["today"]["slots"] = CHANGED_57  # today
    yasno.etag = '"v2"'
    await engine.poll_yasno(T0 + minutes(2))
    yasno.payload["57.1"]["tomorrow"].update(  # tomorrow
        status="ScheduleApplies",
        slots=[
            {"start": 0, "end": 120, "type": "Definite"},
            {"start": 120, "end": 1440, "type": "NotPlanned"},
        ],
    )
    yasno.etag = '"v3"'
    await engine.poll_yasno(T0 + minutes(4))
    yasno_emergency(yasno, "53.1")  # YASNO's group emergency
    yasno.etag = '"v4"'
    await engine.poll_yasno(T0 + minutes(6))
    feed.posts = [  # the channel: Kyiv-wide, a bank, a district and a city-wide accident
        post(4601, ON_KYIV, T0 + minutes(6)),
        post(4602, ON_LEFT, T0 + minutes(6)),
        post(4700, DISTRICT_ACCIDENT, T0 + minutes(6)),
        post(4701, ATTACK, T0 + minutes(6)),
    ]
    await engine.poll_tg(T0 + minutes(7))
    right = EmergencyEvent(EventKind.ON, Scope.RIGHT, T0 + minutes(7), 4703)
    await engine._notifier.emergency(right, T0 + minutes(8))
    await engine.send_reminders(at(8, 30))
    await engine.send_digests(at(9, 0))
    await engine.reresolve_groups(at(9, 5))  # chat 4's Дом moves from 53.1 to 57.1
    await asked(engine, dtek, at(9, 10))  # DTEK's record at house 1
    await engine.poll_tg(at(20, 10))  # no cancellation for 12 h: unclear
    await engine.announce_update(jobs_module.ANNOUNCE_BEFORE)
    await engine.stale_watch(at(20, 10))  # the mirror never answered

    with closing(sqlite3.connect(tmp_path / "svitlo.db")) as conn:
        rows = conn.execute("SELECT event_key, chat_id FROM deliveries").fetchall()
    ids = {chat: {a.id for a in await repo.addresses_of(chat)} for chat in EVERYONE}
    # District accidents and DTEK's records: never rewritten by V5, which is frozen.
    scoped_prefixes = (*ADDRESS_KEY_PREFIXES, "acc:", "dtek:")
    per_chat = ("em:kyiv:", "acc:", "announce:", "stale:")
    seen_scoped: set[str] = set()
    seen_per_chat: set[str] = set()
    for key, chat_id in rows:
        if (scoped := re.fullmatch(r"(.+):a(\d+)", key)) is not None:
            assert int(scoped[2]) in ids[chat_id], (key, chat_id)
            prefixes = [p for p in scoped_prefixes if scoped[1].startswith(p)]
            assert prefixes, key
            seen_scoped.add(prefixes[0])
        else:
            assert not key.startswith(ADDRESS_KEY_PREFIXES), key
            prefixes = [p for p in per_chat if key.startswith(p)]
            assert prefixes, key
            seen_per_chat.add(prefixes[0])
    assert seen_scoped == set(scoped_prefixes)
    assert seen_per_chat == set(per_chat)
