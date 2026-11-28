"""Notifier: per-user gates and looks, schedule messages that become the pinned message,
emergencies with the planned schedule, accidents, reminders, scheduled digests, DTEK's
per-house records and admin alerts, via the mocked bot."""

import asyncio
import html
import logging
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.methods import EditMessageText, PinChatMessage, SendMessage, UnpinChatMessage
from aiogram.types import Chat, Message

import svitlo.engine.notifier as notifier_module
from svitlo.bot import keyboards
from svitlo.bot.keyboards import NoticeBank
from svitlo.bot.pinned import PinKind, PinnedManager, address_tag
from svitlo.bot.power import PlanNow
from svitlo.bot.render import format_address, render_schedule_message, style_for, tagged
from svitlo.bot.texts import RU, UK, Texts, Tr, tx
from svitlo.bot.texts import RU as texts
from svitlo.emergency.classifier import Kind, Scope, classify
from svitlo.emergency.dtek_house import (
    Change,
    DtekRecord,
    HouseBook,
    HouseRead,
    HouseState,
    OutageClass,
    Phase,
    Transition,
    step,
)
from svitlo.emergency.feed import Post
from svitlo.emergency.state import EmergencyEvent, EventKind
from svitlo.engine.dtek_poll import DtekChange
from svitlo.engine.notifier import (
    DTEK_MOVE_MIN,
    DtekNews,
    DtekNotice,
    Notifier,
    Reminder,
    ReminderKind,
    dtek_notices,
    dtek_text,
    due_reminders,
    reminder_windows,
    tomorrow_event_key,
)
from svitlo.lang import Lang
from svitlo.schedule.model import DayStatus, ScheduleDay, SlotState, day_hash
from svitlo.storage.db import Database
from svitlo.storage.repo import (
    Address,
    Bank,
    DtekMatch,
    DtekStatus,
    EmergencyRecord,
    Location,
    PinRecord,
    Recipient,
    Repo,
    ScheduleMode,
    TomorrowMode,
    UserSettings,
    address_key,
)
from svitlo.timeutil import KYIV, SLOTS_PER_DAY

NOW = datetime(2026, 10, 13, 8, 0, tzinfo=KYIV)
TODAY = date(2026, 10, 13)
TOMORROW = date(2026, 10, 14)
EVENING = datetime(2026, 10, 13, 23, 30, tzinfo=KYIV)  # inside 23-07 quiet hours
STARTED = datetime(2026, 10, 13, 7, 30, tzinfo=KYIV)
ADMIN = 999
STREET = "вул. Пчілки Олени"
type AddAddress = Callable[..., Awaitable[Address]]  # the conftest fixture
LABEL = f"{STREET}, 1"
# chat id -> (group, bank)
USERS: dict[int, tuple[str, Bank | None]] = {
    1: ("57.1", "left"),
    2: ("57.1", "right"),
    3: ("57.1", None),
    4: ("53.1", "left"),
}
GROUP_57 = [1, 2, 3]
KYIV_ON = texts.EMERGENCY_ON.format(where=texts.EMERGENCY_WHERE["kyiv"])
KYIV_OFF = texts.EMERGENCY_OFF.format(where=texts.EMERGENCY_WHERE["kyiv"])
# The look of the seeded users, who are all Russian: it equals DEFAULT_STYLE until the body
# follows the language, and carries "ru" after that.
RU_STYLE = style_for(UserSettings(language="ru"))


def make_day(
    group: str = "57.1",
    day: date = TODAY,
    off: Iterable[int] = range(18, 25),  # 09:00-12:30
    status: DayStatus = DayStatus.SCHEDULE_APPLIES,
    source: str = "yasno",
    possible: Iterable[int] = (),
) -> ScheduleDay:
    off, possible = set(off), set(possible)
    slots = tuple(
        SlotState.OFF if i in off else SlotState.POSSIBLE if i in possible else SlotState.ON
        for i in range(SLOTS_PER_DAY)
    )
    return ScheduleDay(group, day, status, slots, source)


def unknown_day(status: DayStatus, day: date = TODAY, group: str = "57.1") -> ScheduleDay:
    """A day without slots, as YASNO sends emergency shutdowns and unpublished days."""
    return ScheduleDay(group, day, status, (SlotState.UNKNOWN,) * SLOTS_PER_DAY, "yasno")


def schedule(heading: str, today: ScheduleDay, now: datetime = NOW, **kwargs: Any) -> str:
    """A schedule message in the default look for the (Russian) users of group 57.1."""
    tomorrow = kwargs.pop("tomorrow", None)
    return render_schedule_message(heading, LABEL, today, tomorrow, now, style=RU_STYLE, **kwargs)


def on_kyiv(started: datetime = STARTED, post_id: int = 4601) -> EmergencyEvent:
    return EmergencyEvent(EventKind.ON, Scope.KYIV, started, post_id)


def off_kyiv(started: datetime = STARTED, post_id: int = 4605) -> EmergencyEvent:
    return EmergencyEvent(EventKind.OFF, Scope.KYIV, started, post_id)


def sent_message(chat_id: int, message_id: int) -> Message:
    """Telegram's answer to SendMessage, with a chosen message id."""
    chat = Chat(id=chat_id, type="private")
    return Message(message_id=message_id, date=datetime.now(UTC), chat=chat, text="sent")


@pytest.fixture
async def repo(tmp_path: Path) -> AsyncIterator[Repo]:
    async with Database(tmp_path / "svitlo.db") as db:
        repo = Repo(db)
        for chat_id, (group, bank) in USERS.items():
            await repo.add_user(chat_id, NOW, language="ru")
            await repo.add_address(chat_id, Location(STREET, "1", 450, group, bank, NOW))
        yield repo


@pytest.fixture
def pinned(bot, repo: Repo) -> PinnedManager:
    return PinnedManager(bot, repo)


@pytest.fixture
def notifier(bot, repo: Repo, pinned: PinnedManager) -> Notifier:
    return Notifier(bot, repo, pinned, admin_chat_id=ADMIN)


@pytest.fixture(autouse=True)
def pins_never_notify(bot):
    yield
    assert all(pin.disable_notification is True for pin in bot.requests_of(PinChatMessage))


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr(notifier_module, "sleep", fake_sleep)
    return calls


def notifications(bot) -> list[SendMessage]:
    """Sent messages except the neutral ones the pinned manager sends by itself, with or
    without a name line above the neutral heading (a lift sends one with)."""
    neutral = tuple(Texts.PIN_HEADING_NEUTRAL.variants)
    return [
        m
        for m in bot.requests_of(SendMessage)
        if not (m.text.startswith(neutral) or m.text.partition("\n")[2].startswith(neutral))
    ]


def by_chat(bot) -> dict[int, SendMessage]:
    sent = notifications(bot)
    found = {m.chat_id: m for m in sent}
    assert len(found) == len(sent)  # one message per chat
    return found


def heading_of(text: str) -> str:
    """The heading of a message: everything before the first blank line."""
    return text.partition("\n\n")[0]


def pinned_chats(bot) -> list[int]:
    return sorted(p.chat_id for p in bot.requests_of(PinChatMessage))


async def recipient(repo: Repo, chat_id: int, position: int = 1) -> Recipient:
    """The chat's address at `position` as the notifier gets it, with its chat's settings."""
    found = await repo.get_recipient(await address_id(repo, chat_id, position))
    assert found is not None
    return found


async def address_id(repo: Repo, chat_id: int, position: int = 1) -> int:
    """The id of the chat's address at `position` (1 is the primary, unless moved)."""
    return next(a.id for a in await repo.addresses_of(chat_id) if a.position == position)


async def pin_of(repo: Repo, chat_id: int) -> PinRecord | None:
    """The pin of the chat's primary address."""
    primary, *_ = await repo.addresses_of(chat_id)
    return await repo.get_pin(primary.id)


async def store(repo: Repo, *days: ScheduleDay, at: datetime = NOW) -> None:
    for day in days:
        await repo.upsert_schedule_day(day, at)


async def pin(
    pinned: PinnedManager, bot, repo: Repo, day: ScheduleDay, chats: Iterable[int] = GROUP_57
) -> None:
    """Store `day` and give each chat a pinned message showing it."""
    await store(repo, day)
    for chat_id in chats:
        await pinned.refresh(chat_id, NOW)
    bot.requests.clear()


async def set_quiet(repo: Repo, chat_id: int, *, sound: bool = False) -> None:
    await repo.update_user_settings(
        chat_id, quiet_start=time(23), quiet_end=time(7), quiet_emergency_sound=sound
    )


# --- Today's schedule ---------------------------------------------------------


async def test_future_change_messages_each_user_of_the_group_and_pins_the_message(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    old = make_day()
    await pin(pinned, bot, repo, old)
    previous = [(c, (await pin_of(repo, c)).message_id) for c in GROUP_57]
    new = make_day(off=[*range(18, 25), *range(32, 36)])  # adds 16:00-18:00
    await store(repo, new)

    await notifier.schedule_changed(old, new, NOW)

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == GROUP_57  # one each; group 53.1 gets nothing
    for message in sent:
        assert message.text == schedule(texts.TODAY_CHANGED, new)
        assert "Сегодня, 13 октября · группа 57.1" in message.text
        assert "❌ 16:00–18:00" in message.text
        assert message.parse_mode == "HTML"
        assert message.disable_notification is None  # with sound
    assert bot.requests_of(EditMessageText) == []  # the new message is pinned instead
    assert pinned_chats(bot) == GROUP_57
    assert sorted((u.chat_id, u.message_id) for u in bot.requests_of(UnpinChatMessage)) == previous
    for chat_id in GROUP_57:
        record = await pin_of(repo, chat_id)
        assert (record.heading, record.kind) == (texts.TODAY_CHANGED, PinKind.TODAY)


async def test_the_sent_message_is_the_one_pinned(bot, notifier: Notifier, repo: Repo) -> None:
    old, new = make_day(), make_day(off=range(32, 36))
    await store(repo, new)
    bot.add_result_for(SendMessage, result=sent_message(1, 777))  # chat 1 comes first

    await notifier.schedule_changed(old, new, NOW)

    pins = {p.chat_id: p.message_id for p in bot.requests_of(PinChatMessage)}
    assert pins[1] == 777
    assert (await pin_of(repo, 1)).message_id == 777


async def test_the_same_change_twice_is_sent_once(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    old, new = make_day(), make_day(off=range(32, 36))
    await pin(pinned, bot, repo, old)
    await store(repo, new)
    await notifier.schedule_changed(old, new, NOW)
    assert len(notifications(bot)) == 3
    bot.requests.clear()

    await notifier.schedule_changed(old, new, NOW + timedelta(minutes=2))

    assert bot.requests == []  # and the pinned messages already show it


async def test_past_only_change_edits_pinned_without_a_message(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    old = make_day(off=range(0, 4))  # 00:00-02:00, over by 08:00
    await pin(pinned, bot, repo, old)
    new = make_day(off=range(0, 5))  # 00:00-02:30, also over
    await store(repo, new)

    await notifier.schedule_changed(old, new, NOW)

    edits = bot.requests_of(EditMessageText)
    assert sorted(e.chat_id for e in edits) == GROUP_57
    assert all("❌ 00:00–02:30" in e.text for e in edits)
    assert bot.requests_of(SendMessage) == []


async def test_without_a_message_only_pinned_messages_already_there_are_edited(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """A chat with nothing pinned gets its first pinned message from the jobs or its own
    reply, so a user whose address is being saved never gets two schedule messages."""
    day = make_day()
    await store(repo, day)
    yesterdays = PinRecord(await address_id(repo, 1), 1, 50, TODAY - timedelta(days=1), "old")
    await repo.save_pin(yesterdays)

    await notifier.schedule_changed(None, day, NOW)  # the first data for today: no message

    assert bot.calls == [EditMessageText]
    (edit,) = bot.requests
    assert (edit.chat_id, edit.message_id) == (1, 50)
    assert edit.text == schedule(texts.PIN_HEADING_NEUTRAL, day)


async def test_a_pinned_message_that_cannot_be_edited_is_logged_and_skipped(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo, caplog: pytest.LogCaptureFixture
) -> None:
    old = make_day(off=range(0, 4))
    await pin(pinned, bot, repo, old)
    new = make_day(off=range(0, 5))  # past hours only: edits, no message
    await store(repo, new)
    bot.add_result_for(
        EditMessageText, ok=False, error_code=400, description="Bad Request: chat not found"
    )

    await notifier.schedule_changed(old, new, NOW)

    assert [e.chat_id for e in bot.requests_of(EditMessageText)] == GROUP_57  # 1 failed
    assert "Pinned message for chat 1 not updated" in caplog.text


async def test_yasno_no_outages_equals_the_mirrors_all_on_day(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    mirror_day = make_day(off=(), source="mirror")  # the mirror has no day status
    await pin(pinned, bot, repo, mirror_day)
    no_outages = make_day(off=(), status=DayStatus.NO_OUTAGES)
    await store(repo, no_outages)

    await notifier.schedule_changed(mirror_day, no_outages, NOW)

    assert bot.requests == []


async def test_today_shows_published_tomorrow_after_it(bot, notifier: Notifier, repo: Repo) -> None:
    old, new = make_day(), make_day(off=range(32, 36))
    tomorrow = make_day(day=TOMORROW, off=range(4))
    await store(repo, new, tomorrow)

    await notifier.schedule_changed(old, new, NOW)

    for message in notifications(bot):
        assert message.text == schedule(texts.TODAY_CHANGED, new, tomorrow=tomorrow)
        assert message.text.index("Сегодня, 13 октября") < message.text.index("Завтра, 14 октября")


# --- YASNO's emergency status of a group ----------------------------------------


async def test_yasno_emergency_start_shows_the_planned_schedule(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    normal = make_day()
    await pin(pinned, bot, repo, normal)
    await repo.upsert_planned_day(normal, "yasno", NOW)
    emergency = unknown_day(DayStatus.EMERGENCY)
    await store(repo, emergency)

    await notifier.schedule_changed(normal, emergency, NOW)

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == GROUP_57
    heading = texts.GROUP_EMERGENCY_ON.format(group="57.1")
    plan = f"{texts.STATUS_EMERGENCY}\n\n{texts.PLANNED_HEADING}\n✅ 00:00–09:00\n❌ 09:00–12:30\n"
    for message in sent:
        assert message.text == schedule(heading, emergency, planned_today=normal)
        assert plan in message.text
        assert message.disable_notification is None
    for chat_id in GROUP_57:
        record = await pin_of(repo, chat_id)
        assert (record.heading, record.kind) == (heading, PinKind.EMERGENCY)


async def test_yasno_emergency_start_without_a_plan_shows_the_status_line_only(
    bot, notifier: Notifier, repo: Repo
) -> None:
    emergency = unknown_day(DayStatus.EMERGENCY)
    await store(repo, emergency)

    await notifier.schedule_changed(make_day(), emergency, NOW)

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == GROUP_57
    for message in sent:
        assert message.text == schedule(texts.GROUP_EMERGENCY_ON.format(group="57.1"), emergency)
        assert texts.STATUS_EMERGENCY in message.text
        assert texts.PLANNED_HEADING not in message.text


async def test_yasno_emergency_end_shows_the_restored_schedule(
    bot, notifier: Notifier, repo: Repo
) -> None:
    normal = make_day()
    await store(repo, normal)

    await notifier.schedule_changed(unknown_day(DayStatus.EMERGENCY), normal, NOW)

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == GROUP_57
    heading = texts.GROUP_EMERGENCY_OFF.format(group="57.1")
    for message in sent:
        assert message.text == schedule(heading, normal)
        assert "❌ 09:00–12:30" in message.text
    assert pinned_chats(bot) == GROUP_57


# --- Tomorrow's schedule ------------------------------------------------------


def tomorrow_waiting() -> ScheduleDay:
    return unknown_day(DayStatus.WAITING, TOMORROW)


async def test_tomorrow_published_after_waiting_goes_to_the_group_with_tomorrow_first(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    today = make_day(off=range(30, 34))  # 15:00-17:00
    tomorrow = make_day(day=TOMORROW)  # 09:00-12:30
    await store(repo, today, tomorrow, at=EVENING)

    await notifier.schedule_changed(tomorrow_waiting(), tomorrow, EVENING)

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == GROUP_57  # group 53.1 gets nothing
    for message in sent:
        text = message.text
        assert text == schedule(
            texts.TOMORROW_PUBLISHED, today, EVENING, tomorrow=tomorrow, tomorrow_first=True
        )
        assert text.startswith(texts.TOMORROW_PUBLISHED + "\n\n")
        assert text.index("Завтра, 14 октября") < text.index("Сегодня, 13 октября")
        assert text.index("❌ 09:00–12:30") < text.index("❌ 15:00–17:00")
        assert text.count(LABEL) == 1
        assert text.index(LABEL) < text.index("Сегодня, 13 октября")  # in tomorrow's block
        assert message.parse_mode == "HTML"
        assert message.disable_notification is None  # with sound
    assert pinned_chats(bot) == GROUP_57  # the tomorrow message is pinned too
    for chat_id in GROUP_57:
        record = await pin_of(repo, chat_id)
        assert (record.heading, record.kind) == (texts.TOMORROW_PUBLISHED, PinKind.TOMORROW)
    bot.requests.clear()
    for chat_id in GROUP_57:  # each pin's hash is what its notice shows
        await pinned.refresh(chat_id, EVENING + timedelta(minutes=2))
    assert bot.requests == []


@pytest.mark.parametrize("lang", ["ru", "uk"])
@pytest.mark.parametrize("news", ["published", "changed"])
async def test_a_tomorrow_notice_shows_tomorrow_first_in_the_users_language(
    bot, notifier: Notifier, repo: Repo, lang: Lang, news: str
) -> None:
    if lang == "uk":
        await as_uk(repo, *GROUP_57)
    t, style = tx(lang), style_for(UserSettings(language=lang))
    today, tomorrow = make_day(off=range(30, 34)), make_day(day=TOMORROW)
    old = tomorrow_waiting() if news == "published" else make_day(day=TOMORROW, off=range(4))
    await store(repo, today, tomorrow, at=EVENING)

    await notifier.schedule_changed(old, tomorrow, EVENING)

    heading = t.TOMORROW_PUBLISHED if news == "published" else t.TOMORROW_CHANGED
    expected = render_schedule_message(
        heading, LABEL, today, tomorrow, EVENING, style=style, tomorrow_first=True
    )
    sent = notifications(bot)
    assert [m.chat_id for m in sent] == GROUP_57
    for message in sent:
        assert message.text == expected
        assert message.text.index(day_of(t, TOMORROW)) < message.text.index(day_of(t, TODAY))


async def test_one_fetch_puts_the_changed_day_first_in_each_of_its_messages(
    bot, notifier: Notifier, repo: Repo
) -> None:
    old_today, new_today = make_day(), make_day(off=range(32, 36))
    tomorrow = make_day(day=TOMORROW, off=range(4))
    await store(repo, new_today, tomorrow)

    await notifier.schedule_changes([(old_today, new_today), (tomorrow_waiting(), tomorrow)], NOW)

    sent = [m for m in notifications(bot) if m.chat_id == 1]
    assert [m.text for m in sent] == [
        schedule(texts.TODAY_CHANGED, new_today, tomorrow=tomorrow),
        schedule(texts.TOMORROW_PUBLISHED, new_today, tomorrow=tomorrow, tomorrow_first=True),
    ]
    today_notice, tomorrow_notice = (m.text for m in sent)
    assert today_notice.index("Сегодня, 13 октября") < today_notice.index("Завтра, 14 октября")
    assert tomorrow_notice.index("Завтра, 14 октября") < tomorrow_notice.index(
        "Сегодня, 13 октября"
    )


async def test_tomorrow_published_with_nothing_stored_before(
    bot, notifier: Notifier, repo: Repo
) -> None:
    tomorrow = make_day(day=TOMORROW)
    await store(repo, make_day(), tomorrow, at=EVENING)

    await notifier.schedule_changed(None, tomorrow, EVENING)

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == GROUP_57
    assert all(m.text.startswith(texts.TOMORROW_PUBLISHED) for m in sent)


async def test_tomorrow_no_outages_counts_as_published(bot, notifier: Notifier, repo: Repo) -> None:
    no_outages = make_day(day=TOMORROW, off=(), status=DayStatus.NO_OUTAGES)
    await store(repo, make_day(), no_outages, at=EVENING)

    await notifier.schedule_changed(tomorrow_waiting(), no_outages, EVENING)

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == GROUP_57
    tomorrow_block = f"Завтра, 14 октября · группа 57.1</b>\n📍 {LABEL}\n\n✅ 00:00–24:00\n\n"
    assert all(tomorrow_block in m.text for m in sent)
    assert all(m.text.endswith("\n\n<i>Обновлено: 23:30</i>") for m in sent)


async def test_change_to_published_tomorrow_is_sent(bot, notifier: Notifier, repo: Repo) -> None:
    old = make_day(day=TOMORROW)
    new = make_day(day=TOMORROW, off=range(30, 34))  # 15:00-17:00
    await store(repo, make_day(), new, at=EVENING)

    await notifier.schedule_changed(old, new, EVENING)

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == GROUP_57
    for message in sent:
        assert message.text.startswith(texts.TOMORROW_CHANGED + "\n\n")
        assert "❌ 15:00–17:00" in message.text
        assert message.disable_notification is None


async def test_the_same_tomorrow_notice_twice_is_sent_once(
    bot, notifier: Notifier, repo: Repo
) -> None:
    old, new = make_day(day=TOMORROW), make_day(day=TOMORROW, off=range(30, 34))
    await store(repo, make_day(), new, at=EVENING)
    await notifier.schedule_changed(old, new, EVENING)
    assert len(notifications(bot)) == 3
    bot.requests.clear()

    await notifier.schedule_changed(old, new, EVENING + timedelta(minutes=2))
    await notifier.schedule_changed(None, new, EVENING + timedelta(minutes=3))

    assert bot.requests == []


async def test_tomorrow_back_to_waiting_or_emergency_sends_nothing(bot, notifier: Notifier) -> None:
    published = make_day(day=TOMORROW)
    emergency = unknown_day(DayStatus.EMERGENCY, TOMORROW)

    await notifier.schedule_changed(published, tomorrow_waiting(), EVENING)
    await notifier.schedule_changed(published, emergency, EVENING)
    await notifier.schedule_changed(None, emergency, EVENING)
    await notifier.schedule_changed(None, tomorrow_waiting(), EVENING)

    assert bot.requests == []


async def test_tomorrow_going_back_to_waiting_edits_the_pinned_message(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    published = make_day(day=TOMORROW)
    await store(repo, published)
    await pin(pinned, bot, repo, make_day())
    await store(repo, tomorrow_waiting())

    await notifier.schedule_changed(published, tomorrow_waiting(), NOW)

    edits = bot.requests_of(EditMessageText)
    assert sorted(e.chat_id for e in edits) == GROUP_57
    assert all("Завтра" not in e.text for e in edits)
    assert notifications(bot) == []


async def test_tomorrow_no_outages_equals_an_all_on_day(bot, notifier: Notifier) -> None:
    mirror_day = make_day(day=TOMORROW, off=(), source="mirror")
    no_outages = make_day(day=TOMORROW, off=(), status=DayStatus.NO_OUTAGES)

    await notifier.schedule_changed(mirror_day, no_outages, EVENING)

    assert bot.requests == []


async def test_days_after_tomorrow_send_nothing(bot, notifier: Notifier) -> None:
    later = TOMORROW + timedelta(days=1)

    await notifier.schedule_changed(None, make_day(day=later), NOW)
    await notifier.schedule_changed(make_day(day=later), make_day(day=later, off=()), NOW)

    assert bot.requests == []


def test_tomorrow_event_key_depends_on_group_day_and_content() -> None:
    day = make_day(day=TOMORROW)

    key = tomorrow_event_key(day)

    assert key.startswith("tomorrow:57.1:2026-10-14:")
    assert key == tomorrow_event_key(replace(day, source="mirror"))
    assert key == tomorrow_event_key(make_day(day=TOMORROW))
    assert key != tomorrow_event_key(make_day(day=TOMORROW, off=range(30, 34)))
    assert key != tomorrow_event_key(make_day(group="53.1", day=TOMORROW))
    all_on = tomorrow_event_key(make_day(day=TOMORROW, off=()))
    no_outages = make_day(day=TOMORROW, off=(), status=DayStatus.NO_OUTAGES)
    assert tomorrow_event_key(no_outages) == all_on


async def test_failed_tomorrow_notice_is_unmarked_for_a_retry(
    bot, notifier: Notifier, repo: Repo
) -> None:
    new = make_day(day=TOMORROW)
    await store(repo, make_day(), new, at=EVENING)
    bot.add_result_for(SendMessage, ok=False, error_code=400, description="Bad Request: oops")

    await notifier.schedule_changed(tomorrow_waiting(), new, EVENING)

    assert [m.chat_id for m in notifications(bot)] == GROUP_57  # chat 1 failed
    assert pinned_chats(bot) == [2, 3]
    bot.requests.clear()

    await notifier.schedule_changed(tomorrow_waiting(), new, EVENING + timedelta(minutes=1))

    assert [m.chat_id for m in notifications(bot)] == [1]  # only the failed one again
    assert pinned_chats(bot) == [1]


# --- Gates: what each user asked for ------------------------------------------


async def test_users_without_todays_changes_get_their_pinned_message_edited_instead(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    old = make_day()
    await pin(pinned, bot, repo, old)
    await repo.update_user_settings(1, today_changes=False)
    await repo.update_user_settings(2, schedule_mode=ScheduleMode.OFF)
    new = make_day(off=range(32, 36))
    await store(repo, new)

    await notifier.schedule_changed(old, new, NOW)

    assert [m.chat_id for m in notifications(bot)] == [3]
    edits = bot.requests_of(EditMessageText)
    assert sorted(e.chat_id for e in edits) == [1, 2]
    assert all("❌ 16:00–18:00" in e.text for e in edits)


async def test_a_skipped_user_is_not_marked_as_delivered(
    bot, notifier: Notifier, repo: Repo
) -> None:
    old, new = make_day(), make_day(off=range(32, 36))
    await store(repo, new)
    await repo.update_user_settings(1, today_changes=False)
    await notifier.schedule_changed(old, new, NOW)
    assert [m.chat_id for m in notifications(bot)] == [2, 3]
    bot.requests.clear()

    await repo.update_user_settings(1, today_changes=True)
    await notifier.schedule_changed(old, new, NOW + timedelta(minutes=1))

    assert [m.chat_id for m in notifications(bot)] == [1]


async def test_yasno_emergency_start_reaches_only_users_who_want_emergencies(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await repo.update_user_settings(1, notify_emergency=False)
    emergency = unknown_day(DayStatus.EMERGENCY)
    await store(repo, emergency)

    await notifier.schedule_changed(make_day(), emergency, NOW)

    assert [m.chat_id for m in notifications(bot)] == [2, 3]


async def test_yasno_emergency_end_without_emergency_messages_comes_as_a_change_of_today(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await repo.update_user_settings(1, notify_emergency=False)
    await repo.update_user_settings(2, notify_emergency=False, today_changes=False)
    normal = make_day()
    await store(repo, normal)

    await notifier.schedule_changed(unknown_day(DayStatus.EMERGENCY), normal, NOW)

    sent = by_chat(bot)
    assert sorted(sent) == [1, 3]  # 2 wants neither
    assert sent[1].text == schedule(texts.TODAY_CHANGED, normal)
    assert heading_of(sent[3].text) == texts.GROUP_EMERGENCY_OFF.format(group="57.1")
    assert (await pin_of(repo, 1)).kind == PinKind.TODAY


@pytest.mark.parametrize(
    ("settings", "sent"),
    [
        ({}, True),
        ({"tomorrow_mode": TomorrowMode.OFF}, False),
        ({"schedule_mode": ScheduleMode.OFF}, False),
        (  # it comes with the scheduled digests
            {
                "tomorrow_mode": TomorrowMode.DIGEST,
                "schedule_mode": ScheduleMode.SCHEDULED,
                "digest_times": (time(21, 30),),
            },
            False,
        ),
        ({"tomorrow_mode": TomorrowMode.DIGEST}, True),  # no digests: sent at once
    ],
)
async def test_tomorrow_reaches_users_who_get_it_at_once(
    bot, notifier: Notifier, repo: Repo, settings: dict[str, Any], sent: bool
) -> None:
    await repo.update_user_settings(1, **settings)
    tomorrow = make_day(day=TOMORROW)
    await store(repo, make_day(), tomorrow, at=EVENING)

    await notifier.schedule_changed(tomorrow_waiting(), tomorrow, EVENING)

    assert [m.chat_id for m in notifications(bot)] == ([1, 2, 3] if sent else [2, 3])


async def test_channel_emergencies_reach_only_users_who_want_them(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await repo.update_user_settings(2, notify_emergency=False)

    await notifier.emergency(on_kyiv(), NOW)
    await notifier.emergency(off_kyiv(), NOW + timedelta(hours=1))
    unclear = EmergencyEvent(EventKind.UNCLEAR, Scope.KYIV, STARTED, 4601)
    await notifier.emergency(unclear, STARTED + timedelta(hours=12, minutes=5))

    chats = [m.chat_id for m in notifications(bot)]
    assert 2 not in chats
    assert chats.count(1) == 3


async def test_group_change_is_sent_whatever_the_settings(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await repo.update_user_settings(
        1,
        schedule_mode=ScheduleMode.OFF,
        today_changes=False,
        tomorrow_mode=TomorrowMode.OFF,
        notify_emergency=False,
    )
    await repo.update_group(await address_id(repo, 1), "53.1", NOW)

    await notifier.group_changed(await recipient(repo, 1), "57.1", make_day(group="53.1"), NOW)

    assert [m.chat_id for m in notifications(bot)] == [1]


# --- ❔ ranges hidden ------------------------------------------------------------


async def test_a_change_of_possible_outages_only_skips_users_who_hide_them(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    old = make_day()
    await repo.update_user_settings(1, show_possible=False)
    await pin(pinned, bot, repo, old)
    new = make_day(possible=range(32, 36))  # a possible outage 16:00-18:00
    await store(repo, new)

    await notifier.schedule_changed(old, new, NOW)

    assert [m.chat_id for m in notifications(bot)] == [2, 3]
    assert bot.requests_of(EditMessageText) == []  # chat 1 sees ❔ as ✅: nothing changed


async def test_possible_outages_becoming_real_reach_users_who_hide_possible(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await repo.update_user_settings(1, show_possible=False)
    old = make_day(possible=range(32, 36))
    new = make_day(off=[*range(18, 25), *range(32, 36)])
    await store(repo, new)

    await notifier.schedule_changed(old, new, NOW)

    sent = by_chat(bot)
    assert sorted(sent) == GROUP_57
    assert "❌ 16:00–18:00" in sent[1].text


async def test_users_who_hide_possible_outages_see_them_as_power_on(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await repo.update_user_settings(1, show_possible=False)
    new = make_day(off=range(32, 36), possible=range(18, 20))
    await store(repo, new)

    await notifier.schedule_changed(make_day(), new, NOW)

    sent = by_chat(bot)
    assert "✅ 00:00–16:00" in sent[1].text
    assert texts.MARK_POSSIBLE not in sent[1].text
    assert "❔ 09:00–10:00" in sent[2].text


# --- Each user's look -------------------------------------------------------------


async def test_each_user_of_a_group_gets_the_schedule_in_their_look(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await repo.update_user_settings(1, mark_on="🟢", mark_off="🔴")
    await repo.update_user_settings(2, schedule_view="outages", durations="outages")
    old, new = make_day(), make_day(off=[*range(18, 25), *range(32, 36)])
    await store(repo, new)

    await notifier.schedule_changed(old, new, NOW)

    sent = by_chat(bot)
    assert "🔴 16:00–18:00" in sent[1].text
    assert "🟢 12:30–16:00" in sent[1].text
    assert "❌ 09:00–12:30 (3,5 ч)\n❌ 16:00–18:00 (2 ч)\n" in sent[2].text
    assert texts.MARK_ON not in sent[2].text
    assert sent[3].text == schedule(texts.TODAY_CHANGED, new)


async def test_custom_marks_are_escaped(bot, notifier: Notifier, repo: Repo) -> None:
    await repo.update_user_settings(1, mark_off="'💥'")
    new = make_day(off=range(32, 36))
    await store(repo, new)

    await notifier.schedule_changed(make_day(), new, NOW)

    assert "&#x27;💥&#x27; 16:00–18:00" in by_chat(bot)[1].text


# --- Quiet hours ----------------------------------------------------------------


async def test_quiet_hours_make_notifications_silent(bot, notifier: Notifier, repo: Repo) -> None:
    await set_quiet(repo, 1)
    tomorrow = make_day(day=TOMORROW)
    await store(repo, make_day(), tomorrow, at=EVENING)

    await notifier.schedule_changed(tomorrow_waiting(), tomorrow, EVENING)

    sent = by_chat(bot)
    assert sorted(sent) == GROUP_57  # nothing is dropped
    assert sent[1].disable_notification is True
    assert sent[2].disable_notification is None
    assert sent[3].disable_notification is None


async def test_quiet_hours_apply_only_inside_the_window(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await set_quiet(repo, 1)
    morning = datetime(2026, 10, 13, 7, 0, tzinfo=KYIV)  # the window ends at 07:00

    await notifier.emergency(on_kyiv(), morning)

    assert by_chat(bot)[1].disable_notification is None


async def test_quiet_hours_silence_emergency_messages(bot, notifier: Notifier, repo: Repo) -> None:
    await set_quiet(repo, 2)

    await notifier.emergency(on_kyiv(), EVENING)

    sent = by_chat(bot)
    assert sorted(sent) == [1, 2, 3, 4]
    assert [c for c, m in sent.items() if m.disable_notification] == [2]


async def test_channel_emergency_starts_ring_through_quiet_hours_for_users_who_want_it(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await set_quiet(repo, 1, sound=True)
    await set_quiet(repo, 2)

    await notifier.emergency(on_kyiv(), EVENING)

    sent = by_chat(bot)
    assert sent[1].disable_notification is None  # a start rings
    assert sent[2].disable_notification is True
    bot.requests.clear()

    await notifier.emergency(off_kyiv(), EVENING + timedelta(minutes=10))

    sent = by_chat(bot)
    assert sent[1].disable_notification is True  # a cancellation does not
    assert sent[2].disable_notification is True


async def test_yasno_emergency_starts_ring_through_quiet_hours_but_their_end_does_not(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await set_quiet(repo, 1, sound=True)
    normal, emergency = make_day(), unknown_day(DayStatus.EMERGENCY)
    await store(repo, emergency, at=EVENING)

    await notifier.schedule_changed(normal, emergency, EVENING)
    assert by_chat(bot)[1].disable_notification is None
    bot.requests.clear()
    await store(repo, normal, at=EVENING)
    await notifier.schedule_changed(emergency, normal, EVENING + timedelta(minutes=10))
    assert by_chat(bot)[1].disable_notification is True


async def test_schedule_messages_stay_silent_in_quiet_hours_even_with_emergency_sound(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await set_quiet(repo, 1, sound=True)
    tomorrow = make_day(day=TOMORROW)
    await store(repo, make_day(), tomorrow, at=EVENING)

    await notifier.schedule_changed(tomorrow_waiting(), tomorrow, EVENING)

    assert by_chat(bot)[1].disable_notification is True


@pytest.mark.parametrize(
    ("now", "rings"),
    [
        # Chat 1 wants emergencies with sound: the 🚨 in the batch lets its last message
        # ring through quiet hours. Chat 2 has quiet hours without it, chat 3 none.
        (EVENING, {1: [True, None], 2: [True, True], 3: [True, None]}),
        (NOW, {1: [True, None], 2: [True, None], 3: [True, None]}),  # still one ring each
    ],
    ids=["23:30", "08:00"],
)
async def test_an_emergency_start_in_a_batch_lets_its_last_message_ring(
    bot, notifier: Notifier, repo: Repo, now: datetime, rings: dict[int, list[bool | None]]
) -> None:
    await set_quiet(repo, 1, sound=True)
    await set_quiet(repo, 2)
    normal, emergency = make_day(), unknown_day(DayStatus.EMERGENCY)
    tomorrow = make_day(day=TOMORROW)
    await store(repo, emergency, tomorrow, at=now)

    await notifier.schedule_changes([(normal, emergency), (tomorrow_waiting(), tomorrow)], now)

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == [1, 1, 2, 2, 3, 3]
    started = texts.GROUP_EMERGENCY_ON.format(group="57.1")
    assert all(m.text.startswith(started) for m in sent[::2])  # today's comes first
    assert all(m.text.startswith(texts.TOMORROW_PUBLISHED) for m in sent[1::2])
    assert {c: [m.disable_notification for m in sent if m.chat_id == c] for c in GROUP_57} == rings


async def test_admin_alerts_are_never_silent(bot, notifier: Notifier, repo: Repo) -> None:
    await set_quiet(repo, ADMIN)

    await notifier.source_stale("yasno", EVENING - timedelta(minutes=31), EVENING, None)

    (sent,) = bot.requests_of(SendMessage)
    assert sent.chat_id == ADMIN
    assert sent.disable_notification is None


# --- Reminders ------------------------------------------------------------------


def slots_day(states: dict[range, SlotState], day: date = TODAY) -> ScheduleDay:
    slots = [SlotState.ON] * SLOTS_PER_DAY
    for where, state in states.items():
        for i in where:
            slots[i] = state
    return ScheduleDay("57.1", day, DayStatus.SCHEDULE_APPLIES, tuple(slots), "yasno")


def every_kind(minutes: int) -> dict[ReminderKind, int]:
    """The same reminder window for every kind, as v2's single setting gave."""
    return dict.fromkeys(ReminderKind, minutes)


OFF, POSSIBLE, ON = ReminderKind.OFF, ReminderKind.POSSIBLE, ReminderKind.ON


@pytest.mark.parametrize(
    ("settings", "windows"),
    [
        (UserSettings(), {OFF: 30, POSSIBLE: 30, ON: 30}),
        (UserSettings(remind_off=30, remind_on=5), {OFF: 30, POSSIBLE: 30, ON: 5}),
        (UserSettings(remind_off=10, remind_on=120), {OFF: 10, POSSIBLE: 10, ON: 120}),
        (UserSettings(remind_on=0), {OFF: 30, POSSIBLE: 30}),
        (UserSettings(remind_off=0), {ON: 30}),  # possible outages follow the outage setting
        (UserSettings(remind_possible=False), {OFF: 30, ON: 30}),
        (UserSettings(remind_off=0, remind_on=0), {}),
        (UserSettings.from_json({"remind_minutes": 15}), {OFF: 15, POSSIBLE: 15, ON: 15}),
    ],
)
def test_reminder_windows(settings: UserSettings, windows: dict[ReminderKind, int]) -> None:
    assert reminder_windows(settings) == windows


def test_due_reminders_finds_each_transition_kind_in_the_window() -> None:
    # possible 09:00-10:00, then off 10:00-11:00, then on
    day = slots_day({range(18, 20): SlotState.POSSIBLE, range(20, 22): SlotState.OFF})
    now = datetime(2026, 10, 13, 8, 0, tzinfo=KYIV)

    found = due_reminders(day, None, now, every_kind(60))
    assert [(r.kind, r.slot, r.minutes, r.until) for r in found] == [
        (ReminderKind.POSSIBLE, 18, 60, None)
    ]
    found = due_reminders(day, None, now + timedelta(hours=1, minutes=1), every_kind(60))
    assert [(r.kind, r.slot, r.minutes, r.until) for r in found] == [
        (ReminderKind.OFF, 20, 59, "11:00")  # possible → off counts as an outage start
    ]
    found = due_reminders(day, None, now + timedelta(hours=2, minutes=30), every_kind(60))
    assert [(r.kind, r.slot, r.minutes) for r in found] == [(ReminderKind.ON, 22, 30)]


def test_due_reminders_gives_each_kind_its_own_window() -> None:
    day = slots_day({range(18, 25): SlotState.OFF})  # off 09:00-12:30
    windows = {OFF: 30, ON: 5}

    def found(hour: int, minute: int) -> list[tuple[ReminderKind, int]]:
        now = datetime(2026, 10, 13, hour, minute, tzinfo=KYIV)
        return [(r.kind, r.minutes) for r in due_reminders(day, None, now, windows)]

    assert found(8, 29) == []
    assert found(8, 30) == [(OFF, 30)]
    assert found(12, 0) == []  # power returns in 30 min: outside its 5 min window
    assert found(12, 24) == []
    assert found(12, 25) == [(ON, 5)]


def test_due_reminders_skips_kinds_without_a_window() -> None:
    # possible 09:00-10:00, then off 10:00-11:00, then on
    day = slots_day({range(18, 20): SlotState.POSSIBLE, range(20, 22): SlotState.OFF})
    now = datetime(2026, 10, 13, 8, 0, tzinfo=KYIV)

    assert due_reminders(day, None, now, {}) == []
    assert due_reminders(day, None, now, every_kind(0)) == []
    found = due_reminders(day, None, now, {OFF: 180, POSSIBLE: 0, ON: 180})
    assert [(r.kind, r.slot) for r in found] == [(OFF, 20), (ON, 22)]


def test_due_reminders_ignores_possible_after_an_outage_and_unknown_after_it() -> None:
    day = slots_day({range(18, 20): SlotState.OFF, range(20, 22): SlotState.POSSIBLE})
    unknown = slots_day({range(18, 20): SlotState.OFF, range(20, 48): SlotState.UNKNOWN})
    now = datetime(2026, 10, 13, 9, 45, tzinfo=KYIV)

    assert due_reminders(day, None, now, every_kind(30)) == []
    assert due_reminders(unknown, None, now, every_kind(30)) == []


def test_due_reminders_ignores_days_that_are_not_today_or_tomorrow() -> None:
    later = slots_day({range(18, 20): SlotState.OFF}, day=TOMORROW + timedelta(days=1))
    now = datetime(2026, 10, 13, 8, 45, tzinfo=KYIV)

    assert due_reminders(later, later, now, every_kind(30)) == []


async def test_reminders_are_sent_once_per_chat_and_transition_and_never_pinned(
    bot, notifier: Notifier, repo: Repo
) -> None:
    reminder = Reminder(ReminderKind.OFF, TODAY, 18, 30, "12:30")
    first, second = await recipient(repo, 1), await recipient(repo, 2)

    assert await notifier.remind([(first, reminder)], NOW) == 1
    assert await notifier.remind([(first, reminder)], NOW + timedelta(minutes=1)) == 0
    assert await notifier.remind([(second, reminder)], NOW) == 1

    sent = bot.requests_of(SendMessage)
    assert [m.chat_id for m in sent] == [1, 2]
    assert sent[0].text == "⏰ Через 30 мин отключение (до 12:30)"
    assert bot.calls == [SendMessage, SendMessage]  # no pin


# --- Scheduled digests ------------------------------------------------------------

DIGEST_7 = texts.DIGEST_HEADING.format(time="07:00")
NIGHT = datetime(2026, 10, 13, 21, 30, tzinfo=KYIV)  # tomorrow is usually published by now


async def send_digest(
    notifier: Notifier, repo: Repo, chat_id: int, now: datetime = NOW, at: time = time(7)
) -> int:
    """`Notifier.digest` of the digest that `chat_id` set for `at` on `now`'s day."""
    target = await recipient(repo, chat_id)
    return await notifier.digest([target], now.astimezone(KYIV).date(), at, now)


def test_the_digest_heading_names_the_users_time() -> None:
    assert texts.DIGEST_HEADING.format(time="07:00") == "🕐 <b>График · 07:00</b>"


async def test_a_digest_shows_todays_schedule_and_is_pinned(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    day = make_day()
    await pin(pinned, bot, repo, day, chats=[1])
    previous = (await pin_of(repo, 1)).message_id

    assert await send_digest(notifier, repo, 1) == 1

    (sent,) = notifications(bot)
    assert (sent.chat_id, sent.text) == (1, schedule(DIGEST_7, day))
    assert sent.parse_mode == "HTML"
    assert sent.disable_notification is None  # with sound
    (pin_request,) = bot.requests_of(PinChatMessage)
    record = await pin_of(repo, 1)
    assert pin_request.message_id == record.message_id != previous
    assert (record.heading, record.kind) == (DIGEST_7, PinKind.DIGEST)
    assert [u.message_id for u in bot.requests_of(UnpinChatMessage)] == [previous]


async def test_a_digest_is_sent_once_per_day_and_time(bot, notifier: Notifier, repo: Repo) -> None:
    await store(repo, make_day())

    assert await send_digest(notifier, repo, 1) == 1
    assert await send_digest(notifier, repo, 1, NOW + timedelta(minutes=1)) == 0
    assert await send_digest(notifier, repo, 1, NIGHT, time(21, 30)) == 1  # another time
    assert await send_digest(notifier, repo, 2) == 1  # another user

    assert [m.chat_id for m in notifications(bot)] == [1, 1, 2]


@pytest.mark.parametrize(
    ("mode", "with_tomorrow"),
    [(TomorrowMode.DIGEST, True), (TomorrowMode.INSTANT, False), (TomorrowMode.OFF, False)],
)
async def test_a_digest_carries_tomorrow_only_for_users_who_get_it_with_the_digests(
    bot, notifier: Notifier, repo: Repo, mode: TomorrowMode, with_tomorrow: bool
) -> None:
    await repo.update_user_settings(
        1, schedule_mode=ScheduleMode.SCHEDULED, digest_times=(time(21, 30),), tomorrow_mode=mode
    )
    today, tomorrow = make_day(), make_day(day=TOMORROW, off=range(4))  # tomorrow is published
    await store(repo, today, tomorrow, at=NIGHT)

    await send_digest(notifier, repo, 1, NIGHT, time(21, 30))

    heading = texts.DIGEST_HEADING.format(time="21:30")
    shown = tomorrow if with_tomorrow else None
    assert by_chat(bot)[1].text == schedule(heading, today, NIGHT, tomorrow=shown)


async def test_a_digest_leaves_out_a_tomorrow_that_is_not_published(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await repo.update_user_settings(
        1,
        schedule_mode=ScheduleMode.SCHEDULED,
        digest_times=(time(21, 30),),
        tomorrow_mode=TomorrowMode.DIGEST,
    )
    await store(repo, make_day(), tomorrow_waiting(), at=NIGHT)

    await send_digest(notifier, repo, 1, NIGHT, time(21, 30))

    assert "Завтра" not in by_chat(bot)[1].text


async def test_a_digest_during_emergency_shutdowns_shows_the_plan_in_the_users_look(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await repo.update_user_settings(1, mark_off="🔴")
    emergency, plan = unknown_day(DayStatus.EMERGENCY), make_day()
    await store(repo, emergency)
    await repo.upsert_planned_day(plan, "yasno", NOW)

    await send_digest(notifier, repo, 1)

    text = by_chat(bot)[1].text
    assert heading_of(text) == DIGEST_7
    plan = f"{texts.PLANNED_HEADING}\n✅ 00:00–09:00\n🔴 09:00–12:30\n"
    assert f"{texts.STATUS_EMERGENCY}\n\n{plan}" in text


async def test_digests_are_silent_in_quiet_hours_even_with_emergency_sound(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await set_quiet(repo, 1, sound=True)  # 23-07
    await store(repo, make_day(), at=EVENING)

    await send_digest(notifier, repo, 1, EVENING, time(23, 30))

    assert by_chat(bot)[1].disable_notification is True


async def test_a_failed_digest_can_be_sent_again(bot, notifier: Notifier, repo: Repo) -> None:
    await store(repo, make_day())
    bot.add_result_for(SendMessage, ok=False, error_code=400, description="Bad Request: oops")

    assert await send_digest(notifier, repo, 1) == 0
    assert bot.requests_of(PinChatMessage) == []
    assert await send_digest(notifier, repo, 1, NOW + timedelta(minutes=1)) == 1

    assert [m.chat_id for m in notifications(bot)] == [1, 1]
    assert pinned_chats(bot) == [1]


# --- Emergencies from the DTEK channel ----------------------------------------


async def test_kyiv_emergency_on_shows_todays_schedule_as_the_planned_one(
    bot, notifier: Notifier, repo: Repo
) -> None:
    normal = make_day()
    await store(repo, normal, make_day(group="53.1", off=range(30, 34)))

    await notifier.emergency(on_kyiv(), NOW)

    sent = by_chat(bot)
    assert sorted(sent) == [1, 2, 3, 4]
    suspended = replace(normal, status=DayStatus.EMERGENCY)
    plan = f"{texts.STATUS_EMERGENCY}\n\n{texts.PLANNED_HEADING}\n✅ 00:00–09:00\n❌ 09:00–12:30\n"
    for chat_id in GROUP_57:
        assert sent[chat_id].text == schedule(KYIV_ON, suspended, planned_today=normal)
        assert plan in sent[chat_id].text
    assert heading_of(sent[4].text) == KYIV_ON
    assert "группа 53.1" in sent[4].text
    assert f"{texts.PLANNED_HEADING}\n✅ 00:00–15:00\n❌ 15:00–17:00\n" in sent[4].text
    assert all(m.reply_markup is None and m.disable_notification is None for m in sent.values())
    assert pinned_chats(bot) == [1, 2, 3, 4]
    record = await pin_of(repo, 1)
    assert (record.heading, record.kind) == (KYIV_ON, PinKind.EMERGENCY)


async def test_kyiv_emergency_on_while_yasno_reports_it_shows_the_stored_plan(
    bot, notifier: Notifier, repo: Repo
) -> None:
    emergency, plan = unknown_day(DayStatus.EMERGENCY), make_day(off=range(30, 34))
    await store(repo, emergency)
    await repo.upsert_planned_day(plan, "mirror", NOW)

    await notifier.emergency(on_kyiv(), NOW)

    assert by_chat(bot)[1].text == schedule(KYIV_ON, emergency, planned_today=plan)


async def test_emergency_on_without_any_schedule_shows_the_status_line_only(
    bot, notifier: Notifier
) -> None:
    await notifier.emergency(on_kyiv(), NOW)

    text = by_chat(bot)[1].text
    assert heading_of(text) == KYIV_ON
    assert f"\n\n{texts.STATUS_EMERGENCY}\n\n" in text
    assert texts.PLANNED_HEADING not in text


async def test_kyiv_emergency_off_shows_the_schedule_and_is_pinned(
    bot, notifier: Notifier, repo: Repo
) -> None:
    normal = make_day()
    await store(repo, normal)

    await notifier.emergency(off_kyiv(), NOW)

    sent = by_chat(bot)
    assert sorted(sent) == [1, 2, 3, 4]
    assert sent[1].text == schedule(KYIV_OFF, normal)
    assert pinned_chats(bot) == [1, 2, 3, 4]


async def test_left_bank_emergency_reaches_left_and_unknown_bank_users(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await store(repo, make_day())

    await notifier.emergency(EmergencyEvent(EventKind.ON, Scope.LEFT, STARTED, 4601), NOW)

    sent = by_chat(bot)
    assert sorted(sent) == [1, 3, 4]  # never the right-bank user 2
    plain = texts.EMERGENCY_ON.format(where=texts.EMERGENCY_WHERE["left"])
    assert (heading_of(sent[1].text), heading_of(sent[4].text)) == (plain, plain)
    assert texts.PLANNED_HEADING in sent[1].text
    assert sent[1].reply_markup is None
    conditional = sent[3]
    assert conditional.text == (
        texts.EMERGENCY_ON_IF_BANK.format(where=texts.EMERGENCY_WHERE["left"], bank="левом")
        + "\n\n"
        + texts.BANK_UNKNOWN_HINT
    )  # no schedule: it may not apply
    buttons = [b.callback_data for row in conditional.reply_markup.inline_keyboard for b in row]
    chat_3 = await address_id(repo, 3)
    expected = [NoticeBank(a=chat_3, bank=bank).pack() for bank in ("left", "right", "unknown")]
    assert buttons == expected
    assert pinned_chats(bot) == [1, 4]  # pinned buttons would go on the next edit


async def test_emergency_events_are_sent_once(bot, notifier: Notifier) -> None:
    event = EmergencyEvent(EventKind.OFF, Scope.RIGHT, STARTED, 4610)

    await notifier.emergency(event, NOW)
    await notifier.emergency(event, NOW + timedelta(minutes=1))

    sent = by_chat(bot)
    assert sorted(sent) == [2, 3]
    assert heading_of(sent[2].text) == texts.EMERGENCY_OFF.format(
        where=texts.EMERGENCY_WHERE["right"]
    )
    assert "Если ваш адрес на правом берегу, снова действуют" in sent[3].text


async def test_unclear_emergency_status_carries_no_schedule(bot, notifier: Notifier) -> None:
    event = EmergencyEvent(EventKind.UNCLEAR, Scope.KYIV, STARTED, 4601)

    await notifier.emergency(event, STARTED + timedelta(hours=12, minutes=5))

    sent = bot.requests_of(SendMessage)
    assert [m.chat_id for m in sent] == [1, 2, 3, 4]
    assert sent[0].text == texts.EMERGENCY_UNCLEAR.format(
        where=texts.EMERGENCY_WHERE["kyiv"], when="13 октября в 07:30"
    )
    assert bot.requests_of(PinChatMessage) == []


async def test_blocked_users_are_skipped(
    bot, notifier: Notifier, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.engine.notifier")
    bot.add_result_for(
        SendMessage, ok=False, error_code=403, description="Forbidden: bot was blocked by the user"
    )

    await notifier.emergency(on_kyiv(), NOW)

    assert [m.chat_id for m in bot.requests_of(SendMessage)] == [1, 2, 3, 4]
    assert "Chat 1 blocked the bot" in caplog.text
    assert pinned_chats(bot) == [2, 3, 4]


async def test_flood_control_is_waited_out(bot, notifier: Notifier, sleeps: list[float]) -> None:
    bot.add_result_for(
        SendMessage,
        ok=False,
        error_code=429,
        description="Too Many Requests: retry after 5",
        retry_after=5,
    )

    await notifier.emergency(on_kyiv(), NOW)

    assert sleeps == [5]
    assert [m.chat_id for m in bot.requests_of(SendMessage)] == [1, 1, 2, 3, 4]


# --- One message for a YASNO group emergency and a Kyiv-wide channel emergency ----


async def group_emergency(notifier: Notifier, repo: Repo, on: bool, now: datetime = NOW) -> None:
    """YASNO reports emergency shutdowns for group 57.1 today (`on`), or their end."""
    normal, emergency = make_day(), unknown_day(DayStatus.EMERGENCY)
    old, new = (normal, emergency) if on else (emergency, normal)
    await store(repo, new, at=now)
    await notifier.schedule_changed(old, new, now)


async def test_group_emergency_then_kyiv_channel_on_sends_one_message_per_user(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await group_emergency(notifier, repo, on=True)
    await notifier.emergency(on_kyiv(), NOW + timedelta(minutes=1))

    sent = by_chat(bot)
    assert sorted(sent) == [1, 2, 3, 4]  # 4 is not in group 57.1
    assert heading_of(sent[1].text) == texts.GROUP_EMERGENCY_ON.format(group="57.1")
    assert heading_of(sent[4].text) == KYIV_ON


async def test_kyiv_channel_on_then_group_emergency_sends_one_message_per_user(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await notifier.emergency(on_kyiv(), NOW)
    await group_emergency(notifier, repo, on=True, now=NOW + timedelta(minutes=1))

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == [1, 2, 3, 4]
    assert all(heading_of(m.text) == KYIV_ON for m in sent)


async def test_cancellations_are_merged_in_either_order(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await notifier.emergency(on_kyiv(), NOW)
    await group_emergency(notifier, repo, on=True)
    bot.requests.clear()

    await group_emergency(notifier, repo, on=False, now=NOW + timedelta(hours=1))
    await notifier.emergency(off_kyiv(), NOW + timedelta(hours=1, minutes=1))

    sent = by_chat(bot)
    assert sorted(sent) == [1, 2, 3, 4]
    assert heading_of(sent[1].text) == texts.GROUP_EMERGENCY_OFF.format(group="57.1")
    assert "Снова действует график" in sent[1].text
    assert heading_of(sent[4].text) == KYIV_OFF


async def test_channel_cancellation_first_suppresses_the_group_one(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await group_emergency(notifier, repo, on=True)
    bot.requests.clear()

    await notifier.emergency(off_kyiv(), NOW + timedelta(hours=1))
    await group_emergency(notifier, repo, on=False, now=NOW + timedelta(hours=1, minutes=1))

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == [1, 2, 3, 4]
    assert all(heading_of(m.text) == KYIV_OFF for m in sent)


async def test_a_second_emergency_on_the_same_day_is_announced_again(
    bot, notifier: Notifier
) -> None:
    evening = datetime(2026, 10, 13, 18, 0, tzinfo=KYIV)
    await notifier.emergency(on_kyiv(), NOW)
    await notifier.emergency(off_kyiv(), NOW + timedelta(hours=2))
    await notifier.emergency(on_kyiv(evening, 4620), evening)

    sent = [heading_of(m.text) for m in bot.requests_of(SendMessage) if m.chat_id == 1]
    assert sent == [KYIV_ON, KYIV_OFF, KYIV_ON]


async def test_an_emergency_end_as_a_change_of_today_lets_the_next_start_through(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await notifier.emergency(on_kyiv(), NOW)  # chat 1 hears of it
    await repo.update_user_settings(1, notify_emergency=False)
    await group_emergency(notifier, repo, on=False, now=NOW + timedelta(hours=1))
    await repo.update_user_settings(1, notify_emergency=True)
    bot.requests.clear()

    await notifier.emergency(on_kyiv(NOW + timedelta(hours=2), 4620), NOW + timedelta(hours=2))

    assert 1 in by_chat(bot)


async def test_bank_emergencies_keep_their_own_messages(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await group_emergency(notifier, repo, on=True)
    bot.requests.clear()

    await notifier.emergency(EmergencyEvent(EventKind.ON, Scope.LEFT, STARTED, 4601), NOW)

    assert sorted(m.chat_id for m in bot.requests_of(SendMessage)) == [1, 3, 4]


# --- District accident posts ----------------------------------------------------

# Real posts of 2026-10-14 (see tests/emergency/test_classifier.py).
POST_A = (
    "‼️ Київ: атака ворога призвела до аварійних відключень в Дарницькому, Дніпровському, "
    "Печерському, Соломʼянському та в частині Голосіївського району столиці. "
    "Стабілізаційні графіки в цих районах тимчасово не діють."
)
POST_B = (
    "‼️ Правий берег Києва: частина домівок залишилась без світла через аварію. "
    "Графіки відключень в столиці наразі не діють."
)
CITY_WIDE = "‼️Київ: нові масштабні відключення в столиці через обстріли"
LEFT_ACCIDENT = "‼️Лівий берег Києва: аварійні відключення через атаку ворога"
# Users 1-4 live on вул. Пчілки Олени (Дарницький). Extra users:
OBOLON = 11  # вул. 1-а Лінія: Оболонський, right bank
PECHERSK = 12  # бул. Українки Лесі: Печерський, right bank
TWO_MATCHED = 13  # вул. Антоновича: Голосіївський and Печерський, both in post A
ONE_MATCHED = 14  # вул. Басейна: Печерський and Шевченківський, only Печерський in post A
NO_DISTRICT_RIGHT = 15  # a street the table does not know, right bank
NO_DISTRICT_LEFT = 16  # the same, left bank
NO_DISTRICT_NO_BANK = 17  # the same, bank unknown
EXTRA_USERS: dict[int, tuple[str, Bank | None]] = {
    OBOLON: ("вул. 1-а Лінія", "right"),
    PECHERSK: ("бул. Українки Лесі", "right"),
    TWO_MATCHED: ("вул. Антоновича", "right"),
    ONE_MATCHED: ("вул. Басейна", "right"),
    NO_DISTRICT_RIGHT: ("вул. Невідома Тестова", "right"),
    NO_DISTRICT_LEFT: ("вул. Невідома Тестова", "left"),
    NO_DISTRICT_NO_BANK: ("вул. Невідома Тестова", None),
}


@pytest.fixture
async def accident_users(repo: Repo, add_address: AddAddress) -> None:
    for chat_id, (street, bank) in EXTRA_USERS.items():
        await add_address(
            repo,
            chat_id,
            street_label=street,
            yasno_street_id_hint=None,
            group_key="53.1",
            bank=bank,
            resolved_at=NOW,
        )


async def accident(notifier: Notifier, text: str, post_id: int = 4700, now: datetime = NOW):
    found = classify(text)
    assert found.kind is Kind.DISTRICT_ACCIDENT
    await notifier.district_accident(found, Post(post_id, now - timedelta(minutes=2), text), now)


def sent_by_chat(bot) -> dict[int, str]:
    return {chat_id: m.text for chat_id, m in by_chat(bot).items()}


async def test_post_a_reaches_its_districts_only(bot, notifier: Notifier, accident_users) -> None:
    await accident(notifier, POST_A)

    sent = sent_by_chat(bot)
    assert OBOLON not in sent
    expected = texts.ACCIDENT_YOURS_PARTIAL.format(districts="Дарницький р-н")
    assert [sent[c] for c in (1, 2, 3, 4)] == [expected] * 4
    assert sent[PECHERSK] == texts.ACCIDENT_YOURS_PARTIAL.format(districts="Печерський р-н")
    assert "график сейчас не действует" in expected
    assert bot.requests_of(PinChatMessage) == []  # no schedule, never pinned


async def test_post_b_reaches_right_bank_users(bot, notifier: Notifier, accident_users) -> None:
    await accident(notifier, POST_B)

    sent = sent_by_chat(bot)
    assert not {1, 2, 3, 4, NO_DISTRICT_LEFT} & set(sent)  # Дарницький is on the left bank
    assert sent[OBOLON] == texts.ACCIDENT_YOURS_PARTIAL.format(districts="Оболонський р-н")
    assert {OBOLON, PECHERSK, TWO_MATCHED, ONE_MATCHED, NO_DISTRICT_RIGHT} <= set(sent)


async def test_city_wide_post_reaches_everyone(bot, notifier: Notifier, accident_users) -> None:
    await accident(notifier, CITY_WIDE)

    sent = sent_by_chat(bot)
    assert sorted(sent) == [1, 2, 3, 4, *EXTRA_USERS]
    assert set(sent.values()) == {texts.ACCIDENT_CITY}


async def test_multi_district_users(bot, notifier: Notifier, accident_users) -> None:
    await accident(notifier, POST_A)

    sent = sent_by_chat(bot)
    both = texts.ACCIDENT_YOURS_PARTIAL.format(districts="Голосіївський, Печерський р-ны")
    assert sent[TWO_MATCHED] == both
    assert sent[ONE_MATCHED] == texts.ACCIDENT_IF.format(districts="Печерський р-н")


async def test_users_without_a_district_fall_back_to_the_bank(
    bot, notifier: Notifier, accident_users
) -> None:
    await accident(notifier, LEFT_ACCIDENT)

    sent = sent_by_chat(bot)
    left = "Дарницький, Деснянський, Дніпровський р-ны"
    assert sent[NO_DISTRICT_LEFT] == texts.ACCIDENT_YOURS.format(districts=left)
    assert NO_DISTRICT_RIGHT not in sent
    assert sent[NO_DISTRICT_NO_BANK] == texts.ACCIDENT_IF.format(districts=left)
    assert sent[1] == texts.ACCIDENT_YOURS.format(districts="Дарницький р-н")


async def test_partial_post_to_a_user_without_district_or_bank_is_conditional(
    bot, notifier: Notifier, accident_users
) -> None:
    await accident(notifier, POST_A)

    sent = sent_by_chat(bot)
    left = "Дарницький, Дніпровський р-ны"
    assert sent[NO_DISTRICT_LEFT] == texts.ACCIDENT_IF.format(districts=left)
    five = "Голосіївський, Дарницький, Дніпровський, Печерський, Солом'янський р-ны"
    assert sent[NO_DISTRICT_NO_BANK] == texts.ACCIDENT_IF.format(districts=five)


async def test_an_accident_post_is_sent_once(bot, notifier: Notifier) -> None:
    await accident(notifier, POST_A)
    await accident(notifier, POST_A, now=NOW + timedelta(minutes=2))

    assert [m.chat_id for m in bot.requests_of(SendMessage)] == [1, 2, 3, 4]


async def test_district_and_city_wide_accidents_are_separate_settings(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await repo.update_user_settings(1, notify_accident_district=False)
    await repo.update_user_settings(2, notify_accident_city=False)

    await accident(notifier, POST_A)
    assert sorted(sent_by_chat(bot)) == [2, 3, 4]
    bot.requests.clear()

    await accident(notifier, CITY_WIDE, post_id=4701)
    assert sorted(sent_by_chat(bot)) == [1, 3, 4]


async def test_accident_messages_respect_quiet_hours(bot, notifier: Notifier, repo: Repo) -> None:
    await set_quiet(repo, 2)

    await accident(notifier, POST_A, now=EVENING)

    sent = by_chat(bot)
    assert [c for c, m in sent.items() if m.disable_notification] == [2]


async def test_accidents_ring_through_quiet_hours_for_users_who_want_emergencies_with_sound(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await set_quiet(repo, 1, sound=True)
    await set_quiet(repo, 2)

    await accident(notifier, POST_A, now=EVENING)

    sent = by_chat(bot)
    assert sent[1].disable_notification is None
    assert sent[2].disable_notification is True


# --- Group changes and admin alerts -------------------------------------------


async def test_group_change_is_announced_and_the_message_is_pinned(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    await pin(pinned, bot, repo, make_day(), chats=[1])
    previous = (await pin_of(repo, 1)).message_id
    new_group = make_day(group="53.1", off=range(30, 34))
    await store(repo, new_group)
    await repo.update_group(await address_id(repo, 1), "53.1", NOW)
    moved = await repo.get_recipient(await address_id(repo, 1))

    await notifier.group_changed(moved, "57.1", new_group, NOW)

    (sent,) = notifications(bot)
    assert sent.chat_id == 1
    heading = texts.GROUP_CHANGED.format(old="57.1", new="53.1")
    assert sent.text.startswith(heading + "\n\n")
    assert "группа 53.1" in sent.text
    assert "❌ 15:00–17:00" in sent.text
    assert pinned_chats(bot) == [1]
    assert [u.message_id for u in bot.requests_of(UnpinChatMessage)] == [previous]
    record = await pin_of(repo, 1)
    assert (record.heading, record.kind) == (heading, PinKind.GROUP)


async def test_stale_source_alert_goes_to_the_admin(bot, notifier: Notifier, repo: Repo) -> None:
    await repo.add_user(ADMIN, NOW, language="ru")
    since = NOW - timedelta(minutes=31)

    await notifier.source_stale("yasno", since, NOW, "HTTP 503 from <app.yasno.ua>")

    (sent,) = bot.requests
    assert isinstance(sent, SendMessage)
    assert sent.chat_id == ADMIN
    assert "YASNO" in sent.text
    assert "31 мин" in sent.text
    assert "07:29" in sent.text
    assert "&lt;app.yasno.ua&gt;" in sent.text


async def test_stale_source_without_an_admin_is_only_logged(
    bot, repo: Repo, pinned: PinnedManager, caplog: pytest.LogCaptureFixture
) -> None:
    notifier = Notifier(bot, repo, pinned, admin_chat_id=None)

    await notifier.source_stale("tg", NOW - timedelta(hours=1), NOW, None, ever_ok=False)

    assert bot.requests == []
    assert "tg" in caplog.text


async def test_a_pinned_kyiv_emergency_start_is_not_edited_back_by_refresh(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    await store(repo, make_day(), make_day(group="53.1", off=range(30, 34)))
    await notifier.emergency(on_kyiv(), NOW)
    bot.requests.clear()

    for chat_id in [1, 2, 3, 4]:
        await pinned.refresh(chat_id, NOW + timedelta(minutes=2))

    assert bot.requests == []  # the stored days did not change: the emergency view stays


# --- Each recipient's language ------------------------------------------------------
# Every text comes from the recipient's own settings, never from whoever triggered the
# change. The seeded users are Russian; `as_uk` switches some. Schedule messages are
# compared by their heading: the body follows the language through `style_for`.


async def as_uk(repo: Repo, *chat_ids: int) -> None:
    for chat_id in chat_ids:
        await repo.update_user_settings(chat_id, language="uk")


def day_of(t: Texts, day: date) -> str:
    """The day label of a day header in `t`'s language, e.g. «Завтра, 14 октября»."""
    when = Texts.DATE.format(day=day.day, month=t.MONTHS_GENITIVE[day.month - 1])
    return (t.DAY_TODAY if day == TODAY else t.DAY_TOMORROW).format(date=when)


def _leaves(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [leaf for item in value.values() for leaf in _leaves(item)]
    if isinstance(value, tuple | frozenset):
        return [leaf for item in value for leaf in _leaves(item)]
    return []


def test_no_catalog_text_is_captured_at_import() -> None:
    """A text read once into a module-level value would freeze one language."""
    pairs = [value for value in vars(Texts).values() if isinstance(value, Tr)]
    catalog = {leaf for pair in pairs for leaf in _leaves(pair.uk) + _leaves(pair.ru)}
    captured = {
        name: leaf
        for name, value in vars(notifier_module).items()
        for leaf in _leaves(value)
        if leaf in catalog
    }
    assert captured == {}
    assert not hasattr(notifier_module, "_EMERGENCY_TEXT")


async def test_today_changed_comes_in_each_recipients_language(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await as_uk(repo, 2)
    old, new = make_day(), make_day(off=range(32, 36))
    await store(repo, new)

    await notifier.schedule_changed(old, new, NOW)

    sent = by_chat(bot)
    assert heading_of(sent[1].text) == heading_of(sent[3].text) == RU.TODAY_CHANGED
    assert heading_of(sent[2].text) == UK.TODAY_CHANGED
    assert (await pin_of(repo, 2)).heading == UK.TODAY_CHANGED


async def test_a_user_whose_language_is_not_known_yet_gets_ukrainian(
    bot, notifier: Notifier, repo: Repo, add_address: AddAddress
) -> None:
    legacy = 5
    # registered before languages: nothing stored
    await add_address(repo, legacy, bank="left", resolved_at=NOW, language=None)
    old, new = make_day(), make_day(off=range(32, 36))
    await store(repo, new)

    await notifier.schedule_changed(old, new, NOW)

    sent = by_chat(bot)
    assert heading_of(sent[legacy].text) == UK.TODAY_CHANGED
    assert heading_of(sent[1].text) == RU.TODAY_CHANGED


async def test_yasno_group_emergencies_come_in_each_recipients_language(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await as_uk(repo, 2)

    await group_emergency(notifier, repo, on=True)
    started = by_chat(bot)
    bot.requests.clear()
    await group_emergency(notifier, repo, on=False, now=NOW + timedelta(hours=1))
    ended = by_chat(bot)

    for t, chat_id in ((RU, 1), (UK, 2)):
        assert heading_of(started[chat_id].text) == t.GROUP_EMERGENCY_ON.format(group="57.1")
        assert heading_of(ended[chat_id].text) == t.GROUP_EMERGENCY_OFF.format(group="57.1")


async def test_tomorrow_notices_come_in_each_recipients_language_under_one_key(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await as_uk(repo, 2)
    published, changed = make_day(day=TOMORROW), make_day(day=TOMORROW, off=range(30, 34))
    await store(repo, make_day(), published, at=EVENING)

    await notifier.schedule_changed(tomorrow_waiting(), published, EVENING)
    first = by_chat(bot)
    bot.requests.clear()
    await store(repo, changed, at=EVENING)
    await notifier.schedule_changed(published, changed, EVENING + timedelta(minutes=2))
    second = by_chat(bot)

    for t, chat_id in ((RU, 1), (UK, 2)):
        assert first[chat_id].text.startswith(t.TOMORROW_PUBLISHED + "\n\n")
        assert second[chat_id].text.startswith(t.TOMORROW_CHANGED + "\n\n")
        key = address_key(tomorrow_event_key(changed), await address_id(repo, chat_id))
        assert not await repo.mark_delivered(key, chat_id, EVENING)


async def test_bank_emergencies_come_in_each_recipients_language(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await as_uk(repo, 3)  # bank unknown: the conditional message with the bank buttons
    await store(repo, make_day())

    await notifier.emergency(EmergencyEvent(EventKind.ON, Scope.LEFT, STARTED, 4601), NOW)

    sent = by_chat(bot)
    date = Texts.DATE.format(day=13, month=UK.MONTHS_GENITIVE[9])
    fields = {
        "where": UK.EMERGENCY_WHERE["left"],
        "when": UK.EMERGENCY_WHEN.format(date=date, time="07:30"),
        "bank": UK.BANK_PREPOSITIONAL["left"],
    }
    assert sent[3].text == UK.EMERGENCY_ON_IF_BANK.format(**fields) + "\n\n" + UK.BANK_UNKNOWN_HINT
    assert sent[3].reply_markup == keyboards.notice_bank_choice(UK, await address_id(repo, 3))
    assert heading_of(sent[1].text) == RU.EMERGENCY_ON.format(where=RU.EMERGENCY_WHERE["left"])


async def test_an_unclear_emergency_comes_in_each_recipients_language(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await as_uk(repo, 2)
    event = EmergencyEvent(EventKind.UNCLEAR, Scope.KYIV, STARTED, 4601)

    await notifier.emergency(event, STARTED + timedelta(hours=12, minutes=5))

    sent = by_chat(bot)
    for t, chat_id in ((RU, 1), (UK, 2)):
        date = Texts.DATE.format(day=13, month=t.MONTHS_GENITIVE[9])
        when = t.EMERGENCY_WHEN.format(date=date, time="07:30")
        expected = t.EMERGENCY_UNCLEAR.format(where=t.EMERGENCY_WHERE["kyiv"], when=when)
        assert sent[chat_id].text == expected


async def test_accidents_come_in_each_recipients_language(
    bot, notifier: Notifier, repo: Repo, accident_users
) -> None:
    await as_uk(repo, TWO_MATCHED, ONE_MATCHED)

    await accident(notifier, POST_A)

    sent = sent_by_chat(bot)
    both = UK.DISTRICTS.format(names="Голосіївський, Печерський")
    assert sent[TWO_MATCHED] == UK.ACCIDENT_YOURS_PARTIAL.format(districts=both)
    one = UK.DISTRICT.format(names="Печерський")
    assert sent[ONE_MATCHED] == UK.ACCIDENT_IF.format(districts=one)
    ru_one = RU.DISTRICT.format(names="Печерський")
    assert sent[PECHERSK] == RU.ACCIDENT_YOURS_PARTIAL.format(districts=ru_one)
    bot.requests.clear()

    await accident(notifier, CITY_WIDE, post_id=4701)

    sent = sent_by_chat(bot)
    assert sent[TWO_MATCHED] == sent[ONE_MATCHED] == UK.ACCIDENT_CITY
    assert sent[PECHERSK] == sent[1] == RU.ACCIDENT_CITY


async def test_a_digest_comes_in_the_users_language(bot, notifier: Notifier, repo: Repo) -> None:
    await as_uk(repo, 1)
    await store(repo, make_day())

    await send_digest(notifier, repo, 1)
    await send_digest(notifier, repo, 2)

    sent = by_chat(bot)
    assert heading_of(sent[1].text) == UK.DIGEST_HEADING.format(time="07:00")
    assert heading_of(sent[2].text) == RU.DIGEST_HEADING.format(time="07:00")


async def test_a_group_change_comes_in_the_users_language(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await as_uk(repo, 1)
    new_group = make_day(group="53.1", off=range(30, 34))
    await store(repo, new_group)
    await repo.update_group(await address_id(repo, 1), "53.1", NOW)

    await notifier.group_changed(await recipient(repo, 1), "57.1", new_group, NOW)

    (sent,) = notifications(bot)
    heading = UK.GROUP_CHANGED.format(old="57.1", new="53.1")
    assert sent.text.startswith(heading + "\n\n")
    assert (await pin_of(repo, 1)).heading == heading


@pytest.mark.parametrize("t", [UK, RU], ids=["uk", "ru"])
def test_reminder_texts_come_from_the_catalog_given(t: Texts) -> None:
    def text(kind: ReminderKind, until: str | None = None) -> str:
        return Reminder(kind, TODAY, 18, 25, until).text(t)

    assert text(ReminderKind.OFF, "12:30") == t.REMIND_OFF.format(minutes=25, end="12:30")
    assert text(ReminderKind.OFF) == t.REMIND_OFF_OPEN.format(minutes=25)
    assert text(ReminderKind.POSSIBLE) == t.REMIND_POSSIBLE.format(minutes=25)
    assert text(ReminderKind.ON) == t.REMIND_ON.format(minutes=25)


async def test_a_reminder_comes_in_the_language_of_the_settings_it_is_given(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await as_uk(repo, 2)
    reminder = Reminder(ReminderKind.OFF, TODAY, 18, 30, "12:30")
    later = Reminder(ReminderKind.OFF, TODAY, 32, 30, "18:00")
    first = await recipient(repo, 1)
    as_given = replace(first, settings=replace(first.settings, language="uk"))

    assert await notifier.remind([(as_given, reminder)], NOW) == 1  # as the jobs pass it
    assert await notifier.remind([(await recipient(repo, 2), reminder)], NOW) == 1
    assert await notifier.remind([(first, later)], NOW) == 1

    assert [(m.chat_id, m.text) for m in bot.requests_of(SendMessage)] == [
        (1, UK.REMIND_OFF.format(minutes=30, end="12:30")),
        (2, UK.REMIND_OFF.format(minutes=30, end="12:30")),
        (1, RU.REMIND_OFF.format(minutes=30, end="18:00")),
    ]


async def test_the_release_message_comes_in_each_recipients_language(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await as_uk(repo, 2)

    assert await notifier.announce(1, NOW) is True
    assert await notifier.announce(2, NOW) is True

    ru_message, uk_message = bot.requests_of(SendMessage)
    assert (ru_message.text, ru_message.reply_markup) == (
        RU.ANNOUNCE_PLAN6,
        keyboards.main_menu(RU),
    )
    assert (uk_message.text, uk_message.reply_markup) == (
        UK.ANNOUNCE_PLAN6,
        keyboards.main_menu(UK),
    )


async def test_admin_alerts_come_in_the_admin_chats_language_else_ukrainian(
    bot, notifier: Notifier, repo: Repo
) -> None:
    since = NOW - timedelta(minutes=31)
    error = "HTTP 503 from <app.yasno.ua>"

    await notifier.source_stale("yasno", since, NOW, error)  # the admin chat has no row
    await repo.add_user(ADMIN, NOW, language="ru")
    await notifier.source_stale("tg", since, NOW, None, ever_ok=False)

    without_row, russian = bot.requests_of(SendMessage)
    assert without_row.text == UK.ADMIN_SOURCE_STALE.format(
        source=html.escape(UK.SOURCE_NAMES["yasno"]),
        minutes=31,
        since="13.10 07:29",
        error=html.escape(error),
    )
    assert russian.text == RU.ADMIN_SOURCE_STALE.format(
        source=html.escape(RU.SOURCE_NAMES["tg"]),
        minutes=31,
        since=RU.ADMIN_NEVER_OK,
        error=Texts.ADMIN_NO_ERROR,
    )


async def test_a_language_switch_sends_nothing_again(bot, notifier: Notifier, repo: Repo) -> None:
    """Delivery keys carry no language, so a switch never re-sends a message."""
    old, new = make_day(), make_day(off=range(32, 36))
    await store(repo, new)
    reminder = Reminder(ReminderKind.OFF, TODAY, 18, 30, "12:30")
    await notifier.schedule_changed(old, new, NOW)
    assert await notifier.remind([(await recipient(repo, 1), reminder)], NOW) == 1
    await as_uk(repo, 1)
    bot.requests.clear()

    await notifier.schedule_changed(old, new, NOW + timedelta(minutes=2))

    in_uk = await recipient(repo, 1)
    assert await notifier.remind([(in_uk, reminder)], NOW + timedelta(minutes=1)) == 0
    assert 1 not in {m.chat_id for m in bot.requests_of(SendMessage)}
    key = f"today:57.1:{TODAY.isoformat()}:{day_hash(new)}:a{await address_id(repo, 2)}"
    assert not await repo.mark_delivered(key, 2, NOW)


async def test_a_switch_while_a_notice_is_on_its_way_is_redrawn_by_the_next_refresh(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    """The notice was rendered in Russian; the user switched to Ukrainian before it was
    pinned. The pin records the language sent, so the next refresh redraws the message
    under the Ukrainian neutral heading instead of keeping the Russian one."""
    old, new = make_day(), make_day(off=range(32, 36))
    await pin(pinned, bot, repo, old, chats=[1])
    await store(repo, new)

    async def switch_once_sent(make_request: Any, client: Any, method: Any) -> Any:
        result = await make_request(client, method)
        if isinstance(method, SendMessage) and method.chat_id == 1:
            await as_uk(repo, 1)  # the switch lands between the send and the pin
        return result

    bot.session.middleware(switch_once_sent)

    await notifier.schedule_changed(old, new, NOW)

    assert heading_of(by_chat(bot)[1].text) == RU.TODAY_CHANGED
    record = await pin_of(repo, 1)
    assert (record.heading, record.lang) == (RU.TODAY_CHANGED, "ru")
    bot.requests.clear()
    later = NOW + timedelta(minutes=2)

    await pinned.refresh(1, later)

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert edit.message_id == record.message_id
    uk_style = style_for(UserSettings(language="uk"))
    assert edit.text == render_schedule_message(
        UK.PIN_HEADING_NEUTRAL, LABEL, new, None, later, style=uk_style
    )
    redrawn = await pin_of(repo, 1)
    assert (redrawn.message_id, redrawn.heading, redrawn.lang) == (record.message_id, "", "uk")


# --- Several addresses in one chat ------------------------------------------------
# Chat 1 (57.1, left) adds «💼 Работа» in the same group with no bank; chat 4 (53.1, left)
# adds «🏡 Дача» in 57.1 on the right bank. Each message about an address starts with its
# name line; the primary («🏠 Дом», the default name) comes last and alone rings.

WORK, DACHA = "💼 Работа", "🏡 Дача"


@pytest.fixture
async def second_addresses(repo: Repo) -> dict[int, Address]:
    work = await repo.add_address(
        1, Location("бул. Українки Лесі", "5", None, "57.1", None, NOW), name=WORK
    )
    dacha = await repo.add_address(
        4, Location("вул. 1-а Лінія", "7", None, "57.1", "right", NOW), name=DACHA
    )
    assert work is not None and dacha is not None
    return {1: work, 4: dacha}


def name_line(address: Address, lang: Lang = "ru") -> str:
    """The first line of a message about `address` in a chat with 2 addresses."""
    tag = address_tag(address, 2, lang)
    assert tag is not None
    return Texts.ADDRESS_TAG.format(name=tag)


def about(
    address: Address, heading: str, today: ScheduleDay, now: datetime = NOW, **kwargs: Any
) -> str:
    """A schedule message about `address`, one of its chat's 2 addresses (Russian)."""
    tomorrow = kwargs.pop("tomorrow", None)
    return render_schedule_message(
        heading,
        format_address(address),
        today,
        tomorrow,
        now,
        style=RU_STYLE,
        tag=address_tag(address, 2, "ru"),
        **kwargs,
    )


def lines(message: SendMessage) -> list[str]:
    """[the first line, the heading under it (up to the first blank line)]."""
    first, _, rest = message.text.partition("\n")
    return [first, heading_of(rest)]


def of_chat(bot, chat_id: int) -> list[Any]:
    """Every request to `chat_id`, in order."""
    return [r for r in bot.requests if getattr(r, "chat_id", None) == chat_id]


async def addresses(repo: Repo, chat_id: int) -> list[Address]:
    """The chat's addresses, the primary first."""
    return await repo.addresses_of(chat_id)


async def test_a_change_goes_to_each_address_with_its_name_and_only_the_primary_rings(
    bot, notifier: Notifier, repo: Repo, second_addresses: dict[int, Address]
) -> None:
    old, new = make_day(), make_day(off=range(32, 36))
    await store(repo, new)
    home, work = await addresses(repo, 1)
    _, dacha = await addresses(repo, 4)

    await notifier.schedule_changed(old, new, NOW)

    sent = notifications(bot)
    assert [(m.chat_id, m.text) for m in sent] == [
        (1, about(work, texts.TODAY_CHANGED, new)),
        (1, about(home, texts.TODAY_CHANGED, new)),
        (2, schedule(texts.TODAY_CHANGED, new)),  # one address: no name line
        (3, schedule(texts.TODAY_CHANGED, new)),
        (4, about(dacha, texts.TODAY_CHANGED, new)),
    ]
    assert lines(sent[0]) == [name_line(work), texts.TODAY_CHANGED]
    assert lines(sent[1]) == [name_line(home), texts.TODAY_CHANGED]
    assert [m.disable_notification for m in sent] == [True, None, None, None, None]
    assert bot.calls == [SendMessage, PinChatMessage] * 5  # each pinned; no lift
    pins = [(p.chat_id, p.message_id) for p in bot.requests_of(PinChatMessage)]
    assert pins == [(1, 101), (1, 102), (2, 103), (3, 104), (4, 105)]
    assert [(await repo.get_pin(a.id)).message_id for a in (work, home, dacha)] == [101, 102, 105]
    assert (await repo.get_pin(work.id)).heading == texts.TODAY_CHANGED  # stored untagged
    bot.requests.clear()

    await notifier.schedule_changed(old, new, NOW + timedelta(minutes=2))

    assert bot.requests == []


async def test_a_muted_address_gets_its_pin_edited_and_its_sibling_still_rings(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo, second_addresses
) -> None:
    old = make_day()
    await pin(pinned, bot, repo, old, chats=[1])  # Работа, then Дом: the primary is newest
    home, work = await addresses(repo, 1)
    work_pin = (await repo.get_pin(work.id)).message_id
    await repo.set_address_notify(1, work.id, False)
    new = make_day(off=range(32, 36))
    await store(repo, new)

    await notifier.schedule_changed(old, new, NOW)

    chat_1 = of_chat(bot, 1)
    assert [type(r) for r in chat_1] == [
        SendMessage,
        PinChatMessage,
        UnpinChatMessage,
        EditMessageText,
    ]
    notice, _, _, edit = chat_1
    assert notice.text == about(home, texts.TODAY_CHANGED, new)
    assert notice.disable_notification is None
    assert (edit.message_id, edit.text) == (work_pin, about(work, texts.PIN_HEADING_NEUTRAL, new))


async def test_a_claimed_tomorrow_notice_of_one_address_keeps_only_that_one_back(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    today, tomorrow = make_day(), make_day(day=TOMORROW)
    await store(repo, today, tomorrow, at=EVENING)
    home, work = await addresses(repo, 1)
    await repo.mark_delivered(address_key(tomorrow_event_key(tomorrow), work.id), 1, EVENING)

    await notifier.schedule_changed(tomorrow_waiting(), tomorrow, EVENING)

    sent = notifications(bot)
    assert [m.chat_id for m in sent] == [1, 2, 3, 4]
    published = about(
        home, texts.TOMORROW_PUBLISHED, today, EVENING, tomorrow=tomorrow, tomorrow_first=True
    )
    assert sent[0].text == published
    assert sent[0].disable_notification is None  # the only new one in its chat


async def test_a_tomorrow_notice_per_address_keeps_the_name_on_top_with_tomorrow_first(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo, second_addresses
) -> None:
    today, tomorrow = make_day(), make_day(day=TOMORROW, off=range(4))
    await store(repo, today, tomorrow, at=EVENING)
    home, work = await addresses(repo, 1)

    await notifier.schedule_changed(tomorrow_waiting(), tomorrow, EVENING)

    chat_1 = [m for m in notifications(bot) if m.chat_id == 1]
    assert [m.text for m in chat_1] == [
        about(
            work, texts.TOMORROW_PUBLISHED, today, EVENING, tomorrow=tomorrow, tomorrow_first=True
        ),
        about(
            home, texts.TOMORROW_PUBLISHED, today, EVENING, tomorrow=tomorrow, tomorrow_first=True
        ),
    ]
    for message, address in zip(chat_1, (work, home), strict=True):
        assert lines(message) == [name_line(address), texts.TOMORROW_PUBLISHED]
        text = message.text
        assert text.index("Завтра, 14 октября") < text.index("Сегодня, 13 октября")
        assert text.index(format_address(address)) < text.index("Сегодня, 13 октября")
    bot.requests.clear()
    await pinned.refresh(1, EVENING + timedelta(minutes=2))  # both pins as sent
    assert bot.requests == []


async def test_one_batch_over_two_groups_sends_each_chat_its_primary_last(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    old_57, new_57 = make_day(), make_day(off=range(32, 36))
    old_53, new_53 = make_day(group="53.1"), make_day(group="53.1", off=range(30, 34))
    await store(repo, new_57, new_53)
    home, dacha = await addresses(repo, 4)

    await notifier.schedule_changes([(old_57, new_57), (old_53, new_53)], NOW)

    chat_4 = [m for m in notifications(bot) if m.chat_id == 4]
    assert [m.text for m in chat_4] == [
        about(dacha, texts.TODAY_CHANGED, new_57),
        about(home, texts.TODAY_CHANGED, new_53),
    ]
    assert [m.disable_notification for m in chat_4] == [True, None]
    assert [m.chat_id for m in notifications(bot)] == [1, 1, 2, 3, 4, 4]


async def test_a_channel_emergency_after_the_yasno_one_rings_for_the_new_address_and_lifts(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    normal, emergency = make_day(group="53.1"), unknown_day(DayStatus.EMERGENCY, group="53.1")
    await store(repo, emergency)
    await notifier.schedule_changed(normal, emergency, NOW)  # reaches chat 4's Дом only
    home, dacha = await addresses(repo, 4)
    home_pin = (await repo.get_pin(home.id)).message_id
    bot.requests.clear()

    await notifier.emergency(on_kyiv(), NOW + timedelta(minutes=1))

    chat_4 = of_chat(bot, 4)
    assert [type(r) for r in chat_4] == [
        SendMessage,
        PinChatMessage,
        SendMessage,
        PinChatMessage,
        UnpinChatMessage,
    ]
    notice, _, lifted, lifted_pin, unpin = chat_4
    assert lines(notice) == [name_line(dacha), KYIV_ON]
    assert notice.disable_notification is None  # the last new one: Дом had it already
    assert lines(lifted) == [name_line(home), texts.PIN_HEADING_NEUTRAL]
    assert lifted.disable_notification is True
    assert (await repo.get_pin(home.id)).message_id == lifted_pin.message_id
    assert unpin.message_id == home_pin


async def test_reminders_for_two_addresses_carry_their_names_and_ring_once(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    reminder = Reminder(ReminderKind.OFF, TODAY, 18, 30, "12:30")
    home, work = await addresses(repo, 1)
    due = [(await recipient(repo, 1, 1), reminder), (await recipient(repo, 1, 2), reminder)]
    text = reminder.text(RU)
    bot.add_result_for(SendMessage, ok=False, error_code=400, description="Bad Request: oops")

    assert await notifier.remind(due, NOW) == 1  # Работа's failed

    failed, ringing = bot.requests_of(SendMessage)
    assert (failed.text, failed.disable_notification) == (
        tagged(text, address_tag(work, 2, "ru")),
        True,
    )
    assert (ringing.text, ringing.disable_notification) == (
        tagged(text, address_tag(home, 2, "ru")),
        None,
    )
    bot.requests.clear()

    assert await notifier.remind(due, NOW + timedelta(minutes=1)) == 1

    (retried,) = bot.requests_of(SendMessage)
    assert retried.text == tagged(text, address_tag(work, 2, "ru"))
    assert retried.disable_notification is None  # alone now
    assert bot.calls == [SendMessage]  # never pinned, nothing lifted
    for address in (home, work):
        assert not await repo.mark_delivered(address_key(reminder.event_key(1), address.id), 1, NOW)


async def test_a_digest_goes_to_each_address_pinned_for_it_with_the_primary_last(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    day = make_day()
    await store(repo, day)
    home, work = await addresses(repo, 1)
    chat_1 = [await recipient(repo, 1, 2), await recipient(repo, 1, 1)]

    assert await notifier.digest(chat_1, TODAY, time(7), NOW) == 2

    sent = notifications(bot)
    assert [m.text for m in sent] == [about(work, DIGEST_7, day), about(home, DIGEST_7, day)]
    assert [m.disable_notification for m in sent] == [True, None]
    assert bot.calls == [SendMessage, PinChatMessage] * 2
    assert [(await repo.get_pin(a.id)).message_id for a in (work, home)] == [101, 102]
    assert (await repo.get_pin(work.id)).kind == PinKind.DIGEST
    bot.requests.clear()

    assert await notifier.digest(chat_1, TODAY, time(7), NOW + timedelta(minutes=1)) == 0
    assert bot.requests == []


async def test_a_digest_batch_puts_the_primary_last_and_needs_no_lift(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo, second_addresses
) -> None:
    day = make_day()
    await pin(pinned, bot, repo, day, chats=[1])
    home, work = await addresses(repo, 1)
    primary_first = [await recipient(repo, 1, 1), await recipient(repo, 1, 2)]

    assert await notifier.digest(primary_first, TODAY, time(7), NOW) == 2

    assert [m.text for m in bot.requests_of(SendMessage)] == [
        about(work, DIGEST_7, day),
        about(home, DIGEST_7, day),
    ]
    assert bot.calls == [SendMessage, PinChatMessage, UnpinChatMessage] * 2


async def test_kyiv_emergency_reaches_every_address_with_its_own_plan_but_no_muted_chat(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    normal_57, normal_53 = make_day(), make_day(group="53.1", off=range(30, 34))
    await store(repo, normal_57, normal_53)
    for address in await addresses(repo, 2):
        await repo.set_address_notify(2, address.id, False)
    home_1, work = await addresses(repo, 1)
    home_4, dacha = await addresses(repo, 4)

    await notifier.emergency(on_kyiv(), NOW)

    sent = notifications(bot)
    suspended_57 = replace(normal_57, status=DayStatus.EMERGENCY)
    suspended_53 = replace(normal_53, status=DayStatus.EMERGENCY)
    assert [(m.chat_id, m.text) for m in sent] == [
        (1, about(work, KYIV_ON, suspended_57, planned_today=normal_57)),
        (1, about(home_1, KYIV_ON, suspended_57, planned_today=normal_57)),
        (3, schedule(KYIV_ON, suspended_57, planned_today=normal_57)),
        (4, about(dacha, KYIV_ON, suspended_57, planned_today=normal_57)),
        (4, about(home_4, KYIV_ON, suspended_53, planned_today=normal_53)),
    ]
    assert [m.disable_notification for m in sent] == [True, None, None, True, None]
    assert len(bot.requests_of(PinChatMessage)) == 5


async def test_yasno_first_then_the_kyiv_channel_reaches_only_the_address_without_it(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    await group_emergency(notifier, repo, on=True)  # 57.1: chat 4's Дача, not its Дом
    home, _ = await addresses(repo, 4)
    bot.requests.clear()

    await notifier.emergency(on_kyiv(), NOW + timedelta(minutes=1))

    (sent,) = notifications(bot)
    assert sent.chat_id == 4
    assert lines(sent) == [name_line(home), KYIV_ON]
    assert sent.disable_notification is None


async def test_the_kyiv_channel_first_then_yasno_for_both_groups_sends_nothing_new(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    normal_57, normal_53 = make_day(), make_day(group="53.1")
    await store(repo, normal_57, normal_53)
    await notifier.emergency(on_kyiv(), NOW)
    bot.requests.clear()
    emergency_57 = unknown_day(DayStatus.EMERGENCY)
    emergency_53 = unknown_day(DayStatus.EMERGENCY, group="53.1")
    await store(repo, emergency_57, emergency_53)

    await notifier.schedule_changes(
        [(normal_57, emergency_57), (normal_53, emergency_53)], NOW + timedelta(minutes=1)
    )

    assert bot.requests_of(SendMessage) == []  # the pins may be edited, nothing is sent


async def test_a_second_kyiv_emergency_on_the_same_day_reaches_every_address_again(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    evening = datetime(2026, 10, 13, 18, 0, tzinfo=KYIV)
    home, work = await addresses(repo, 1)

    await notifier.emergency(on_kyiv(), NOW)
    await notifier.emergency(off_kyiv(), NOW + timedelta(hours=2))
    await notifier.emergency(on_kyiv(evening, 4620), evening)

    chat_1 = [lines(m) for m in notifications(bot) if m.chat_id == 1]
    assert chat_1 == [
        [name_line(address), heading]
        for heading in (KYIV_ON, KYIV_OFF, KYIV_ON)
        for address in (work, home)
    ]


async def test_a_bank_emergency_asks_the_bank_of_the_address_that_has_none(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    await store(repo, make_day())
    home_1, work = await addresses(repo, 1)
    home_4, _ = await addresses(repo, 4)

    await notifier.emergency(EmergencyEvent(EventKind.ON, Scope.LEFT, STARTED, 4601), NOW)

    conditional, plain = [m for m in notifications(bot) if m.chat_id == 1]
    expected = (
        texts.EMERGENCY_ON_IF_BANK.format(where=texts.EMERGENCY_WHERE["left"], bank="левом")
        + "\n\n"
        + texts.BANK_UNKNOWN_HINT
    )
    assert conditional.text == tagged(expected, address_tag(work, 2, "ru"))
    assert conditional.reply_markup == keyboards.notice_bank_choice(RU, work.id)
    assert conditional.disable_notification is True
    left = texts.EMERGENCY_ON.format(where=texts.EMERGENCY_WHERE["left"])
    assert lines(plain) == [name_line(home_1), left]
    assert plain.disable_notification is None
    assert await repo.get_pin(work.id) is None  # its buttons would go on the next edit
    assert (await repo.get_pin(home_1.id)).heading == left
    chat_4 = [m for m in notifications(bot) if m.chat_id == 4]
    assert [lines(m) for m in chat_4] == [[name_line(home_4), left]]  # Дача is on the right


async def test_an_unclear_kyiv_emergency_goes_once_per_chat_without_a_name(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    home, _ = await addresses(repo, 1)
    await repo.set_address_notify(1, home.id, False)  # Работа is still on
    await repo.set_address_notify(3, await address_id(repo, 3), False)  # chat 3: all muted
    event = EmergencyEvent(EventKind.UNCLEAR, Scope.KYIV, STARTED, 4601)

    await notifier.emergency(event, STARTED + timedelta(hours=12, minutes=5))

    sent = bot.requests_of(SendMessage)
    assert [m.chat_id for m in sent] == [1, 2, 4]
    unclear = texts.EMERGENCY_UNCLEAR.format(
        where=texts.EMERGENCY_WHERE["kyiv"], when="13 октября в 07:30"
    )
    assert {m.text for m in sent} == {unclear}
    assert bot.requests_of(PinChatMessage) == []
    assert not await repo.mark_delivered(f"em:kyiv:{STARTED.isoformat()}:unclear", 1, NOW)


async def test_district_accidents_go_to_each_named_address_with_its_name(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    home_1, work = await addresses(repo, 1)
    home_4, _ = await addresses(repo, 4)

    await accident(notifier, LEFT_ACCIDENT)  # Работа (Печерський) and Дача are on the right

    left = texts.ACCIDENT_YOURS.format(districts="Дарницький р-н")
    chat_1 = [m for m in notifications(bot) if m.chat_id == 1]
    assert [(m.text, m.disable_notification) for m in chat_1] == [
        (tagged(left, address_tag(home_1, 2, "ru")), None)
    ]
    chat_4 = [m for m in notifications(bot) if m.chat_id == 4]
    assert [m.text for m in chat_4] == [tagged(left, address_tag(home_4, 2, "ru"))]
    assert not await repo.mark_delivered(f"acc:4700:a{home_1.id}", 1, NOW)
    bot.requests.clear()

    await accident(notifier, POST_A, post_id=4701)

    chat_1 = [m for m in notifications(bot) if m.chat_id == 1]
    assert [(m.text, m.disable_notification) for m in chat_1] == [
        (
            tagged(
                texts.ACCIDENT_YOURS_PARTIAL.format(districts="Печерський р-н"),
                address_tag(work, 2, "ru"),
            ),
            True,
        ),
        (
            tagged(
                texts.ACCIDENT_YOURS_PARTIAL.format(districts="Дарницький р-н"),
                address_tag(home_1, 2, "ru"),
            ),
            None,
        ),
    ]
    assert bot.requests_of(PinChatMessage) == []


async def test_a_city_wide_accident_goes_once_per_chat_and_never_to_a_muted_one(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    await repo.set_address_notify(2, await address_id(repo, 2), False)

    await accident(notifier, CITY_WIDE)
    await accident(notifier, POST_A, post_id=4701)

    city = [m for m in bot.requests_of(SendMessage) if m.text == texts.ACCIDENT_CITY]
    assert [m.chat_id for m in city] == [1, 3, 4]  # untagged, once per chat
    assert 2 not in {m.chat_id for m in bot.requests_of(SendMessage)}
    assert not await repo.mark_delivered("acc:4700", 1, NOW)


async def test_a_group_change_of_one_address_is_sent_under_its_own_key(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    new_group = make_day(group="53.1", off=range(30, 34))
    await store(repo, new_group)
    _, work = await addresses(repo, 1)
    await repo.update_group(work.id, "53.1", NOW)

    await notifier.group_changed(await repo.get_recipient(work.id), "57.1", new_group, NOW)

    (sent,) = notifications(bot)
    heading = texts.GROUP_CHANGED.format(old="57.1", new="53.1")
    assert sent.text == about(replace(work, group_key="53.1"), heading, new_group)
    assert (await repo.get_pin(work.id)).kind == PinKind.GROUP
    key = f"group:57.1:53.1:{NOW.isoformat()}:a{work.id}"
    assert not await repo.mark_delivered(key, 1, NOW)


async def test_a_muted_address_that_changed_group_only_gets_its_pin_edited(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo, second_addresses
) -> None:
    await pin(pinned, bot, repo, make_day(), chats=[1])
    _, work = await addresses(repo, 1)
    work_pin = (await repo.get_pin(work.id)).message_id
    await repo.set_address_notify(1, work.id, False)
    new_group = make_day(group="53.1", off=range(30, 34))
    await store(repo, new_group)
    await repo.update_group(work.id, "53.1", NOW)

    await notifier.group_changed(await repo.get_recipient(work.id), "57.1", new_group, NOW)

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert edit.message_id == work_pin
    assert edit.text == about(replace(work, group_key="53.1"), texts.PIN_HEADING_NEUTRAL, new_group)


async def test_the_default_name_follows_the_chats_language(
    bot, notifier: Notifier, repo: Repo, second_addresses
) -> None:
    await as_uk(repo, 1)
    new = make_day(off=range(32, 36))
    await store(repo, new)
    home, work = await addresses(repo, 1)

    await notifier.schedule_changed(make_day(), new, NOW)

    to_work, to_home = [m for m in notifications(bot) if m.chat_id == 1]
    assert lines(to_home) == [name_line(home, "uk"), UK.TODAY_CHANGED]
    assert name_line(home, "uk") == Texts.ADDRESS_TAG.format(name=UK.ADDRESS_NAME_DEFAULT)
    assert lines(to_work) == [name_line(work, "uk"), UK.TODAY_CHANGED]
    assert name_line(work, "uk") == name_line(work, "ru")  # a custom name stays as typed


async def test_a_change_reaching_only_a_secondary_lifts_the_primary_back_on_top(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo, second_addresses
) -> None:
    old = make_day()
    await pin(pinned, bot, repo, old, chats=[4])  # Дача, then Дом (53.1): Дом is newest
    home, dacha = await addresses(repo, 4)
    home_pin = (await repo.get_pin(home.id)).message_id
    new = make_day(off=range(32, 36))
    await store(repo, new)

    await notifier.schedule_changed(old, new, NOW)

    chat_4 = of_chat(bot, 4)
    assert [type(r) for r in chat_4] == [
        SendMessage,
        PinChatMessage,
        UnpinChatMessage,
        SendMessage,
        PinChatMessage,
        UnpinChatMessage,
    ]
    notice, _, _, lifted, lifted_pin, unpin = chat_4
    assert notice.text == about(dacha, texts.TODAY_CHANGED, new)
    assert notice.disable_notification is None
    assert lines(lifted) == [name_line(home), texts.PIN_HEADING_NEUTRAL]
    assert lifted.disable_notification is True
    assert lifted_pin.message_id == (await repo.get_pin(home.id)).message_id
    assert unpin.message_id == home_pin
    bot.requests.clear()

    await notifier.schedule_changed(old, new, NOW + timedelta(minutes=2))

    assert bot.requests == []


async def test_an_emergency_for_a_secondary_of_a_chat_with_a_muted_primary_lifts_it(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo, second_addresses
) -> None:
    await pin(pinned, bot, repo, make_day(), chats=[1])
    home, work = await addresses(repo, 1)
    home_pin = (await repo.get_pin(home.id)).message_id
    await repo.set_address_notify(1, home.id, False)

    await notifier.emergency(on_kyiv(), NOW)

    chat_1 = of_chat(bot, 1)
    assert [type(r) for r in chat_1] == [
        SendMessage,
        PinChatMessage,
        UnpinChatMessage,
        SendMessage,
        PinChatMessage,
        UnpinChatMessage,
    ]
    notice, _, _, lifted, _, unpin = chat_1
    assert lines(notice) == [name_line(work), KYIV_ON]
    assert notice.disable_notification is None
    assert lines(lifted) == [name_line(home), texts.PIN_HEADING_NEUTRAL]
    assert lifted.disable_notification is True
    assert unpin.message_id == home_pin


# --- DTEK's per-house records (v9) ------------------------------------------------------
# Every seeded chat's address is house 1; each test hands the notifier changes the DTEK poller
# queued (`DtekChange`) for some of them. Records are of 2026-10-13, whose schedule, when
# stored, is off 09:00-12:30. Notices are text only, never pinned, and ring as usual.


def kyiv_at(hour: int, minute: int = 0) -> datetime:
    return datetime.combine(TODAY, time(hour, minute), tzinfo=KYIV)


ACCIDENT_REC = DtekRecord(kyiv_at(10, 47), kyiv_at(14, 51), "2", OutageClass.ACCIDENT)
CITY_REC = DtekRecord(kyiv_at(11, 36), kyiv_at(15, 47), "2", OutageClass.EMERGENCY_CITY)
SCHEDULED_REC = DtekRecord(kyiv_at(15), kyiv_at(17, 30), "2", OutageClass.STABILIZATION)
OPENED_RU = "🔴 <b>Авария по вашему адресу</b> (ДТЭК): света нет с 10:47, ориентировочно до 14:51."
CLOSED_RU = "🟢 <b>ДТЭК закрыл аварию (была с 10:47)</b> — свет должен быть."


def queued(
    change: Change,
    record: DtekRecord,
    ids: Iterable[int],
    *,
    end_prev: datetime | None = None,
    replaced: bool = False,
    held: HouseState | None = None,
) -> DtekChange:
    """A change the poller queued for the addresses `ids`, seen 3 min after the record's
    start; `held` is the house's state before it."""
    transition = Transition(change, record, record.start + timedelta(minutes=3), end_prev)
    return DtekChange(tuple(ids), transition, replaced, held or HouseState())


def open_with(record: DtekRecord) -> HouseState:
    return HouseState(Phase.OPEN, record)


def replacement(old: DtekRecord, new: DtekRecord, ids: Iterable[int]) -> list[DtekChange]:
    """`old` closed and `new` opened in one answer, as the poller queues them."""
    ids = tuple(ids)
    return [
        queued(Change.CLOSED, old, ids, replaced=True, held=open_with(old)),
        queued(Change.OPEN, new, ids, replaced=True, held=open_with(old)),
    ]


async def ids_of(repo: Repo, chats: Iterable[int] = GROUP_57) -> list[int]:
    return [await address_id(repo, chat_id) for chat_id in chats]


def key_of(record: DtekRecord, *parts: str) -> str:
    return ":".join(("dtek", record.start.astimezone(UTC).isoformat(), *parts))


def texts_of(bot) -> list[tuple[int, str]]:
    return [(m.chat_id, m.text) for m in notifications(bot)]


async def test_an_opened_record_goes_to_each_address_of_the_house_as_text_only(
    bot, notifier: Notifier, repo: Repo
) -> None:
    ids = await ids_of(repo)

    again = await notifier.dtek_changes([queued(Change.OPEN, ACCIDENT_REC, ids)], kyiv_at(10, 50))

    assert again == []  # nothing failed
    assert texts_of(bot) == [(chat_id, OPENED_RU) for chat_id in GROUP_57]
    assert all(m.reply_markup is None for m in bot.requests_of(SendMessage))
    assert all(m.disable_notification is None for m in bot.requests_of(SendMessage))  # they ring
    assert bot.requests_of(PinChatMessage) == []
    for chat_id, address in zip(GROUP_57, ids, strict=True):
        key = address_key(key_of(ACCIDENT_REC, "open"), address)
        assert not await repo.mark_delivered(key, chat_id, NOW)  # marked as delivered


@pytest.mark.parametrize(
    ("outage_class", "uk", "ru"),
    [
        (
            OutageClass.PLANNED,
            "Планові роботи за вашою адресою",
            "Плановые работы по вашему адресу",
        ),
        (
            OutageClass.EMERGENCY_CITY,
            "Екстрені відключення за вашою адресою",
            "Экстренные отключения по вашему адресу",
        ),
        (OutageClass.OTHER, "Відключення за вашою адресою", "Отключение по вашему адресу"),
    ],
)
async def test_an_opened_record_names_its_reason_in_each_language(
    bot, notifier: Notifier, repo: Repo, outage_class: OutageClass, uk: str, ru: str
) -> None:
    await as_uk(repo, 2)
    record = replace(ACCIDENT_REC, outage_class=outage_class, end_est=None)

    await notifier.dtek_changes(
        [queued(Change.OPEN, record, await ids_of(repo, [1, 2]))], kyiv_at(10, 50)
    )

    assert texts_of(bot) == [
        (1, f"🔴 <b>{ru}</b> (ДТЭК): света нет с 10:47."),
        (2, f"🔴 <b>{uk}</b> (ДТЕК): світла немає з 10:47."),
    ]


async def test_a_stabilization_record_never_notifies(bot, notifier: Notifier, repo: Repo) -> None:
    ids = await ids_of(repo)
    later = replace(SCHEDULED_REC, end_est=kyiv_at(18))
    other = replace(SCHEDULED_REC, start=kyiv_at(15, 20))
    changes = [
        queued(Change.OPEN, SCHEDULED_REC, ids),
        queued(
            Change.CHANGED,
            later,
            ids,
            end_prev=SCHEDULED_REC.end_est,
            held=open_with(SCHEDULED_REC),
        ),
        queued(Change.EXPIRED, later, ids, held=open_with(later)),
        queued(
            Change.REOPENED,
            later,
            ids,
            end_prev=later.end_est,
            held=HouseState(Phase.EXPIRED_UNCLEAR, later),
        ),
        *replacement(later, other, ids),
        queued(Change.CLOSED, other, ids, held=open_with(other)),
    ]

    assert await notifier.dtek_changes(changes, kyiv_at(16)) == []
    assert bot.requests == []


async def test_an_eta_move_is_told_from_30_minutes(bot, notifier: Notifier, repo: Repo) -> None:
    ids = await ids_of(repo, [1])
    moved_20 = replace(CITY_REC, end_est=kyiv_at(16, 7))
    moved_30 = replace(CITY_REC, end_est=moved_20.end_est + DTEK_MOVE_MIN)

    await notifier.dtek_changes(
        [
            queued(
                Change.CHANGED, moved_20, ids, end_prev=CITY_REC.end_est, held=open_with(CITY_REC)
            )
        ],
        kyiv_at(12),
    )
    assert bot.requests == []  # a 20 min move only updates what «💡» and the pin show

    await notifier.dtek_changes(
        [
            queued(
                Change.CHANGED, moved_30, ids, end_prev=moved_20.end_est, held=open_with(moved_20)
            )
        ],
        kyiv_at(12, 5),
    )
    assert texts_of(bot) == [
        (
            1,
            "🔁 <b>ДТЭК перенёс время включения</b>: света нет, ориентировочно до 16:37 "
            "(было до 16:07).",
        )
    ]


async def test_an_expired_record_back_with_a_4_hours_later_end_is_told_once_as_a_move(
    bot, notifier: Notifier, repo: Repo
) -> None:
    ids = await ids_of(repo, [1])
    later = replace(CITY_REC, end_est=CITY_REC.end_est + timedelta(hours=4))
    expired = queued(Change.EXPIRED, CITY_REC, ids, held=open_with(CITY_REC))
    back = queued(
        Change.REOPENED,
        later,
        ids,
        end_prev=CITY_REC.end_est,
        held=HouseState(Phase.EXPIRED_UNCLEAR, CITY_REC),
    )

    await notifier.dtek_changes([expired], kyiv_at(15, 50))
    await notifier.dtek_changes([back], kyiv_at(16, 5))
    await notifier.dtek_changes([back], kyiv_at(16, 10))  # the same change once more

    assert texts_of(bot) == [
        (
            1,
            "🔁 <b>ДТЭК перенёс время включения</b>: света нет, ориентировочно до 19:47 "
            "(было до 15:47).",
        )
    ]


@pytest.mark.parametrize(
    ("days", "now", "expected"),
    [
        pytest.param([make_day()], kyiv_at(21, 4), CLOSED_RU, id="plan on"),
        pytest.param(
            [make_day(off=range(22, 26))],
            kyiv_at(11, 30),
            "⚫ <b>ДТЭК закрыл аварию (была с 10:47)</b>, но по графику света нет до 13:00.",
            id="plan off",
        ),
        pytest.param(
            [make_day(off=range(40, SLOTS_PER_DAY))],
            kyiv_at(21, 4),
            "⚫ <b>ДТЭК закрыл аварию (была с 10:47)</b>, но по графику света нет.",
            id="plan off, end unknown",
        ),
        pytest.param(
            [make_day(possible=range(40, 42))],
            kyiv_at(20, 10),
            "❔ <b>ДТЭК закрыл аварию (была с 10:47)</b>, но по графику возможно отключение до "
            "21:00.",
            id="possible outage",
        ),
        pytest.param(
            [],
            kyiv_at(21, 4),
            "❔ <b>ДТЭК закрыл аварию (была с 10:47)</b>, но данных о графике нет.",
            id="no plan",
        ),
        pytest.param(
            [unknown_day(DayStatus.WAITING)],
            kyiv_at(21, 4),
            "❔ <b>ДТЭК закрыл аварию (была с 10:47)</b>, но данных о графике нет.",
            id="waiting",
        ),
        pytest.param(
            [unknown_day(DayStatus.EMERGENCY)],
            kyiv_at(21, 4),
            "⚠️ <b>ДТЭК закрыл аварию (была с 10:47)</b>, но идут экстренные отключения — "
            "график сейчас не действует.",
            id="emergency",
        ),
    ],
)
async def test_a_closed_record_says_power_should_be_on_only_when_the_plan_says_so(
    bot, notifier: Notifier, repo: Repo, days: list[ScheduleDay], now: datetime, expected: str
) -> None:
    await store(repo, *days)
    closed = queued(
        Change.CLOSED, ACCIDENT_REC, await ids_of(repo, [1]), held=open_with(ACCIDENT_REC)
    )

    await notifier.dtek_changes([closed], now)

    assert texts_of(bot) == [(1, expected)]


async def test_a_record_replaced_in_one_answer_is_one_notice_of_the_new_cause(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """2026-10-23 at a real house: the 10:47 accident gave way to an emergency record."""
    ids = await ids_of(repo, [1])

    await notifier.dtek_changes(replacement(ACCIDENT_REC, CITY_REC, ids), kyiv_at(11, 40))
    await notifier.dtek_changes(replacement(ACCIDENT_REC, CITY_REC, ids), kyiv_at(11, 45))

    assert texts_of(bot) == [
        (
            1,
            "🔴 <b>ДТЭК изменил причину</b>: экстренные отключения, света нет, ориентировочно "
            "до 15:47.",
        )
    ]
    # Keyed by the pair: the new record in the old one's place.
    after = key_of(CITY_REC, "after", ACCIDENT_REC.start.astimezone(UTC).isoformat())
    assert not await repo.mark_delivered(address_key(after, ids[0]), 1, NOW)
    # Never «закрыл аварию»: the old record's close is not marked either.
    assert await repo.mark_delivered(address_key(key_of(ACCIDENT_REC, "closed"), ids[0]), 1, NOW)


async def test_a_record_giving_way_to_a_scheduled_outage_says_so_as_its_close(
    bot, notifier: Notifier, repo: Repo
) -> None:
    ids = await ids_of(repo, [1, 2])
    scheduled = replace(ACCIDENT_REC, outage_class=OutageClass.STABILIZATION)

    await notifier.dtek_changes(
        [
            *replacement(ACCIDENT_REC, SCHEDULED_REC, ids[:1]),
            queued(  # the same record, now a stabilization one
                Change.CHANGED,
                scheduled,
                ids[1:],
                end_prev=ACCIDENT_REC.end_est,
                held=open_with(ACCIDENT_REC),
            ),
        ],
        kyiv_at(15, 5),
    )

    assert texts_of(bot) == [
        (
            1,
            "⚫ <b>ДТЭК закрыл аварию (была с 10:47)</b>; сейчас отключение по графику, "
            "ориентировочно до 17:30.",
        ),
        (
            2,
            "⚫ <b>ДТЭК закрыл аварию (была с 10:47)</b>; сейчас отключение по графику, "
            "ориентировочно до 14:51.",
        ),
    ]
    # Keyed by the pair: the accident and the stabilization record in its place.
    places = (SCHEDULED_REC.start, ACCIDENT_REC.start)
    for chat_id, address, then in zip((1, 2), ids, places, strict=True):
        key = key_of(ACCIDENT_REC, "scheduled", then.astimezone(UTC).isoformat())
        assert not await repo.mark_delivered(address_key(key, address), chat_id, NOW)
        closed = address_key(key_of(ACCIDENT_REC, "closed"), address)
        assert await repo.mark_delivered(closed, chat_id, NOW)  # its closing is still news


async def test_a_scheduled_outage_turning_into_another_one_is_told_as_opened(
    bot, notifier: Notifier, repo: Repo
) -> None:
    ids = await ids_of(repo, [1, 2])
    accident = DtekRecord(kyiv_at(15, 40), kyiv_at(19, 40), "2", OutageClass.ACCIDENT)
    reclassed = replace(SCHEDULED_REC, outage_class=OutageClass.ACCIDENT)

    await notifier.dtek_changes(
        [
            *replacement(SCHEDULED_REC, accident, ids[:1]),
            queued(
                Change.CHANGED,
                reclassed,
                ids[1:],
                end_prev=SCHEDULED_REC.end_est,
                held=open_with(SCHEDULED_REC),
            ),
        ],
        kyiv_at(15, 45),
    )

    assert texts_of(bot) == [
        (
            1,
            "🔴 <b>Авария по вашему адресу</b> (ДТЭК): света нет с 15:40, ориентировочно до 19:40.",
        ),
        (
            2,
            "🔴 <b>Авария по вашему адресу</b> (ДТЭК): света нет с 15:00, ориентировочно до 17:30.",
        ),
    ]


async def test_a_record_changing_its_class_tells_the_new_cause(
    bot, notifier: Notifier, repo: Repo
) -> None:
    ids = await ids_of(repo, [1])
    planned = replace(ACCIDENT_REC, outage_class=OutageClass.PLANNED)

    await notifier.dtek_changes(
        [
            queued(
                Change.CHANGED,
                planned,
                ids,
                end_prev=ACCIDENT_REC.end_est,
                held=open_with(ACCIDENT_REC),
            )
        ],
        kyiv_at(12),
    )

    assert texts_of(bot) == [
        (1, "🔴 <b>ДТЭК изменил причину</b>: плановые работы, света нет, ориентировочно до 14:51.")
    ]


async def test_a_muted_address_gets_no_dtek_notice(bot, notifier: Notifier, repo: Repo) -> None:
    await repo.set_address_notify(2, await address_id(repo, 2), False)

    await notifier.dtek_changes(
        [queued(Change.OPEN, ACCIDENT_REC, await ids_of(repo))], kyiv_at(10, 50)
    )

    assert [chat_id for chat_id, _ in texts_of(bot)] == [1, 3]


async def test_dtek_notices_are_silent_in_quiet_hours_even_with_emergency_sound(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await set_quiet(repo, 2)
    await set_quiet(repo, 3, sound=True)  # accidents in the channel would ring, these do not
    late = DtekRecord(kyiv_at(23, 10), None, "2", OutageClass.ACCIDENT)

    await notifier.dtek_changes([queued(Change.OPEN, late, await ids_of(repo))], EVENING)

    assert {m.chat_id: m.disable_notification for m in notifications(bot)} == {
        1: None,
        2: True,
        3: True,
    }


async def test_two_addresses_of_one_chat_ring_once_with_the_primary_last(
    bot, notifier: Notifier, repo: Repo, second_addresses: dict[int, Address]
) -> None:
    home, work = await addresses(repo, 1)

    await notifier.dtek_changes(
        [queued(Change.OPEN, ACCIDENT_REC, [home.id, work.id])], kyiv_at(10, 50)
    )

    first, last = notifications(bot)
    assert first.text == f"{name_line(work)}\n{OPENED_RU}"
    assert first.disable_notification is True
    assert last.text == f"{name_line(home)}\n{OPENED_RU}"
    assert last.disable_notification is None


async def test_the_same_change_drained_twice_is_sent_once(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """A change queued again after a restart, or by a second poll, reaches nobody twice."""
    change = queued(Change.OPEN, ACCIDENT_REC, await ids_of(repo, [1]))

    assert await notifier.dtek_changes([change], kyiv_at(10, 50)) == []
    assert await notifier.dtek_changes([change], kyiv_at(10, 55)) == []

    assert texts_of(bot) == [(1, OPENED_RU)]


FAILED_SEND = {"ok": False, "error_code": 500, "description": "Internal Server Error"}


async def test_a_dtek_notice_that_failed_is_handed_back_and_told_again_later(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """Delivery is at least once: a send that failed for a passing reason forgets its mark,
    and the change comes back to be told again; the addresses that got it get nothing."""
    ids = await ids_of(repo)
    change = queued(Change.OPEN, ACCIDENT_REC, ids)
    bot.add_result_for(SendMessage, result=sent_message(1, 501))
    bot.add_result_for(SendMessage, **FAILED_SEND)  # chat 2

    again = await notifier.dtek_changes([change], kyiv_at(10, 50))

    assert again == [change]
    key = address_key(key_of(ACCIDENT_REC, "open"), ids[1])
    assert await repo.unmark_delivered(key, 2) is False  # forgotten, so a retry may send it
    bot.requests.clear()

    assert await notifier.dtek_changes(again, kyiv_at(10, 51)) == []
    assert texts_of(bot) == [(2, OPENED_RU)]


async def test_a_chat_that_blocked_the_bot_keeps_its_dtek_mark_and_is_not_retried(
    bot, notifier: Notifier, repo: Repo
) -> None:
    ids = await ids_of(repo, [1])
    blocked = {"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked"}
    bot.add_result_for(SendMessage, **blocked)

    again = await notifier.dtek_changes([queued(Change.OPEN, ACCIDENT_REC, ids)], kyiv_at(10, 50))

    assert again == []
    assert not await repo.mark_delivered(address_key(key_of(ACCIDENT_REC, "open"), ids[0]), 1, NOW)


async def test_both_halves_of_a_replacement_come_back_when_its_notice_failed(
    bot, notifier: Notifier, repo: Repo
) -> None:
    ids = await ids_of(repo, [1])
    halves = replacement(ACCIDENT_REC, CITY_REC, ids)
    unrelated = queued(Change.OPEN, SCHEDULED_REC, ids)  # tells nothing, so nothing fails
    bot.add_result_for(SendMessage, **FAILED_SEND)

    assert await notifier.dtek_changes([*halves, unrelated], kyiv_at(11, 40)) == halves


async def test_a_failed_notice_is_not_told_again_once_a_later_one_of_its_house_went_out(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """Told late, an older notice would land after the news that replaced it (e.g. «closed»
    after «back»): a later change of the same house in the call supersedes it."""
    ids = await ids_of(repo, [1])
    opened = queued(Change.OPEN, ACCIDENT_REC, ids)
    closed = queued(Change.CLOSED, ACCIDENT_REC, ids, held=open_with(ACCIDENT_REC))
    elsewhere = queued(Change.OPEN, CITY_REC, await ids_of(repo, [4]))
    bot.add_result_for(SendMessage, **FAILED_SEND)  # chat 1's opened
    bot.add_result_for(SendMessage, result=sent_message(1, 502))  # chat 1's closed
    bot.add_result_for(SendMessage, **FAILED_SEND)  # chat 4's opened, the last of its house

    assert await notifier.dtek_changes([opened, closed, elsewhere], kyiv_at(14)) == [elsewhere]


# A record DTEK closed and then lists again (2026-10-24 review): told whatever its end.
CLOSED_CITY = HouseState(Phase.CLOSED, CITY_REC)
REOPENED_RU = (
    "🔴 <b>ДТЭК снова показывает экстренные отключения по вашему адресу</b>: света нет, "
    "ориентировочно до 15:47."
)
REOPENED_UK = (
    "🔴 <b>ДТЕК знову показує екстрені відключення за вашою адресою</b>: світла немає, "
    "орієнтовно до 15:47."
)


@pytest.mark.parametrize("moved", [timedelta(0), timedelta(minutes=20)], ids=["same", "20 min"])
async def test_a_record_back_after_dtek_closed_it_is_told_whatever_its_end(
    bot, notifier: Notifier, repo: Repo, moved: timedelta
) -> None:
    await as_uk(repo, 2)
    await store(repo, make_day())
    ids = await ids_of(repo, [1, 2])
    back = replace(CITY_REC, end_est=CITY_REC.end_est + moved)
    closed = queued(Change.CLOSED, CITY_REC, ids, held=open_with(CITY_REC))
    reopened = queued(Change.REOPENED, back, ids, end_prev=CITY_REC.end_est, held=CLOSED_CITY)

    await notifier.dtek_changes([closed], kyiv_at(14))
    bot.requests.clear()
    await notifier.dtek_changes([reopened], kyiv_at(14, 20))

    eta = f"{back.end_est:%H:%M}"
    assert texts_of(bot) == [
        (1, REOPENED_RU.replace("15:47", eta)),
        (2, REOPENED_UK.replace("15:47", eta)),
    ]
    for chat_id, address in zip((1, 2), ids, strict=True):
        key = address_key(key_of(CITY_REC, "reopened"), address)  # whatever its end
        assert not await repo.mark_delivered(key, chat_id, NOW)


async def test_a_record_closed_and_back_again_is_told_each_time(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """Each «closed» and each «back» is news, as an emergency's start and end are: a
    notice of one forgets the other's mark."""
    await store(repo, make_day())
    ids = await ids_of(repo, [1])
    closed = queued(Change.CLOSED, CITY_REC, ids, held=open_with(CITY_REC))
    reopened = queued(Change.REOPENED, CITY_REC, ids, end_prev=CITY_REC.end_est, held=CLOSED_CITY)
    closed_ru = "🟢 <b>ДТЭК закрыл экстренные отключения (были с 11:36)</b> — свет должен быть."

    for minute in (0, 15, 30, 45):
        await notifier.dtek_changes([closed], kyiv_at(14, minute))
        await notifier.dtek_changes([reopened], kyiv_at(14, minute + 5))
        await notifier.dtek_changes([reopened], kyiv_at(14, minute + 6))  # the same once more

    assert texts_of(bot) == [(1, closed_ru), (1, REOPENED_RU)] * 4


async def test_a_close_and_a_return_in_one_call_leave_the_return_marked_only(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """The close's forget must not undo the return's claim made in the same call."""
    await store(repo, make_day())
    ids = await ids_of(repo, [1])
    closed = queued(Change.CLOSED, CITY_REC, ids, held=open_with(CITY_REC))
    reopened = queued(Change.REOPENED, CITY_REC, ids, end_prev=CITY_REC.end_est, held=CLOSED_CITY)

    await notifier.dtek_changes([closed, reopened], kyiv_at(14))
    await notifier.dtek_changes([reopened], kyiv_at(14, 1))  # the same return once more

    assert [text for _, text in texts_of(bot)] == [
        "🟢 <b>ДТЭК закрыл экстренные отключения (были с 11:36)</b> — свет должен быть.",
        REOPENED_RU,
    ]
    assert await repo.mark_delivered(address_key(key_of(CITY_REC, "closed"), ids[0]), 1, NOW)


async def test_a_record_back_after_an_expiry_or_as_a_scheduled_outage_keeps_its_rules(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """Only a record DTEK closed is told when it comes back: one that expired is told as a
    move of 30 min or more, and a stabilization record never."""
    ids = await ids_of(repo, [1])
    near = replace(CITY_REC, end_est=CITY_REC.end_est + timedelta(minutes=20))
    closed_scheduled = HouseState(Phase.CLOSED, SCHEDULED_REC)
    scheduled_again = replace(SCHEDULED_REC, end_est=kyiv_at(19))
    changes = [
        queued(
            Change.REOPENED,
            near,
            ids,
            end_prev=CITY_REC.end_est,
            held=HouseState(Phase.EXPIRED_UNCLEAR, CITY_REC),
        ),
        queued(
            Change.REOPENED,
            scheduled_again,
            ids,
            end_prev=SCHEDULED_REC.end_est,
            held=closed_scheduled,
        ),
        queued(
            Change.REOPENED,
            replace(CITY_REC, outage_class=OutageClass.STABILIZATION),
            ids,
            end_prev=CITY_REC.end_est,
            held=CLOSED_CITY,
        ),
    ]

    assert await notifier.dtek_changes(changes, kyiv_at(15)) == []
    assert bot.requests == []


async def test_dtek_notices_come_in_each_recipients_language(
    bot, notifier: Notifier, repo: Repo
) -> None:
    await as_uk(repo, 2)
    await store(repo, make_day())
    ids = await ids_of(repo, [1, 2])

    await notifier.dtek_changes(
        [queued(Change.CLOSED, ACCIDENT_REC, ids, held=open_with(ACCIDENT_REC))], kyiv_at(21, 4)
    )

    assert texts_of(bot) == [
        (1, CLOSED_RU),
        (2, "🟢 <b>ДТЕК закрив аварію (була з 10:47)</b> — світло має бути."),
    ]


async def test_after_dtek_changes_the_pins_of_their_addresses_are_brought_up_to_date(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await pin(pinned, bot, repo, make_day(), chats=[1, 2])
    await repo.set_address_notify(2, await address_id(repo, 2), False)
    refreshed: list[tuple[int, int | None]] = []
    refresh = pinned.refresh

    async def spy(chat_id: int, now: datetime, **kwargs: Any) -> bool:
        refreshed.append((chat_id, kwargs.get("address_id")))
        return await refresh(chat_id, now, **kwargs)

    monkeypatch.setattr(pinned, "refresh", spy)
    ids = await ids_of(repo)
    expired = queued(Change.EXPIRED, ACCIDENT_REC, ids, held=open_with(ACCIDENT_REC))

    await notifier.dtek_changes([queued(Change.OPEN, ACCIDENT_REC, ids), expired], kyiv_at(10, 50))

    # Chat 3 has no pin yet; the muted address is kept current; nothing is lifted.
    assert refreshed == [(1, ids[0]), (2, ids[1])]
    assert [m.chat_id for m in bot.requests_of(SendMessage)] == [1, 3]
    assert bot.requests_of(PinChatMessage) == []


def test_dtek_notices_pair_a_replacement_and_name_their_keys() -> None:
    ids = (7,)
    moved = replace(CITY_REC, end_est=kyiv_at(19, 35))
    found = dtek_notices(
        [
            queued(Change.OPEN, ACCIDENT_REC, ids),
            *replacement(ACCIDENT_REC, CITY_REC, ids),
            queued(Change.CHANGED, moved, ids, end_prev=CITY_REC.end_est, held=open_with(CITY_REC)),
            queued(Change.EXPIRED, moved, ids, held=open_with(moved)),
            queued(Change.CLOSED, moved, ids, held=HouseState(Phase.EXPIRED_UNCLEAR, moved)),
            queued(
                Change.REOPENED,
                moved,
                ids,
                end_prev=moved.end_est,
                held=HouseState(Phase.CLOSED, moved),
            ),
        ]
    )

    assert [(address_ids, n.news, n.key) for address_ids, n in found] == [
        (ids, DtekNews.OPENED, key_of(ACCIDENT_REC, "open")),
        (ids, DtekNews.CAUSE, key_of(CITY_REC, "after", "2026-10-13T07:47:00+00:00")),
        (
            ids,
            DtekNews.MOVED,
            key_of(CITY_REC, "eta", "2026-10-13T16:35:00+00:00", "emergency_city"),
        ),
        (ids, DtekNews.CLOSED, key_of(CITY_REC, "closed")),
        (ids, DtekNews.REOPENED, key_of(CITY_REC, "reopened")),
    ]
    # A close and a return forget each other's mark, so the next one is told again; so does
    # the news of a record in another's place, of its own close.
    cause, closed, reopened = found[1][1], found[-2][1], found[-1][1]
    assert (closed.forget, reopened.forget) == (reopened.key, closed.key)
    assert cause.forget == closed.key


def test_only_the_two_halves_of_one_houses_replacement_are_paired() -> None:
    lone = queued(Change.CLOSED, ACCIDENT_REC, (7,), replaced=True, held=open_with(ACCIDENT_REC))
    other = queued(Change.OPEN, CITY_REC, (8,), replaced=True, held=open_with(ACCIDENT_REC))

    found = dtek_notices([lone, other])

    assert [(address_ids, n.news) for address_ids, n in found] == [
        ((7,), DtekNews.CLOSED),
        ((8,), DtekNews.OPENED),
    ]


def test_a_replacement_of_the_same_class_is_told_only_as_a_move() -> None:
    ids = (7,)
    again = DtekRecord(kyiv_at(14, 40), kyiv_at(18, 40), "2", OutageClass.ACCIDENT)
    near = replace(again, end_est=ACCIDENT_REC.end_est + timedelta(minutes=10))

    ((_, moved),) = dtek_notices(replacement(ACCIDENT_REC, again, ids))

    assert (moved.news, moved.key, moved.end_prev) == (
        DtekNews.MOVED,
        key_of(again, "after", ACCIDENT_REC.start.astimezone(UTC).isoformat()),
        ACCIDENT_REC.end_est,
    )
    assert dtek_text(moved, None, kyiv_at(14, 45), RU) == (
        "🔁 <b>ДТЭК перенёс время включения</b>: света нет, ориентировочно до 18:40 "
        "(было до 14:51)."
    )
    assert dtek_notices(replacement(ACCIDENT_REC, near, ids)) == []


def test_an_eta_move_counts_either_way_and_needs_both_ends() -> None:
    ids = (7,)
    held = open_with(CITY_REC)
    earlier = replace(CITY_REC, end_est=CITY_REC.end_est - timedelta(minutes=47))
    gone = replace(CITY_REC, end_est=None)
    found = replace(CITY_REC, end_est=kyiv_at(23, 20))
    no_end = open_with(gone)

    ((_, sooner),) = dtek_notices(
        [queued(Change.CHANGED, earlier, ids, end_prev=CITY_REC.end_est, held=held)]
    )

    assert sooner.news is DtekNews.MOVED
    assert (
        dtek_notices([queued(Change.CHANGED, gone, ids, end_prev=CITY_REC.end_est, held=held)])
        == []
    )
    assert dtek_notices([queued(Change.CHANGED, found, ids, held=no_end)]) == []


@pytest.mark.parametrize("t", [UK, RU], ids=["uk", "ru"])
def test_no_dtek_notice_says_that_power_is_on(t: Texts) -> None:
    """DTEK's records leave scheduled outages out: at most «свет должен быть» by the plan."""
    notices = [
        DtekNotice(DtekNews.OPENED, "k", ACCIDENT_REC),
        DtekNotice(DtekNews.MOVED, "k", CITY_REC, end_prev=kyiv_at(14)),
        DtekNotice(DtekNews.CAUSE, "k", CITY_REC),
        DtekNotice(DtekNews.CLOSED, "k", ACCIDENT_REC),
        DtekNotice(DtekNews.SCHEDULED, "k", ACCIDENT_REC, then=SCHEDULED_REC),
        DtekNotice(DtekNews.REOPENED, "k", CITY_REC),
    ]
    plans = [
        None,
        PlanNow(),
        PlanNow(SlotState.ON, kyiv_at(17)),
        PlanNow(SlotState.OFF, kyiv_at(17)),
        PlanNow(SlotState.POSSIBLE),
        PlanNow(SlotState.ON, emergency=True),
    ]
    for notice in notices:
        for plan in plans:
            text = dtek_text(notice, plan, kyiv_at(16), t).casefold()
            assert "свет есть" not in text and "світло є" not in text, text


# A closed record that comes back, the second review of 2026-10-24: the user always ends on
# DTEK's latest news, and a closing after a return in one call is told after it.
CLOSED_CITY_RU = "🟢 <b>ДТЭК закрыл экстренные отключения (были с 11:36)</b> — свет должен быть."


async def test_a_close_after_a_return_in_one_call_is_told_after_it(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """The return forgets the first closing's mark before the second closing claims it, so
    the second closing is no duplicate of the first."""
    await store(repo, make_day())
    ids = await ids_of(repo, [1])
    closed = queued(Change.CLOSED, CITY_REC, ids, held=open_with(CITY_REC))
    reopened = queued(Change.REOPENED, CITY_REC, ids, end_prev=CITY_REC.end_est, held=CLOSED_CITY)
    await notifier.dtek_changes([closed], kyiv_at(14))
    bot.requests.clear()

    assert await notifier.dtek_changes([reopened, closed], kyiv_at(14, 20)) == []

    assert texts_of(bot) == [(1, REOPENED_RU), (1, CLOSED_CITY_RU)]
    assert [m.disable_notification for m in notifications(bot)] == [True, None]  # one ring
    bot.requests.clear()
    await notifier.dtek_changes([reopened], kyiv_at(14, 30))  # back once more: told again
    assert texts_of(bot) == [(1, REOPENED_RU)]


async def test_a_return_that_failed_keeps_back_the_close_after_it(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """Told without the return before it, the second closing would repeat the first: the
    user's latest news is that closing already."""
    await store(repo, make_day())
    ids = await ids_of(repo, [1])
    closed = queued(Change.CLOSED, CITY_REC, ids, held=open_with(CITY_REC))
    reopened = queued(Change.REOPENED, CITY_REC, ids, end_prev=CITY_REC.end_est, held=CLOSED_CITY)
    await notifier.dtek_changes([closed], kyiv_at(14))
    bot.requests.clear()
    bot.add_result_for(SendMessage, **FAILED_SEND)  # the return

    assert await notifier.dtek_changes([reopened, closed], kyiv_at(14, 20)) == []

    assert texts_of(bot) == [(1, REOPENED_RU)]  # tried and failed; the closing never sent
    bot.requests.clear()
    await notifier.dtek_changes([reopened], kyiv_at(14, 30))  # its mark was forgotten
    assert texts_of(bot) == [(1, REOPENED_RU)]


class _SendRaises(BaseRequestMiddleware):
    """The `nth` message sent raises `error` instead of reaching Telegram, as a database
    error or a cancellation in the middle of a batch would; it is not recorded."""

    def __init__(self, nth: int, error: BaseException) -> None:
        self.nth, self.error, self.sends = nth, error, 0

    async def __call__(self, make_request: Any, bot: Any, method: Any) -> Any:
        if isinstance(method, SendMessage):
            self.sends += 1
            if self.sends == self.nth:
                raise self.error
        return await make_request(bot, method)


@pytest.mark.parametrize(
    "error",
    [asyncio.CancelledError(), sqlite3.OperationalError("database is locked")],
    ids=["cancelled", "database"],
)
@pytest.mark.parametrize("nth", [1, 2], ids=["first", "second"])
async def test_an_error_in_the_middle_of_a_batch_releases_the_claims_not_sent(
    bot,
    notifier: Notifier,
    repo: Repo,
    second_addresses: dict[int, Address],
    nth: int,
    error: BaseException,
) -> None:
    """A batch claims every message of a chat before it sends the first: an error that is
    no Telegram answer releases the claims of the messages not sent, so handing the change
    in again (the jobs do) tells exactly those."""
    home, work = await addresses(repo, 1)
    change = queued(Change.OPEN, ACCIDENT_REC, [home.id, work.id])
    bot.session.middleware(_SendRaises(nth, error))

    with pytest.raises(type(error)):
        await notifier.dtek_changes([change], kyiv_at(10, 50))
    assert texts_of(bot) == [(1, f"{name_line(work)}\n{OPENED_RU}")][: nth - 1]
    bot.requests.clear()

    assert await notifier.dtek_changes([change], kyiv_at(10, 51)) == []

    expected = [f"{name_line(work)}\n{OPENED_RU}", f"{name_line(home)}\n{OPENED_RU}"]
    assert [text for _, text in texts_of(bot)] == expected[nth - 1 :]
    assert notifications(bot)[-1].disable_notification is None  # the last one rings


async def test_a_retried_notice_is_dropped_once_a_later_notice_of_its_house_is_in_the_call(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """Told now, a notice that failed before would be stale news, just ahead of the newer
    one (2026-10-24 review): the addresses it missed get the newer one only."""
    await store(repo, make_day())
    ids = await ids_of(repo, [1, 2])
    opened = queued(Change.OPEN, ACCIDENT_REC, ids)
    closed = queued(Change.CLOSED, ACCIDENT_REC, ids, held=open_with(ACCIDENT_REC))
    bot.add_result_for(SendMessage, result=sent_message(1, 501))
    bot.add_result_for(SendMessage, **FAILED_SEND)  # chat 2
    assert await notifier.dtek_changes([opened], kyiv_at(10, 50)) == [opened]
    bot.requests.clear()

    assert await notifier.dtek_changes([opened, closed], kyiv_at(21, 4), retried=1) == []

    assert texts_of(bot) == [(1, CLOSED_RU), (2, CLOSED_RU)]


async def test_a_retried_notice_is_told_when_the_later_change_of_its_house_tells_nothing(
    bot, notifier: Notifier, repo: Repo
) -> None:
    ids = await ids_of(repo, [1, 2])
    opened = queued(Change.OPEN, ACCIDENT_REC, ids)
    expired = queued(Change.EXPIRED, ACCIDENT_REC, ids, held=open_with(ACCIDENT_REC))
    bot.add_result_for(SendMessage, result=sent_message(1, 501))
    bot.add_result_for(SendMessage, **FAILED_SEND)  # chat 2
    await notifier.dtek_changes([opened], kyiv_at(10, 50))
    bot.requests.clear()

    assert await notifier.dtek_changes([opened, expired], kyiv_at(14, 50), retried=1) == []

    assert texts_of(bot) == [(2, OPENED_RU)]


@pytest.mark.parametrize(
    "description",
    ["Bad Request: chat not found", "Bad Request: can't parse entities: unclosed tag"],
)
async def test_a_dtek_notice_telegram_rejects_keeps_its_mark_and_is_not_handed_back(
    bot, notifier: Notifier, repo: Repo, description: str
) -> None:
    """A Bad Request would be refused again: only network and server errors, and flood
    control that lasts, are worth another try."""
    ids = await ids_of(repo, [1, 2])
    change = queued(Change.OPEN, ACCIDENT_REC, ids)
    bot.add_result_for(SendMessage, ok=False, error_code=400, description=description)

    assert await notifier.dtek_changes([change], kyiv_at(10, 50)) == []

    assert [chat_id for chat_id, _ in texts_of(bot)] == [1, 2]  # chat 2 got it
    key = address_key(key_of(ACCIDENT_REC, "open"), ids[0])
    assert not await repo.mark_delivered(key, 1, NOW)  # kept: never sent again


async def test_a_dtek_notice_held_up_by_flood_control_is_handed_back(
    bot, notifier: Notifier, repo: Repo, sleeps: list[float]
) -> None:
    ids = await ids_of(repo, [1])
    change = queued(Change.OPEN, ACCIDENT_REC, ids)
    for _ in range(notifier_module.MAX_ATTEMPTS):
        bot.add_result_for(
            SendMessage,
            ok=False,
            error_code=429,
            description="Too Many Requests: retry after 5",
            retry_after=5,
        )

    assert await notifier.dtek_changes([change], kyiv_at(10, 50)) == [change]

    assert await notifier.dtek_changes([change], kyiv_at(10, 51)) == []
    assert texts_of(bot)[-1] == (1, OPENED_RU)


@pytest.mark.parametrize("moved", [DTEK_MOVE_MIN, timedelta(hours=1)], ids=["30 min", "1 h"])
async def test_an_expired_record_back_with_its_end_moved_by_30_min_or_more_is_told_as_a_move(
    bot, notifier: Notifier, repo: Repo, moved: timedelta
) -> None:
    """The transitions as the house tracker makes them: gone 2 min before its estimated end
    (an expiry), then listed again with a later end (REOPENED with the end before)."""
    ids = tuple(await ids_of(repo, [1]))
    later = replace(CITY_REC, end_est=CITY_REC.end_est + moved)
    opened, _ = step(HouseState(), HouseRead(record=CITY_REC), kyiv_at(11, 40), "1")
    expired, (gone,) = step(opened, HouseRead(), kyiv_at(15, 45), "2")
    _, (back,) = step(expired, HouseRead(record=later), kyiv_at(15, 55), "3")
    assert (gone.change, back.change, back.end_prev) == (
        Change.EXPIRED,
        Change.REOPENED,
        CITY_REC.end_est,
    )
    changes = [DtekChange(ids, gone, before=opened), DtekChange(ids, back, before=expired)]

    assert await notifier.dtek_changes(changes, kyiv_at(15, 56)) == []

    eta = f"{later.end_est:%H:%M}"
    assert texts_of(bot) == [
        (
            1,
            f"🔁 <b>ДТЭК перенёс время включения</b>: света нет, ориентировочно до {eta} "
            "(было до 15:47).",
        )
    ]
    key = key_of(CITY_REC, "eta", later.end_est.astimezone(UTC).isoformat(), "emergency_city")
    assert not await repo.mark_delivered(address_key(key, ids[0]), 1, NOW)


async def test_a_scheduled_outage_dtek_closed_that_comes_back_as_an_outage_is_told_as_opened(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """Nobody was told of the stabilization record or of its closing, so its return as an
    accident is news of an outage."""
    ids = await ids_of(repo, [1])
    accident = replace(SCHEDULED_REC, outage_class=OutageClass.ACCIDENT)
    back = queued(
        Change.REOPENED,
        accident,
        ids,
        end_prev=SCHEDULED_REC.end_est,
        held=HouseState(Phase.CLOSED, SCHEDULED_REC),
    )

    assert await notifier.dtek_changes([back], kyiv_at(15, 10)) == []

    assert texts_of(bot) == [
        (1, "🔴 <b>Авария по вашему адресу</b> (ДТЭК): света нет с 15:00, ориентировочно до 17:30.")
    ]
    after = key_of(accident, "after", SCHEDULED_REC.start.astimezone(UTC).isoformat())
    assert not await repo.mark_delivered(address_key(after, ids[0]), 1, NOW)


# --- DTEK's line on the schedule messages the notifier pins (v9) -----------------------
# While DTEK has an open accident at an address, every schedule message about it shows DTEK's
# line above the heading, as its pinned message does. The message is rendered, and pinned, with
# that address's DTEK row, so the next refresh finds the hash of what it shows.

PIN_ACCIDENT = DtekRecord(STARTED, kyiv_at(11, 30), "2", OutageClass.ACCIDENT)
PIN_LINE = "🔴 Авария (ДТЭК): света нет, ориентировочно до 11:30"


async def open_accident(repo: Repo, *chat_ids: int) -> None:
    """An open DTEK accident at the primary address of each chat, answered 4 min ago."""
    checked = NOW - timedelta(minutes=4)
    state = HouseState(Phase.OPEN, PIN_ACCIDENT)
    rows = [
        DtekStatus(await address_id(repo, c), DtekMatch.OK, checked, state, checked, checked)
        for c in chat_ids
    ]
    assert await repo.save_dtek_statuses(rows) == len(rows)


async def test_a_schedule_change_during_an_open_accident_is_pinned_with_dtek_s_line(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    old, new = make_day(), make_day(off=[*range(18, 25), *range(32, 36)])
    await pin(pinned, bot, repo, old, chats=[1, 2])
    await open_accident(repo, 1)
    await store(repo, new)

    await notifier.schedule_changed(old, new, NOW)

    sent = by_chat(bot)
    assert sent[1].text == schedule(texts.TODAY_CHANGED, new, power_line=PIN_LINE)
    assert sent[2].text == schedule(texts.TODAY_CHANGED, new)  # no record at its address
    assert pinned_chats(bot) == [1, 2, 3]
    assert (await pin_of(repo, 1)).heading == texts.TODAY_CHANGED  # never the line
    bot.requests.clear()
    for chat_id in GROUP_57:
        await pinned.refresh(chat_id, NOW + timedelta(minutes=2))
    assert bot.requests == []  # each pin's hash is of what it shows


async def test_an_emergency_start_keeps_its_view_through_the_next_refresh_during_an_accident(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    normal = make_day()
    await store(repo, normal, make_day(group="53.1", off=range(30, 34)))
    await open_accident(repo, 1, 4)

    await notifier.emergency(on_kyiv(), NOW)

    sent = by_chat(bot)
    suspended = replace(normal, status=DayStatus.EMERGENCY)
    expected = schedule(KYIV_ON, suspended, planned_today=normal, power_line=PIN_LINE)
    assert sent[1].text == expected
    assert sent[2].text == schedule(KYIV_ON, suspended, planned_today=normal)
    assert sent[4].text.startswith(f"{PIN_LINE}\n{KYIV_ON}\n\n")
    bot.requests.clear()
    for chat_id in [1, 2, 3, 4]:
        await pinned.refresh(chat_id, NOW + timedelta(minutes=2))
    assert bot.requests == []  # the stored days did not change: the emergency view stays


async def test_a_digest_and_a_group_change_during_an_open_accident_carry_dtek_s_line(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    day = make_day()
    await pin(pinned, bot, repo, day, chats=[1, 2])
    await open_accident(repo, 1, 2)

    assert await send_digest(notifier, repo, 1) == 1
    new_group = make_day(group="53.1", off=range(30, 34))
    await store(repo, new_group)
    await repo.update_group(await address_id(repo, 2), "53.1", NOW)
    moved = await repo.get_recipient(await address_id(repo, 2))
    await notifier.group_changed(moved, "57.1", new_group, NOW)

    sent = by_chat(bot)
    assert sent[1].text == schedule(DIGEST_7, day, power_line=PIN_LINE)
    heading = texts.GROUP_CHANGED.format(old="57.1", new="53.1")
    assert sent[2].text.startswith(f"{PIN_LINE}\n{heading}\n\n")
    bot.requests.clear()
    for chat_id in (1, 2):
        await pinned.refresh(chat_id, NOW + timedelta(minutes=2))
    assert bot.requests == []


# --- A channel-announced emergency in the DTEK notices and the pins (release gate S1, S5) --
# DTEK's channel may announce emergency shutdowns before YASNO reports them; `Engine.poll_tg`
# stores the emergency state before the notifier tells its start. While it is in force for an
# address (all Kyiv, its bank, or either bank while its bank is unknown), a closing never says
# that power should be back by the plan, and the pins keep the emergency view.


async def channel_emergency(repo: Repo, scope: Scope = Scope.KYIV) -> None:
    """The emergency state `Engine.poll_tg` stores for a start the channel announced."""
    record = EmergencyRecord(scope.value, True, "on", STARTED, None, "dtek_ua/4601")
    await repo.set_emergency_state(record)


def closed_text(t: Texts, key: str) -> str:
    what = t.DTEK_CLOSED_WHAT["accident"].format(start="10:47")
    return t.DTEK_CLOSED[key].format(what=what, until="", eta="")


async def test_a_closing_during_a_channel_emergency_never_says_power_by_the_plan(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """The plan says on all day, but the left bank's emergency suspends it there: the left
    bank's address and the one of unknown bank (told the start with a condition) get the
    emergency closing, the right bank's the plan's."""
    await store(repo, make_day(off=()))
    await channel_emergency(repo, Scope.LEFT)
    ids = await ids_of(repo, [1, 2, 3])
    closed = queued(Change.CLOSED, ACCIDENT_REC, ids, held=open_with(ACCIDENT_REC))

    await notifier.dtek_changes([closed], kyiv_at(12))

    assert texts_of(bot) == [
        (1, closed_text(RU, "emergency")),
        (2, closed_text(RU, "on")),
        (3, closed_text(RU, "emergency")),
    ]


async def test_an_emergency_start_keeps_its_view_through_a_dtek_edit_of_the_pin(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    """Release gate S5: with the emergency state stored, as the jobs do, DTEK's line coming
    to the pin edits it under the emergency view, and the hashes agree throughout."""
    normal = make_day()
    await store(repo, normal)
    await channel_emergency(repo)
    await notifier.emergency(on_kyiv(), NOW)
    bot.requests.clear()
    later = NOW + timedelta(minutes=2)
    await pinned.refresh(1, later)
    assert bot.requests == []  # pinned as the view refresh shows

    await open_accident(repo, 1)
    await pinned.refresh(1, later)

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    suspended = replace(normal, status=DayStatus.EMERGENCY)
    expected = schedule(KYIV_ON, suspended, later, planned_today=normal, power_line=PIN_LINE)
    assert edit.text == expected
    bot.requests.clear()
    await pinned.refresh(1, later)
    assert bot.requests == []


async def test_a_schedule_notice_during_a_channel_emergency_shows_and_pins_its_view(
    bot, notifier: Notifier, pinned: PinnedManager, repo: Repo
) -> None:
    old, new = make_day(), make_day(off=[*range(18, 25), *range(32, 36)])
    await store(repo, old)
    await channel_emergency(repo)
    for chat_id in GROUP_57:
        await pinned.refresh(chat_id, NOW)
    bot.requests.clear()
    await store(repo, new)

    await notifier.schedule_changed(old, new, NOW)

    suspended = replace(new, status=DayStatus.EMERGENCY)
    assert by_chat(bot)[1].text == schedule(texts.TODAY_CHANGED, suspended, planned_today=new)
    bot.requests.clear()
    for chat_id in GROUP_57:
        await pinned.refresh(chat_id, NOW + timedelta(minutes=2))
    assert bot.requests == []  # each pin's hash is of what it shows


# --- DTEK notice keys: replays of the release gate (2026-10-24) -----------------------------
# Each step reads the house through the real tracker (`HouseBook`) and queues its changes as
# the poller does, then hands them to the notifier. A notice about a record in another's
# place (a replacement, or after a stabilization record) is keyed by the pair, so a record
# that comes back after a scheduled outage is told; a closing that forgets the return's key
# names no end, so each closing and each return is told; and a flip-flop between the same two
# records is told once each way.

REPLAY_A = DtekRecord(kyiv_at(10, 47), kyiv_at(14, 51), "2", OutageClass.ACCIDENT)
REPLAY_A_19 = replace(REPLAY_A, end_est=kyiv_at(19))
REPLAY_A_18 = replace(REPLAY_A, end_est=kyiv_at(18))
REPLAY_S = DtekRecord(kyiv_at(15), kyiv_at(17, 30), "2", OutageClass.STABILIZATION)
A_OPENED = "🔴 <b>Авария по вашему адресу</b> (ДТЭК): света нет с 10:47, ориентировочно до 14:51."
A_19_OPENED = A_OPENED.replace("14:51", "19:00")
A_SCHEDULED = (
    "⚫ <b>ДТЭК закрыл аварию (была с 10:47)</b>; сейчас отключение по графику, ориентировочно "
    "до 17:30."
)
A_BACK = (
    "🔴 <b>ДТЭК снова показывает аварию по вашему адресу</b>: света нет, ориентировочно до 14:51."
)
A_MOVED_18 = (
    "🔁 <b>ДТЭК перенёс время включения</b>: света нет, ориентировочно до 18:00 (было до 14:51)."
)


class ReplayHouse:
    """One house of chat 1's address as the poller tracks it: `read` observes one answer
    (None: no record) and returns the changes the poller queues, as `_observe` does."""

    def __init__(self, ids: Iterable[int]) -> None:
        self.ids = tuple(ids)
        self.book: HouseBook[str] = HouseBook()

    def read(self, record: DtekRecord | None, now: datetime, stamp: str) -> list[DtekChange]:
        before = self.book.states.get("house", HouseState())
        seen = HouseRead() if record is None else HouseRead(("57.1",), record, entries=1)
        transitions = self.book.observe("house", seen, now, stamp)
        pair = {t.change for t in transitions} >= {Change.CLOSED, Change.OPEN}
        return [
            DtekChange(self.ids, t, pair and t.change in (Change.CLOSED, Change.OPEN), before)
            for t in transitions
        ]


type ReplayStep = tuple[DtekRecord | None, datetime, str]


async def replay(
    bot, notifier: Notifier, repo: Repo, steps: Iterable[ReplayStep]
) -> list[list[str]]:
    """What chat 1 is told at each step, the plan on all day."""
    await store(repo, make_day(off=()))
    house = ReplayHouse(await ids_of(repo, [1]))
    told: list[list[str]] = []
    for record, now, stamp in steps:
        before = len(notifications(bot))
        assert await notifier.dtek_changes(house.read(record, now, stamp), now) == []
        told.append([m.text for m in notifications(bot)[before:]])
    return told


async def test_an_accident_back_after_a_scheduled_outage_in_its_place_is_told(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """Release gate S1: the accident gives way to a stabilization record, then comes back
    (its start again) in its place, then is closed."""
    told = await replay(
        bot,
        notifier,
        repo,
        [
            (REPLAY_A, kyiv_at(10, 50), "s1"),
            (REPLAY_S, kyiv_at(15, 5), "s2"),  # replaces the accident
            (REPLAY_A_19, kyiv_at(17, 35), "s3"),  # the 10:47 accident again, in its place
            (None, kyiv_at(19, 5), "s4"),  # gone at its ETA: expired
            (None, kyiv_at(19, 20), "s5"),
            (None, kyiv_at(19, 35), "s6"),  # the second new stamp: closed
        ],
    )

    assert told == [[A_OPENED], [A_SCHEDULED], [A_19_OPENED], [], [], [CLOSED_RU]]


async def test_an_accident_reclassed_as_a_scheduled_outage_and_back_is_told(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """Release gate S1b: the same record (its start) turns into a stabilization one and back,
    then DTEK closes it."""
    reclassed = replace(REPLAY_A, outage_class=OutageClass.STABILIZATION)
    scheduled = A_SCHEDULED.replace("17:30", "14:51")

    told = await replay(
        bot,
        notifier,
        repo,
        [
            (REPLAY_A, kyiv_at(10, 50), "s1"),
            (reclassed, kyiv_at(11, 5), "s2"),
            (REPLAY_A, kyiv_at(11, 20), "s3"),
            (None, kyiv_at(12), "s4"),  # gone well before its ETA: closed
        ],
    )

    assert told == [[A_OPENED], [scheduled], [A_OPENED], [CLOSED_RU]]


async def test_an_accident_closed_then_back_in_a_scheduled_outages_place_is_told(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """Release gate S2: closed, a stabilization record opens (told nothing), the closed
    accident comes back in its place, and is closed again."""
    told = await replay(
        bot,
        notifier,
        repo,
        [
            (REPLAY_A, kyiv_at(10, 50), "s1"),
            (None, kyiv_at(12), "s2"),  # closed
            (REPLAY_S, kyiv_at(15, 5), "s3"),
            (REPLAY_A_19, kyiv_at(17, 35), "s4"),  # back in the stabilization record's place
            (None, kyiv_at(17, 50), "s5"),  # gone well before its ETA: closed again
        ],
    )

    assert told == [[A_OPENED], [CLOSED_RU], [], [A_19_OPENED], [CLOSED_RU]]


async def test_an_expired_accident_replaced_by_a_scheduled_outage_and_back_is_told(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """Release gate S3."""
    told = await replay(
        bot,
        notifier,
        repo,
        [
            (REPLAY_A, kyiv_at(10, 50), "s1"),
            (None, kyiv_at(14, 55), "s1"),  # gone at its ETA: expired
            (REPLAY_S, kyiv_at(15, 5), "s1"),  # the same stamp: replaces the expired one
            (REPLAY_A_19, kyiv_at(17, 35), "s2"),  # the accident again, with a new ETA
        ],
    )

    assert told == [[A_OPENED], [], [A_SCHEDULED], [A_19_OPENED]]


async def test_a_flip_flop_between_two_records_is_told_once_each_way(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """An accident and a stabilization record replacing each other again and again: each
    pair is told once, however often DTEK flips."""
    steps: list[ReplayStep] = [(REPLAY_A, kyiv_at(10, 50), "s0")]
    for n in range(6):
        record = REPLAY_S if n % 2 == 0 else REPLAY_A
        steps.append((record, kyiv_at(15, 5) + n * timedelta(minutes=15), f"s{n + 1}"))

    told = await replay(bot, notifier, repo, steps)

    assert told == [[A_OPENED], [A_SCHEDULED], [A_OPENED], [], [], [], []]
    assert sum(len(texts) for texts in told) == 3


async def test_a_return_after_a_second_closing_with_the_first_end_is_told(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """Release gate S5: closed, back, its ETA moved, closed, back with its first end: the
    return forgets no closing of another end, so each closing and each return is told."""
    told = await replay(
        bot,
        notifier,
        repo,
        [
            (REPLAY_A, kyiv_at(10, 50), "s1"),
            (None, kyiv_at(12), "s2"),  # closed
            (REPLAY_A, kyiv_at(12, 15), "s3"),  # back (14:51)
            (REPLAY_A_18, kyiv_at(12, 30), "s4"),  # its ETA moved to 18:00
            (None, kyiv_at(13), "s5"),  # closed
            (REPLAY_A, kyiv_at(13, 15), "s6"),  # back with 14:51 again
        ],
    )

    assert told == [
        [A_OPENED],
        [CLOSED_RU],
        [A_BACK],
        [A_MOVED_18],
        [CLOSED_RU],
        [A_BACK],
    ]


async def test_an_accident_back_after_the_record_in_its_place_was_closed_is_told(
    bot, notifier: Notifier, repo: Repo
) -> None:
    """The accident is replaced by another record, DTEK closes that one («power should be
    there»), then lists the first accident again: told again, keyed by the pair."""
    emergency = DtekRecord(kyiv_at(11, 36), kyiv_at(15, 47), "2", OutageClass.EMERGENCY_CITY)

    told = await replay(
        bot,
        notifier,
        repo,
        [
            (REPLAY_A, kyiv_at(10, 50), "s1"),
            (emergency, kyiv_at(11, 40), "s2"),  # replaces the accident: a new cause
            (None, kyiv_at(12), "s3"),  # gone well before its ETA: closed
            (REPLAY_A, kyiv_at(12, 15), "s4"),  # the 10:47 accident listed again
        ],
    )

    assert [len(texts) for texts in told] == [1, 1, 1, 1]
    assert told[0] == [A_OPENED]
    assert told[2][0].startswith("🟢 ")
    assert told[3] == [A_OPENED]
