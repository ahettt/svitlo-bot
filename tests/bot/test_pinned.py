"""PinnedManager: the latest schedule message pinned silently, kept current by silent
edits and moved to the new day by an edit; and the days a schedule message shows."""

import asyncio
import hashlib
import logging
import sqlite3
from collections.abc import AsyncIterator, Iterable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import (
    DeleteMessage,
    EditMessageText,
    PinChatMessage,
    SendMessage,
    UnpinChatMessage,
)

import svitlo.bot.pinned as pinned_module
from svitlo.bot.pinned import (
    PinKind,
    PinnedManager,
    ShownDays,
    address_tag,
    as_emergency,
    emergency_covers,
    shown_days,
    under_emergency,
)
from svitlo.bot.power import STALE_AFTER, PowerKind, pin_line, power_status
from svitlo.bot.render import (
    RenderStyle,
    address_name_html,
    render_day_body,
    render_schedule_body,
    render_schedule_message,
)
from svitlo.bot.texts import RU, UK, Texts, tx
from svitlo.bot.texts import RU as texts
from svitlo.emergency.dtek_house import DtekRecord, HouseState, OutageClass, Phase
from svitlo.lang import LANGS, Lang
from svitlo.schedule.model import DayStatus, ScheduleDay, SlotState, day_hash
from svitlo.storage.db import MIGRATIONS, Database
from svitlo.storage.repo import (
    Address,
    Bank,
    DtekMatch,
    DtekStatus,
    EmergencyRecord,
    Location,
    PinRecord,
    Repo,
)
from svitlo.timeutil import KYIV, SLOTS_PER_DAY

CHAT = 555
DAY = date(2026, 10, 13)
NEXT_DAY = date(2026, 10, 14)
NOW = datetime(2026, 10, 13, 8, 0, tzinfo=KYIV)
MIDNIGHT = datetime(2026, 10, 14, 0, 0, 30, tzinfo=KYIV)
STREET = "вул. Пчілки Олени"
LABEL = f"{STREET}, 1"
NEUTRAL = texts.PIN_HEADING_NEUTRAL
RU_STYLE = RenderStyle(lang="ru")
UK_STYLE = RenderStyle(lang="uk")
OTHER = 556  # a second chat at the same address
HOME = 1  # CHAT's address: the first one the fixture stores (ids start at 1)


def make_day(
    day: date = DAY,
    off: Iterable[int] = range(18, 25),  # 09:00-12:30
    status: DayStatus = DayStatus.SCHEDULE_APPLIES,
) -> ScheduleDay:
    off = set(off)
    slots = tuple(SlotState.OFF if i in off else SlotState.ON for i in range(SLOTS_PER_DAY))
    return ScheduleDay("57.1", day, status, slots, "yasno")


def unknown_day(status: DayStatus, day: date = DAY) -> ScheduleDay:
    """A day without slots, as YASNO sends emergency shutdowns and unpublished days."""
    return ScheduleDay("57.1", day, status, (SlotState.UNKNOWN,) * SLOTS_PER_DAY, "yasno")


def shown(
    today: ScheduleDay,
    tomorrow: ScheduleDay | None = None,
    *,
    heading: str | None = None,
    now: datetime = NOW,
    lang: Lang = "ru",
    address_label: str = LABEL,
    tag: str | None = None,
    power_line: str | None = None,
    **planned: Any,
) -> str:
    """A schedule message in the default look of `lang`, under `heading` (default: the
    neutral heading of `lang`), DTEK's `power_line` and, with 2 or more addresses, the
    address's `tag`."""
    return render_schedule_message(
        heading or tx(lang).PIN_HEADING_NEUTRAL,
        address_label,
        today,
        tomorrow,
        now,
        style=RenderStyle(lang=lang),
        tag=tag,
        power_line=power_line,
        **planned,
    )


async def add_user(repo: Repo, chat_id: int, language: Lang | None = "ru") -> Address:
    """Register the chat with one address (house 1, the default name)."""
    await repo.add_user(chat_id, NOW, language=language)
    address = await repo.add_address(chat_id, Location(STREET, "1", 450, "57.1", "right", NOW))
    assert address is not None
    return address


async def primary_of(repo: Repo, chat_id: int = CHAT) -> Address:
    primary, *_ = await repo.addresses_of(chat_id)
    return primary


async def pin_of(repo: Repo, chat_id: int = CHAT) -> PinRecord | None:
    """The pin of the chat's primary address."""
    return await repo.get_pin((await primary_of(repo, chat_id)).id)


async def seed_pin(repo: Repo, message_id: int, content_hash: str, heading: str = "") -> PinRecord:
    """A pin of CHAT's address as an earlier message left it."""
    record = PinRecord(HOME, CHAT, message_id, DAY, content_hash, heading)
    assert await repo.save_pin(record)
    return record


async def store(repo: Repo, *days: ScheduleDay, at: datetime = NOW) -> None:
    for day in days:
        await repo.upsert_schedule_day(day, at)


def bad_request(bot, method: type, description: str) -> None:
    bot.add_result_for(method, ok=False, error_code=400, description=f"Bad Request: {description}")


BAD_GATEWAY = (  # longer than what is logged of an error
    "<html><head><title>502 Bad Gateway</title></head><body>"
    + "<center><h1>502 Bad Gateway</h1></center>" * 10
    + "</body></html>"
)


class _BadGateway(BaseRequestMiddleware):
    """Telegram's edge answers the first `method` request with an HTML page: aiogram's
    `check_response` raises ClientDecodeError, which is not a TelegramAPIError. The
    request is recorded like any other."""

    def __init__(self, method: type) -> None:
        self.method, self.done = method, False

    async def __call__(self, make_request: Any, bot: Any, method: Any) -> Any:
        if self.done or not isinstance(method, self.method):
            return await make_request(bot, method)
        self.done = True
        bot.session.requests.append(method)
        return bot.session.check_response(
            bot=bot, method=method, status_code=502, content=BAD_GATEWAY
        )


def bad_gateway(bot, method: type) -> None:
    """The first `method` request gets an HTML 502 page instead of JSON."""
    bot.session.middleware(_BadGateway(method))


@pytest.fixture
async def repo(tmp_path: Path) -> AsyncIterator[Repo]:
    async with Database(tmp_path / "svitlo.db") as db:
        repo = Repo(db)
        assert (await add_user(repo, CHAT)).id == HOME
        yield repo


@pytest.fixture
def manager(bot, repo: Repo) -> PinnedManager:
    return PinnedManager(bot, repo)


@pytest.fixture(autouse=True)
def pins_and_messages_are_silent(bot):
    yield
    assert all(pin.disable_notification is True for pin in bot.requests_of(PinChatMessage))
    assert all(send.disable_notification is True for send in bot.requests_of(SendMessage))


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr(pinned_module, "sleep", fake_sleep)
    return calls


# --- adopt: the latest schedule message is pinned ------------------------------


async def test_adopt_pins_silently_and_unpins_the_previous_message(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    await seed_pin(repo, 40, "old")

    assert (
        await manager.adopt(CHAT, 41, texts.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=HOME)
        is True
    )

    assert bot.calls == [PinChatMessage, UnpinChatMessage]
    pin, unpin = bot.requests
    assert (pin.chat_id, pin.message_id) == (CHAT, 41)
    assert (unpin.chat_id, unpin.message_id) == (CHAT, 40)
    record = await pin_of(repo)
    assert record is not None
    assert (record.message_id, record.day) == (41, DAY)
    assert (record.heading, record.kind) == (texts.TODAY_CHANGED, PinKind.TODAY)


async def test_the_first_adopted_message_is_only_pinned(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    assert await manager.adopt(CHAT, 41, None, PinKind.REFRESH, NOW, address_id=HOME) is True

    assert bot.calls == [PinChatMessage]
    record = await pin_of(repo)
    assert record is not None
    assert (record.message_id, record.heading, record.kind) == (41, "", PinKind.REFRESH)


async def test_adopt_with_the_pin_turned_off_does_nothing(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await repo.set_address_pin(CHAT, HOME, False)

    assert await manager.adopt(CHAT, 41, None, PinKind.REFRESH, NOW, address_id=HOME) is False

    assert bot.calls == []
    assert await pin_of(repo) is None


async def test_adopt_never_pins_a_message_older_than_the_pinned_one(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    pinned = await seed_pin(repo, 50, "h")

    assert (
        await manager.adopt(CHAT, 49, texts.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=HOME)
        is False
    )

    assert bot.calls == []
    assert await pin_of(repo) == pinned


async def test_a_failed_pin_keeps_the_previous_message_pinned(
    bot, repo: Repo, manager: PinnedManager, caplog: pytest.LogCaptureFixture
) -> None:
    old = await seed_pin(repo, 40, "old")
    bad_request(bot, PinChatMessage, "message to pin not found")

    assert await manager.adopt(CHAT, 41, None, PinKind.REFRESH, NOW, address_id=HOME) is False

    assert bot.calls == [PinChatMessage]
    assert await pin_of(repo) == old  # refresh keeps that one up to date
    assert "not pinned" in caplog.text


async def test_adopt_ignores_a_failed_unpin(bot, repo: Repo, manager: PinnedManager) -> None:
    await seed_pin(repo, 40, "old")
    bad_request(bot, UnpinChatMessage, "message to unpin not found")

    assert await manager.adopt(CHAT, 41, None, PinKind.REFRESH, NOW, address_id=HOME) is True

    assert (await pin_of(repo)).message_id == 41


async def test_a_non_json_answer_to_the_pin_keeps_the_previous_message_pinned(
    bot, repo: Repo, manager: PinnedManager, caplog: pytest.LogCaptureFixture
) -> None:
    old = await seed_pin(repo, 40, "old")
    bad_gateway(bot, PinChatMessage)

    assert await manager.adopt(CHAT, 41, None, PinKind.REFRESH, NOW, address_id=HOME) is False

    assert bot.calls == [PinChatMessage]
    assert await pin_of(repo) == old
    assert f"Message 41 in chat {CHAT} not pinned" in caplog.text
    assert "</html>" not in caplog.text  # only the start of the page is logged


async def test_adopt_ignores_a_non_json_answer_to_the_unpin(
    bot, repo: Repo, manager: PinnedManager, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.bot.pinned")
    await seed_pin(repo, 40, "old")
    bad_gateway(bot, UnpinChatMessage)

    assert await manager.adopt(CHAT, 41, None, PinKind.REFRESH, NOW, address_id=HOME) is True

    assert bot.calls == [PinChatMessage, UnpinChatMessage]
    assert (await pin_of(repo)).message_id == 41
    assert f"Could not unpin message 40 in chat {CHAT}" in caplog.text
    assert "</html>" not in caplog.text


async def test_a_chat_without_an_address_is_skipped(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await repo.add_user(1, NOW, language="ru")

    assert await manager.adopt(1, 41, None, PinKind.REFRESH, NOW, address_id=HOME) is False
    await manager.refresh(1, NOW)

    assert bot.calls == []


# --- refresh: silent edits in the background --------------------------------------


async def test_an_adopted_message_is_edited_only_when_its_content_changes(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    await manager.adopt(CHAT, 41, texts.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=HOME)
    bot.requests.clear()

    await manager.refresh(CHAT, NOW + timedelta(minutes=5))  # only the footer would differ
    assert bot.calls == []

    changed = make_day(off=range(30, 34))
    await store(repo, changed)
    later = NOW + timedelta(minutes=10)
    await manager.refresh(CHAT, later)

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert (edit.chat_id, edit.message_id) == (CHAT, 41)
    assert edit.text == shown(changed, heading=texts.TODAY_CHANGED, now=later)  # same heading
    assert edit.parse_mode == "HTML"
    bot.requests.clear()
    await manager.refresh(CHAT, later)  # the new hash is stored
    assert bot.calls == []


async def test_a_message_adopted_without_a_heading_is_edited_under_the_neutral_one(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    await manager.adopt(CHAT, 41, None, PinKind.REFRESH, NOW, address_id=HOME)
    changed = make_day(off=range(30, 34))
    await store(repo, changed)
    bot.requests.clear()

    await manager.refresh(CHAT, NOW)

    (edit,) = bot.requests
    assert edit.text == shown(changed)
    assert edit.text.startswith(NEUTRAL)


async def test_a_range_ending_does_not_edit(bot, repo: Repo, manager: PinnedManager) -> None:
    await store(repo, make_day())  # 09:00-12:30 still ahead
    await manager.refresh(CHAT, NOW)
    bot.requests.clear()

    await manager.refresh(CHAT, NOW.replace(hour=13))

    assert bot.calls == []


async def test_with_nothing_pinned_one_neutral_message_is_sent_silently_and_pinned(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today, tomorrow = make_day(), make_day(NEXT_DAY, off=range(4))
    await store(repo, today, tomorrow)

    await manager.refresh(CHAT, NOW)

    assert bot.calls == [SendMessage, PinChatMessage]
    send, pin = bot.requests
    assert send.chat_id == CHAT
    assert send.text == shown(today, tomorrow)
    assert send.parse_mode == "HTML"
    record = await pin_of(repo)
    assert record is not None
    assert (record.message_id, record.day) == (pin.message_id, DAY)
    assert (record.heading, record.kind) == ("", PinKind.SCHEDULE)
    bot.requests.clear()
    await manager.refresh(CHAT, NOW + timedelta(minutes=2))
    assert bot.calls == []


async def test_nothing_is_pinned_while_the_pin_is_off(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    await repo.set_address_pin(CHAT, HOME, False)

    await manager.refresh(CHAT, NOW)

    assert bot.calls == []
    assert await pin_of(repo) is None


async def test_a_record_left_while_the_pin_is_off_is_dropped(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await seed_pin(repo, 40, "h")
    await repo.set_address_pin(CHAT, HOME, False)

    await manager.refresh(CHAT, NOW)

    (unpin,) = bot.requests
    assert isinstance(unpin, UnpinChatMessage)
    assert unpin.message_id == 40
    assert await pin_of(repo) is None


async def test_midnight_edits_the_message_in_place_under_the_neutral_heading(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today, tomorrow = make_day(), make_day(NEXT_DAY, off=range(36, 40))
    await store(repo, today, tomorrow)
    await manager.adopt(CHAT, 41, texts.TOMORROW_PUBLISHED, PinKind.TOMORROW, NOW, address_id=HOME)
    bot.requests.clear()

    await manager.refresh(CHAT, MIDNIGHT)

    assert bot.calls == [EditMessageText]  # no new message at midnight
    (edit,) = bot.requests
    assert edit.message_id == 41
    assert edit.text == shown(tomorrow, now=MIDNIGHT)  # yesterday's tomorrow is today now
    assert "Сегодня, 14 октября" in edit.text
    record = await pin_of(repo)
    assert (record.message_id, record.day, record.heading) == (41, NEXT_DAY, "")
    bot.requests.clear()
    await manager.refresh(CHAT, MIDNIGHT + timedelta(minutes=2))
    assert bot.calls == []


async def test_a_late_job_never_moves_the_message_back_a_day(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day(), make_day(NEXT_DAY))
    await manager.refresh(CHAT, MIDNIGHT)
    record = await pin_of(repo)
    bot.requests.clear()

    await manager.refresh(CHAT, NOW)  # a job that read the clock before midnight

    assert bot.calls == []
    assert await pin_of(repo) == record


async def test_a_deleted_message_is_sent_again_silently_and_pinned(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    await manager.adopt(CHAT, 41, texts.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=HOME)
    changed = make_day(off=range(30, 34))
    await store(repo, changed)
    bot.requests.clear()
    bad_request(bot, EditMessageText, "message to edit not found")

    await manager.refresh(CHAT, NOW)

    assert bot.calls == [EditMessageText, SendMessage, PinChatMessage]
    _, send, pin = bot.requests
    assert send.text == shown(changed)  # a neutral message, not the notice again
    record = await pin_of(repo)
    assert (record.message_id, record.heading, record.kind) == (pin.message_id, "", "schedule")
    assert record.message_id != 41


async def test_message_not_modified_is_ignored(bot, repo: Repo, manager: PinnedManager) -> None:
    await store(repo, make_day())
    await manager.refresh(CHAT, NOW)
    old = await pin_of(repo)
    await store(repo, make_day(off=range(30, 34)))
    bot.requests.clear()
    bad_request(
        bot,
        EditMessageText,
        "message is not modified: specified new message content and reply markup are exactly "
        "the same as a current content and reply markup of the message",
    )

    await manager.refresh(CHAT, NOW)

    assert bot.calls == [EditMessageText]
    record = await pin_of(repo)
    assert record.message_id == old.message_id
    assert record.content_hash != old.content_hash


async def test_an_unexpected_edit_error_propagates(bot, repo: Repo, manager: PinnedManager) -> None:
    await store(repo, make_day())
    await manager.refresh(CHAT, NOW)
    old = await pin_of(repo)
    await store(repo, make_day(off=range(30, 34)))
    bad_request(bot, EditMessageText, "chat not found")

    with pytest.raises(TelegramBadRequest):
        await manager.refresh(CHAT, NOW)

    assert await pin_of(repo) == old  # unchanged, so the next call retries the edit


async def test_flood_control_is_retried(
    bot, repo: Repo, manager: PinnedManager, sleeps: list[float]
) -> None:
    bot.add_result_for(
        SendMessage,
        ok=False,
        error_code=429,
        description="Too Many Requests: retry after 3",
        retry_after=3,
    )

    await manager.refresh(CHAT, NOW)

    assert sleeps == [3]
    assert bot.calls == [SendMessage, SendMessage, PinChatMessage]
    assert await pin_of(repo) is not None


async def test_flood_control_gives_up_after_max_attempts(
    bot, repo: Repo, manager: PinnedManager, sleeps: list[float]
) -> None:
    for _ in range(pinned_module.MAX_ATTEMPTS):
        bot.add_result_for(
            SendMessage,
            ok=False,
            error_code=429,
            description="Too Many Requests: retry after 1",
            retry_after=1,
        )

    with pytest.raises(TelegramRetryAfter):
        await manager.refresh(CHAT, NOW)

    assert bot.calls == [SendMessage] * pinned_module.MAX_ATTEMPTS
    assert len(sleeps) == pinned_module.MAX_ATTEMPTS - 1
    assert await pin_of(repo) is None


async def test_concurrent_calls_send_one_message(bot, manager: PinnedManager) -> None:
    await asyncio.gather(manager.refresh(CHAT, NOW), manager.refresh(CHAT, NOW))

    assert bot.calls == [SendMessage, PinChatMessage]


# --- what the pinned message shows ------------------------------------------------


async def test_an_emergency_day_shows_its_planned_schedule_once_known(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    emergency = unknown_day(DayStatus.EMERGENCY)
    await store(repo, emergency)
    await manager.refresh(CHAT, NOW)
    (send,) = bot.requests_of(SendMessage)
    assert texts.STATUS_EMERGENCY in send.text
    assert texts.PLANNED_HEADING not in send.text  # no planned copy yet
    bot.requests.clear()

    plan = make_day()
    await repo.upsert_planned_day(plan, "mirror", NOW)
    later = NOW + timedelta(minutes=5)
    await manager.refresh(CHAT, later)

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert edit.text == shown(emergency, now=later, planned_today=plan)
    assert f"{texts.STATUS_EMERGENCY}\n\n{texts.PLANNED_HEADING}\n" in edit.text
    assert "❌ 09:00–12:30" in edit.text


async def test_published_tomorrow_follows_today(bot, repo: Repo, manager: PinnedManager) -> None:
    today = make_day()
    await store(repo, today, unknown_day(DayStatus.WAITING, NEXT_DAY))
    await manager.refresh(CHAT, NOW)
    assert "Завтра" not in bot.requests_of(SendMessage)[0].text
    bot.requests.clear()

    tomorrow = make_day(NEXT_DAY, off=range(4))
    await store(repo, tomorrow)
    await manager.refresh(CHAT, NOW)

    (edit,) = bot.requests
    assert edit.text == shown(today, tomorrow)
    assert edit.text.index("Сегодня, 13 октября") < edit.text.index("Завтра, 14 октября")


# The changed day first: a tomorrow notice shows tomorrow above today, and so does its pin
# for the rest of that day; every other pin shows today first.

DAY_AFTER = date(2026, 10, 15)


def tomorrow_is_first(text: str, today: str = "13", tomorrow: str = "14") -> bool:
    return text.index(f"Завтра, {tomorrow} октября") < text.index(f"Сегодня, {today} октября")


async def test_a_tomorrow_notice_pin_keeps_tomorrow_first_through_the_day(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today, tomorrow = make_day(), make_day(NEXT_DAY, off=range(36, 40))
    await store(repo, today, tomorrow)
    heading = texts.TOMORROW_PUBLISHED
    await manager.adopt(CHAT, 41, heading, PinKind.TOMORROW, NOW, address_id=HOME)
    bot.requests.clear()

    await manager.refresh(CHAT, NOW + timedelta(minutes=5))  # the hash is what was sent
    assert bot.calls == []

    past = make_day(off=[4, 5, *range(18, 25)])  # 02:00-03:00 added: past hours only
    await store(repo, past)
    later = NOW + timedelta(minutes=10)
    await manager.refresh(CHAT, later)

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert edit.message_id == 41
    assert edit.text == shown(past, tomorrow, heading=heading, now=later, tomorrow_first=True)
    assert tomorrow_is_first(edit.text)
    assert edit.text.count(LABEL) == 1
    assert edit.text.index(LABEL) < edit.text.index("Сегодня, 13 октября")
    record = await pin_of(repo)
    assert (record.kind, record.day, record.heading) == (PinKind.TOMORROW, DAY, heading)
    bot.requests.clear()
    await manager.refresh(CHAT, later + timedelta(minutes=2))
    assert bot.calls == []


async def test_after_midnight_a_tomorrow_notice_pin_shows_today_first_for_good(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today, tomorrow = make_day(), make_day(NEXT_DAY, off=range(36, 40))
    await store(repo, today, tomorrow)
    await manager.adopt(CHAT, 41, texts.TOMORROW_PUBLISHED, PinKind.TOMORROW, NOW, address_id=HOME)
    day_after = make_day(DAY_AFTER, off=range(4))  # the new day's tomorrow is out already
    await store(repo, day_after, at=MIDNIGHT)
    bot.requests.clear()

    await manager.refresh(CHAT, MIDNIGHT)

    (edit,) = bot.requests
    assert edit.message_id == 41
    assert edit.text == shown(tomorrow, day_after, now=MIDNIGHT)  # neutral, today first
    assert not tomorrow_is_first(edit.text, today="14", tomorrow="15")
    record = await pin_of(repo)
    assert (record.kind, record.day, record.heading) == (PinKind.SCHEDULE, NEXT_DAY, "")
    bot.requests.clear()

    await manager.refresh(CHAT, MIDNIGHT + timedelta(minutes=2))  # no flip back
    assert bot.calls == []
    changed = make_day(DAY_AFTER, off=range(8))
    await store(repo, changed, at=MIDNIGHT)
    later = MIDNIGHT + timedelta(minutes=4)
    await manager.refresh(CHAT, later)

    (edit,) = bot.requests
    assert edit.text == shown(tomorrow, changed, now=later)


@pytest.mark.parametrize("kind", [kind for kind in PinKind if kind is not PinKind.TOMORROW])
async def test_every_other_pin_keeps_today_first(
    bot, repo: Repo, manager: PinnedManager, kind: PinKind
) -> None:
    today, tomorrow = make_day(), make_day(NEXT_DAY, off=range(4))
    await store(repo, today, tomorrow)
    await manager.adopt(CHAT, 41, None, kind, NOW, address_id=HOME)
    bot.requests.clear()
    await manager.refresh(CHAT, NOW)
    assert bot.calls == []  # adopted as rendered: today first
    changed = make_day(off=range(14, 25))
    await store(repo, changed)

    await manager.refresh(CHAT, NOW)

    (edit,) = bot.requests
    assert edit.text == shown(changed, tomorrow)
    assert not tomorrow_is_first(edit.text)


async def test_a_gone_tomorrow_notice_comes_back_as_a_neutral_message_today_first(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today, tomorrow = make_day(), make_day(NEXT_DAY, off=range(4))
    await store(repo, today, tomorrow)
    await manager.adopt(CHAT, 41, texts.TOMORROW_PUBLISHED, PinKind.TOMORROW, NOW, address_id=HOME)
    changed = make_day(off=range(14, 25))
    await store(repo, changed)
    bot.requests.clear()
    bad_request(bot, EditMessageText, "message to edit not found")

    await manager.refresh(CHAT, NOW)

    assert bot.calls == [EditMessageText, SendMessage, PinChatMessage]
    edit, send, _ = bot.requests
    assert edit.text == shown(
        changed, tomorrow, heading=texts.TOMORROW_PUBLISHED, tomorrow_first=True
    )
    assert send.text == shown(changed, tomorrow)  # what the record now says: neutral
    record = await pin_of(repo)
    assert (record.kind, record.heading) == (PinKind.SCHEDULE, "")
    bot.requests.clear()
    await manager.refresh(CHAT, NOW + timedelta(minutes=2))
    assert bot.calls == []


async def test_the_message_has_the_users_look(bot, repo: Repo, manager: PinnedManager) -> None:
    await repo.update_user_settings(CHAT, mark_on="🟢", mark_off="🔴")
    await store(repo, make_day())

    await manager.refresh(CHAT, NOW)

    (send,) = bot.requests_of(SendMessage)
    assert "🔴 09:00–12:30" in send.text
    assert "🟢 12:30–24:00" in send.text


def make_v1_db(path: Path, day: ScheduleDay, pinned_hash: str) -> None:
    """A schema v1 database as v2 left it: the user, the address, today's schedule and
    the pinned message (v1 had no heading or kind)."""
    stamp = NOW.isoformat()
    slots = ",".join(s.value for s in day.slots)
    with closing(sqlite3.connect(path)) as raw:
        raw.executescript(MIGRATIONS[1])
        raw.execute("INSERT INTO users VALUES (?, ?, ?)", (CHAT, stamp, '{"language": "ru"}'))
        raw.execute(
            "INSERT INTO addresses VALUES (?, ?, '1', 450, '57.1', 'right', ?)",
            (CHAT, STREET, stamp),
        )
        raw.execute(
            "INSERT INTO schedule_days VALUES ('57.1', ?, ?, ?, ?, 'yasno', ?)",
            (day.day.isoformat(), day.status.value, slots, day_hash(day), stamp),
        )
        raw.execute(
            "INSERT INTO pinned VALUES (?, 77, ?, ?)", (CHAT, day.day.isoformat(), pinned_hash)
        )
        raw.execute("PRAGMA user_version = 1")
        raw.commit()


async def test_a_v1_pinned_message_takes_the_new_layout_on_the_first_refresh(
    bot, tmp_path: Path
) -> None:
    day = make_day()
    # What the v2 pinned message showed (in Russian, the only language then).
    plan2_body = render_day_body(day, NOW, LABEL, style=RU_STYLE)
    path = tmp_path / "v1.db"
    make_v1_db(path, day, hashlib.sha256(plan2_body.encode()).hexdigest())

    async with Database(path) as db:  # migrates to the latest schema
        repo = Repo(db)
        old = await pin_of(repo)
        assert old is not None
        assert (old.message_id, old.heading, old.kind) == (77, "", PinKind.SCHEDULE)
        assert old.lang == "ru"  # a row from before the column: rendered in Russian

        await PinnedManager(bot, repo).refresh(CHAT, NOW)

        (edit,) = bot.requests
        assert isinstance(edit, EditMessageText)
        assert edit.message_id == 77
        assert edit.text == shown(day)
        assert (await pin_of(repo)).content_hash != old.content_hash


# --- disable --------------------------------------------------------------------


async def test_disable_forgets_and_unpins_the_message(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await seed_pin(repo, 41, "h")

    await manager.disable(CHAT)

    (unpin,) = bot.requests
    assert isinstance(unpin, UnpinChatMessage)
    assert (unpin.chat_id, unpin.message_id) == (CHAT, 41)
    assert await pin_of(repo) is None
    bot.requests.clear()
    await manager.disable(CHAT)  # nothing pinned any more
    assert bot.calls == []


async def test_disable_ignores_a_failed_unpin(
    bot, repo: Repo, manager: PinnedManager, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.bot.pinned")
    await seed_pin(repo, 41, "h")
    bad_request(bot, UnpinChatMessage, "message to unpin not found")

    await manager.disable(CHAT)

    assert await pin_of(repo) is None
    assert "Could not unpin" in caplog.text


# --- shown_days -------------------------------------------------------------------


async def test_shown_days_without_stored_data(repo: Repo) -> None:
    days = await shown_days(repo, "57.1", DAY)

    assert (days.today.group_key, days.today.day, days.today.status) == (
        "57.1",
        DAY,
        DayStatus.UNKNOWN,
    )
    assert (days.tomorrow, days.planned_today, days.planned_tomorrow) == (None, None, None)
    assert days.fetched_at is None


@pytest.mark.parametrize(
    ("tomorrow", "planned", "is_shown"),
    [
        (make_day(NEXT_DAY), False, True),
        (make_day(NEXT_DAY, off=(), status=DayStatus.NO_OUTAGES), False, True),
        (unknown_day(DayStatus.WAITING, NEXT_DAY), False, False),
        (unknown_day(DayStatus.EMERGENCY, NEXT_DAY), False, False),
        (unknown_day(DayStatus.EMERGENCY, NEXT_DAY), True, True),
    ],
)
async def test_shown_days_tomorrow_once_published_or_planned(
    repo: Repo, tomorrow: ScheduleDay, planned: bool, is_shown: bool
) -> None:
    plan = make_day(NEXT_DAY, off=range(4))
    await store(repo, make_day(), tomorrow)
    if planned:
        await repo.upsert_planned_day(plan, "yasno", NOW)

    days = await shown_days(repo, "57.1", DAY)

    assert days.tomorrow == (tomorrow if is_shown else None)
    assert days.planned_tomorrow == (plan if planned else None)


async def test_shown_days_plan_only_an_emergency_day(repo: Repo) -> None:
    plan = make_day(off=range(30, 34))
    await repo.upsert_planned_day(plan, "mirror", NOW)
    await store(repo, make_day())
    assert (await shown_days(repo, "57.1", DAY)).planned_today is None  # the schedule applies

    emergency = unknown_day(DayStatus.EMERGENCY)
    fetched = NOW + timedelta(minutes=2)
    await store(repo, emergency, at=fetched)
    days = await shown_days(repo, "57.1", DAY)

    assert days.today == emergency
    assert days.planned_today is not None
    assert (days.planned_today.slots, days.planned_today.source) == (plan.slots, "mirror")
    assert days.fetched_at == fetched


async def test_days_stored_after_the_render_make_the_next_refresh_edit(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    rendered = await shown_days(repo, "57.1", DAY)  # what the sent message shows
    await store(repo, make_day(off=range(30, 34)))  # stored before the message is pinned

    await manager.adopt(
        CHAT, 41, texts.TODAY_CHANGED, PinKind.TODAY, NOW, shown=rendered, address_id=HOME
    )
    bot.requests.clear()
    await manager.refresh(CHAT, NOW)

    (edit,) = bot.requests_of(EditMessageText)
    assert edit.text.startswith(texts.TODAY_CHANGED)
    assert "❌ 15:00–17:00" in edit.text


# --- the language of the pinned message ---------------------------------------------
# A stored heading is reused only on the same day and in the language the chat has now;
# otherwise the message shows the neutral heading of that language.


def russian_hash(today: ScheduleDay, heading: str) -> str:
    """The hash a Russian pinned message under `heading` was stored with."""
    body = render_schedule_body(heading, LABEL, today, None, NOW, style=RU_STYLE)
    return hashlib.sha256(body.encode()).hexdigest()


async def test_a_russian_pin_from_before_the_language_column_stays_for_a_russian_user(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    # lang is "ru", as every row migrated to schema v4
    old = await seed_pin(repo, 41, russian_hash(today, RU.TODAY_CHANGED), RU.TODAY_CHANGED)

    await manager.refresh(CHAT, NOW)

    assert bot.calls == []  # the same Russian message: nothing to edit
    assert await pin_of(repo) == old


@pytest.mark.parametrize("language", ["uk", None], ids=["switched", "not-known-yet"])
async def test_a_heading_in_another_language_turns_neutral(
    bot, repo: Repo, manager: PinnedManager, language: Lang | None
) -> None:
    """After a switch, and on deploy day for a user not known yet (whose pin from before
    schema v4 is Russian), a Russian heading never sits over a Ukrainian body."""
    today = make_day()
    await store(repo, today)
    await seed_pin(repo, 41, russian_hash(today, RU.TODAY_CHANGED), RU.TODAY_CHANGED)
    await repo.update_user_settings(CHAT, language=language)

    await manager.refresh(CHAT, NOW)

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert (edit.chat_id, edit.message_id) == (CHAT, 41)
    assert edit.text.startswith(UK.PIN_HEADING_NEUTRAL + "\n\n")
    assert edit.text.endswith("\n\n" + UK.UPDATED_AT.format(time="08:00"))
    assert edit.text == shown(today, lang="uk")
    record = await pin_of(repo)
    assert (record.message_id, record.heading, record.lang) == (41, "", "uk")
    assert record.kind == PinKind.SCHEDULE
    bot.requests.clear()
    await manager.refresh(CHAT, NOW + timedelta(minutes=2))  # the uk hash is stored
    assert bot.calls == []


@pytest.mark.parametrize("lang", LANGS)
async def test_a_heading_in_the_chats_language_is_kept_all_day(
    bot, repo: Repo, manager: PinnedManager, lang: Lang
) -> None:
    t = tx(lang)
    await repo.update_user_settings(CHAT, language=lang)
    await store(repo, make_day())
    await manager.adopt(CHAT, 41, t.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=HOME)
    changed = make_day(off=range(30, 34))
    await store(repo, changed)
    bot.requests.clear()

    await manager.refresh(CHAT, NOW)

    (edit,) = bot.requests
    assert edit.text == shown(changed, heading=t.TODAY_CHANGED, lang=lang)
    record = await pin_of(repo)
    assert (record.heading, record.lang, record.kind) == (t.TODAY_CHANGED, lang, PinKind.TODAY)


async def test_adopt_stores_the_language_the_message_is_in(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    unknown = 557
    other = await add_user(repo, OTHER, language="uk")
    unknown_address = await add_user(repo, unknown, language=None)
    await store(repo, make_day())

    assert await manager.adopt(CHAT, 41, RU.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=HOME)
    assert await manager.adopt(OTHER, 42, UK.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=other.id)
    assert await manager.adopt(
        unknown, 43, None, PinKind.REFRESH, NOW, address_id=unknown_address.id
    )

    records = [await pin_of(repo, chat) for chat in (CHAT, OTHER, unknown)]
    assert [record.lang for record in records] == ["ru", "uk", "uk"]
    bot.requests.clear()
    for chat in (CHAT, OTHER, unknown):  # each hash is of the body in the chat's language
        await manager.refresh(chat, NOW)
    assert bot.calls == []


async def test_a_switch_redraws_the_pinned_message_in_the_new_language(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    await manager.adopt(CHAT, 41, RU.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=HOME)
    await repo.update_user_settings(CHAT, language="uk")
    bot.requests.clear()
    later = NOW + timedelta(minutes=1)

    await manager.refresh(CHAT, later)

    (edit,) = bot.requests
    assert edit.text == render_schedule_message(
        UK.PIN_HEADING_NEUTRAL, LABEL, today, None, later, style=UK_STYLE
    )
    record = await pin_of(repo)
    assert (record.message_id, record.heading, record.lang) == (41, "", "uk")

    await repo.update_user_settings(CHAT, language="ru")  # and back
    bot.requests.clear()
    await manager.refresh(CHAT, later)

    (edit,) = bot.requests
    assert edit.text == shown(today, now=later)  # the Russian neutral heading
    assert (await pin_of(repo)).lang == "ru"


async def test_a_switch_between_the_render_and_adopt_is_redrawn_by_the_next_refresh(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    """The caller rendered the message in Russian, and the chat switched to Ukrainian
    before `adopt` read its settings. The record keeps what was sent, so the next refresh
    sees the other language and redraws: never a Russian heading recorded as Ukrainian."""
    today = make_day()
    await store(repo, today)
    await seed_pin(repo, 40, "old")
    await repo.update_user_settings(CHAT, language="uk")  # the switch lands meanwhile

    assert await manager.adopt(
        CHAT, 41, RU.TODAY_CHANGED, PinKind.TODAY, NOW, lang="ru", address_id=HOME
    )

    record = await pin_of(repo)
    assert (record.message_id, record.heading, record.lang) == (41, RU.TODAY_CHANGED, "ru")
    assert record.content_hash == russian_hash(today, RU.TODAY_CHANGED)  # the message sent
    bot.requests.clear()
    later = NOW + timedelta(minutes=2)

    await manager.refresh(CHAT, later)

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert (edit.chat_id, edit.message_id) == (CHAT, 41)
    assert edit.text == shown(today, now=later, lang="uk")  # neutral heading, uk body
    record = await pin_of(repo)
    assert (record.message_id, record.heading, record.lang) == (41, "", "uk")
    bot.requests.clear()
    await manager.refresh(CHAT, later + timedelta(minutes=2))  # the uk hash is stored
    assert bot.calls == []


async def test_adopt_given_the_chats_own_language_stores_what_it_would_without(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    other = await add_user(repo, OTHER, language="ru")
    await store(repo, make_day())

    await manager.adopt(CHAT, 41, RU.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=HOME)
    await manager.adopt(
        OTHER, 42, RU.TODAY_CHANGED, PinKind.TODAY, NOW, lang="ru", address_id=other.id
    )

    given, mine = await pin_of(repo, OTHER), await pin_of(repo)
    assert replace(given, address_id=HOME, chat_id=CHAT, message_id=41) == mine


async def test_midnight_moves_each_chat_on_in_its_own_language(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    other = await add_user(repo, OTHER, language="uk")
    today, tomorrow = make_day(), make_day(NEXT_DAY, off=range(36, 40))
    await store(repo, today, tomorrow)
    await manager.adopt(CHAT, 41, RU.TOMORROW_PUBLISHED, PinKind.TOMORROW, NOW, address_id=HOME)
    await manager.adopt(
        OTHER, 42, UK.TOMORROW_PUBLISHED, PinKind.TOMORROW, NOW, address_id=other.id
    )
    bot.requests.clear()

    await manager.refresh(CHAT, MIDNIGHT)
    await manager.refresh(OTHER, MIDNIGHT)

    assert bot.calls == [EditMessageText, EditMessageText]
    edits = {edit.chat_id: edit.text for edit in bot.requests}
    for chat, t in ((CHAT, RU), (OTHER, UK)):
        assert edits[chat] == shown(tomorrow, now=MIDNIGHT, lang=t.lang)
        assert edits[chat].startswith(t.PIN_HEADING_NEUTRAL + "\n\n")
        today_label = t.DAY_TODAY.format(date=Texts.DATE.format(day=14, month=t.MONTHS_GENITIVE[9]))
        assert today_label in edits[chat]
        record = await pin_of(repo, chat)
        assert (record.day, record.heading, record.lang) == (NEXT_DAY, "", t.lang)


async def test_with_nothing_pinned_a_ukrainian_chat_gets_a_ukrainian_message(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await repo.update_user_settings(CHAT, language="uk")
    today = make_day()
    await store(repo, today)

    await manager.refresh(CHAT, NOW)

    assert bot.calls == [SendMessage, PinChatMessage]
    send, pin = bot.requests
    assert send.text.startswith(UK.PIN_HEADING_NEUTRAL + "\n\n")
    assert send.text == shown(today, lang="uk")
    record = await pin_of(repo)
    assert (record.message_id, record.heading, record.lang) == (pin.message_id, "", "uk")
    bot.requests.clear()
    await manager.refresh(CHAT, NOW + timedelta(minutes=2))
    assert bot.calls == []


async def test_a_gone_message_is_sent_again_in_the_chats_language(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    await manager.adopt(CHAT, 41, RU.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=HOME)
    await repo.update_user_settings(CHAT, language="uk")
    bot.requests.clear()
    bad_request(bot, EditMessageText, "message to edit not found")

    await manager.refresh(CHAT, NOW)

    assert bot.calls == [EditMessageText, SendMessage, PinChatMessage]
    _, send, pin = bot.requests
    assert send.text == shown(today, lang="uk")
    record = await pin_of(repo)
    assert (record.message_id, record.heading, record.lang) == (pin.message_id, "", "uk")
    assert record.kind == PinKind.SCHEDULE


# --- one pin per address --------------------------------------------------------------
# The fixture's chat has its primary address (house 1, the default name); the helpers
# below add more. Expected texts carry the tag `address_tag` builds, never hard-coded
# markup. Unless a test says otherwise, pins are seeded by one `refresh`, which sends the
# primary last: its message is the newest, the steady state `lift` keeps.


async def add_address(
    repo: Repo,
    chat_id: int,
    house: str,
    *,
    group: str = "57.1",
    name: str | None = None,
    resolved_at: datetime = NOW - timedelta(hours=1),
) -> Address:
    address = await repo.add_address(
        chat_id, Location(STREET, house, 450, group, "right", resolved_at), name=name
    )
    assert address is not None
    return address


async def with_addresses(repo: Repo, *names: str | None) -> list[Address]:
    """CHAT's addresses, the primary first: the fixture's (house 1, the default name) and
    one more per name, at houses 2, 3, …"""
    for house, name in enumerate(names, start=2):
        await add_address(repo, CHAT, str(house), name=name)
    return await repo.addresses_of(CHAT)


async def pin_all(bot, manager: PinnedManager) -> None:
    """Pin every address of CHAT by one refresh (the primary is sent last)."""
    await manager.refresh(CHAT, NOW)
    bot.requests.clear()


async def sent(bot) -> int:
    """The id of a schedule message a caller (the notifier, a handler) has just sent to
    CHAT; the request itself is left out of the recorded calls."""
    message = await bot.send_message(CHAT, "…", disable_notification=True)
    bot.requests.pop()
    return message.message_id


def text_for(
    address: Address,
    siblings: int,
    today: ScheduleDay,
    tomorrow: ScheduleDay | None = None,
    *,
    heading: str | None = None,
    now: datetime = NOW,
    lang: Lang = "ru",
    tomorrow_first: bool = False,
    power_line: str | None = None,
    **planned: Any,
) -> str:
    """The schedule message of `address` in a chat with `siblings` addresses."""
    return shown(
        today,
        tomorrow,
        heading=heading,
        now=now,
        lang=lang,
        address_label=f"{STREET}, {address.house_label}",
        tag=address_tag(address, siblings, lang),
        power_line=power_line,
        tomorrow_first=tomorrow_first,
        **planned,
    )


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# adopt


async def test_adopt_replaces_only_the_same_addresses_pin(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    primary, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    primary_pin, old = await repo.get_pin(primary.id), await repo.get_pin(second.id)
    new = await sent(bot)

    adopted = await manager.adopt(
        CHAT, new, RU.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=second.id
    )

    assert adopted is True
    assert bot.calls == [PinChatMessage, UnpinChatMessage]
    pin, unpin = bot.requests
    assert (pin.message_id, unpin.message_id) == (new, old.message_id)
    record = await repo.get_pin(second.id)
    assert (record.message_id, record.heading, record.kind) == (new, RU.TODAY_CHANGED, "today")
    assert await repo.get_pin(primary.id) == primary_pin


async def test_adopt_with_the_addresses_pin_off_does_nothing(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    _, second = await with_addresses(repo, "Робота")
    await repo.set_address_pin(CHAT, second.id, False)

    assert await manager.adopt(CHAT, 41, None, PinKind.REFRESH, NOW, address_id=second.id) is False

    assert bot.calls == []
    assert await repo.get_pin(second.id) is None


async def test_the_older_message_guard_is_per_address(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    primary, second = await with_addresses(repo, "Робота")
    await repo.save_pin(PinRecord(primary.id, CHAT, 50, DAY, "h"))

    assert await manager.adopt(CHAT, 49, None, PinKind.REFRESH, NOW, address_id=second.id)
    assert not await manager.adopt(CHAT, 48, None, PinKind.REFRESH, NOW, address_id=second.id)
    assert not await manager.adopt(CHAT, 49, None, PinKind.REFRESH, NOW, address_id=primary.id)

    assert bot.calls == [PinChatMessage]
    assert (await repo.get_pin(second.id)).message_id == 49
    assert (await repo.get_pin(primary.id)).message_id == 50


async def test_adopt_ignores_another_chats_address(bot, repo: Repo, manager: PinnedManager) -> None:
    await add_user(repo, OTHER)
    other = await primary_of(repo, OTHER)

    assert await manager.adopt(CHAT, 41, None, PinKind.REFRESH, NOW, address_id=other.id) is False

    assert bot.calls == []
    assert await repo.get_pin(other.id) is None


async def test_adopt_for_an_address_deleted_before_the_save_unpins_the_message(
    bot, repo: Repo, manager: PinnedManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, second = await with_addresses(repo, "Робота")
    pin = manager._pin

    async def deleted_meanwhile(chat_id: int, message_id: int) -> None:
        await repo.delete_address(CHAT, second.id)  # outside the lock, e.g. a stale path
        await pin(chat_id, message_id)

    monkeypatch.setattr(manager, "_pin", deleted_meanwhile)

    assert await manager.adopt(CHAT, 41, None, PinKind.REFRESH, NOW, address_id=second.id) is False

    assert bot.calls == [PinChatMessage, UnpinChatMessage]
    assert [request.message_id for request in bot.requests] == [41, 41]
    assert await repo.get_pin(second.id) is None


async def test_adopt_keeps_the_sent_language_per_address(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await repo.update_user_settings(CHAT, language="uk")
    today = make_day()
    await store(repo, today)
    primary = await primary_of(repo)
    await repo.rename_address(CHAT, primary.id, "Офіс")
    second = await add_address(repo, CHAT, "2")  # the default name, which has a language
    await pin_all(bot, manager)
    primary_pin = await repo.get_pin(primary.id)
    new = await sent(bot)

    assert await manager.adopt(
        CHAT, new, RU.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=second.id, lang="ru"
    )

    record = await repo.get_pin(second.id)
    assert (record.message_id, record.lang) == (new, "ru")
    ru_body = render_schedule_body(
        RU.TODAY_CHANGED,
        f"{STREET}, 2",
        today,
        None,
        NOW,
        style=RU_STYLE,
        tag=address_tag(second, 2, "ru"),
    )
    assert record.content_hash == digest(ru_body)
    bot.requests.clear()
    later = NOW + timedelta(minutes=1)

    assert await manager.refresh(CHAT, later, address_id=second.id) is False  # an edit

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert edit.message_id == new
    assert edit.text == text_for(second, 2, today, now=later, lang="uk")
    assert UK.ADDRESS_NAME_DEFAULT in edit.text.splitlines()[0]
    record = await repo.get_pin(second.id)
    assert (record.message_id, record.heading, record.lang) == (new, "", "uk")
    assert await repo.get_pin(primary.id) == primary_pin


# refresh


async def test_three_addresses_without_pins_get_three_silent_messages_primary_last(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    addresses = await with_addresses(repo, "Робота", "Батьки")

    assert await manager.refresh(CHAT, NOW) is True

    assert bot.calls == [SendMessage, PinChatMessage] * 3
    in_order = list(reversed(addresses))  # positions 3, 2, 1: the primary last, so no lift
    assert [send.text for send in bot.requests_of(SendMessage)] == [
        text_for(address, 3, today) for address in in_order
    ]
    for address, pin in zip(in_order, bot.requests_of(PinChatMessage), strict=True):
        assert (await repo.get_pin(address.id)).message_id == pin.message_id
    bot.requests.clear()
    assert await manager.refresh(CHAT, NOW + timedelta(minutes=2)) is False
    assert bot.calls == []


async def test_midnight_with_five_addresses_edits_five_messages_and_sends_none(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    tomorrow = make_day(NEXT_DAY, off=range(36, 40))
    await store(repo, make_day(), tomorrow)
    addresses = await with_addresses(repo, "Робота", "Батьки", "Дача", "Офіс")
    await pin_all(bot, manager)

    assert await manager.refresh(CHAT, MIDNIGHT) is False

    assert bot.calls == [EditMessageText] * 5
    edits = {edit.message_id: edit.text for edit in bot.requests}
    for address in addresses:
        record = await repo.get_pin(address.id)
        assert (record.day, record.heading) == (NEXT_DAY, "")
        assert edits[record.message_id] == text_for(address, 5, tomorrow, now=MIDNIGHT)


async def test_each_address_shows_its_own_group(bot, repo: Repo, manager: PinnedManager) -> None:
    ours, theirs = make_day(), replace(make_day(off=range(30, 34)), group_key="57.2")
    await store(repo, ours, theirs)
    primary = await primary_of(repo)
    second = await add_address(repo, CHAT, "2", group="57.2", name="Робота")

    await manager.refresh(CHAT, NOW)

    second_send, primary_send = bot.requests_of(SendMessage)
    assert second_send.text == text_for(second, 2, theirs)
    assert primary_send.text == text_for(primary, 2, ours)


async def test_refresh_with_an_address_id_touches_only_that_address(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    primary, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    primary_pin = await repo.get_pin(primary.id)
    changed = make_day(off=range(30, 34))
    await store(repo, changed)

    assert await manager.refresh(CHAT, NOW, address_id=second.id) is False

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert edit.message_id == (await repo.get_pin(second.id)).message_id
    assert edit.text == text_for(second, 2, changed)
    assert await repo.get_pin(primary.id) == primary_pin


async def test_a_per_address_refresh_that_sends_a_secondary_returns_true_and_does_not_lift(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    await manager.refresh(CHAT, NOW)  # the primary, pinned while it is the only address
    second = await add_address(repo, CHAT, "2", name="Робота")
    bot.requests.clear()

    assert await manager.refresh(CHAT, NOW, address_id=second.id) is True

    assert bot.calls == [SendMessage, PinChatMessage]
    send, pin = bot.requests
    assert send.text == text_for(second, 2, today)
    assert (await repo.get_pin(second.id)).message_id == pin.message_id


async def test_a_pin_off_address_is_dropped_and_its_sibling_kept(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    primary, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    dropped, kept = await repo.get_pin(second.id), await repo.get_pin(primary.id)
    await repo.set_address_pin(CHAT, second.id, False)

    await manager.refresh(CHAT, NOW)

    (unpin,) = bot.requests
    assert isinstance(unpin, UnpinChatMessage)
    assert unpin.message_id == dropped.message_id
    assert await repo.get_pin(second.id) is None
    assert await repo.get_pin(primary.id) == kept  # still tagged: a pin-off address counts


async def test_a_muted_address_keeps_its_pin_updated(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    _, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    await repo.set_address_notify(CHAT, second.id, False)
    changed = make_day(off=range(30, 34))
    await store(repo, changed)

    await manager.refresh(CHAT, NOW)

    assert bot.calls == [EditMessageText, EditMessageText]
    edits = {edit.message_id: edit.text for edit in bot.requests}
    assert edits[(await repo.get_pin(second.id)).message_id] == text_for(second, 2, changed)


async def test_grace_skips_only_the_just_added_address(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    await manager.refresh(CHAT, NOW)  # the primary (resolved at NOW as well) has its pin
    primary = await primary_of(repo)
    old = await repo.get_pin(primary.id)
    second = await add_address(repo, CHAT, "2", name="Робота", resolved_at=NOW)
    bot.requests.clear()
    grace = timedelta(minutes=2)
    soon = NOW + timedelta(minutes=1)

    assert await manager.refresh(CHAT, soon, grace=grace) is False

    (edit,) = bot.requests  # the primary only: a pinned address is refreshed in the grace
    assert isinstance(edit, EditMessageText)
    assert (edit.message_id, edit.text) == (old.message_id, text_for(primary, 2, today, now=soon))
    assert await repo.get_pin(second.id) is None
    bot.requests.clear()
    later = NOW + timedelta(minutes=3)

    assert await manager.refresh(CHAT, later, grace=grace) is True

    assert bot.calls == [SendMessage, PinChatMessage, SendMessage, PinChatMessage, UnpinChatMessage]
    second_send, lifted = bot.requests_of(SendMessage)
    assert second_send.text == text_for(second, 2, today, now=later)
    assert lifted.text == text_for(primary, 2, today, now=later)  # lifted on top
    assert bot.requests[-1].message_id == old.message_id


# names and tags


@pytest.mark.parametrize("lang", LANGS)
def test_address_tag_only_with_two_or_more_addresses(lang: Lang) -> None:
    default = Address(CHAT, STREET, "1", 450, "57.1", "right", NOW)
    named = replace(default, name="Дача <2>")

    assert address_tag(default, 1, lang) is None
    assert address_tag(named, 1, lang) is None
    for address in (default, named):
        assert address_tag(address, 2, lang) == address_name_html(address.name, tx(lang))
        assert address_tag(address, 5, lang) == address_tag(address, 2, lang)
    assert "<2>" not in address_tag(named, 2, lang)  # escaped for HTML


async def test_adding_a_second_address_tags_the_first_pin(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    await manager.refresh(CHAT, NOW)  # pinned while it is the only address: no tag
    primary = await primary_of(repo)
    old = await repo.get_pin(primary.id)
    second = await add_address(repo, CHAT, "2", name="Робота")
    bot.requests.clear()
    new = await sent(bot)  # the second address's confirmation

    await manager.adopt(CHAT, new, None, PinKind.ADDRESS, NOW, address_id=second.id)
    assert await manager.refresh(CHAT, NOW) is True

    assert bot.calls == [PinChatMessage, SendMessage, PinChatMessage, UnpinChatMessage]
    pin_second, lifted, pin_lifted, unpin = bot.requests
    assert pin_second.message_id == new
    assert lifted.text == text_for(primary, 2, today)
    assert RU.ADDRESS_NAME_DEFAULT in lifted.text.splitlines()[0]
    assert lifted.disable_notification is True
    record = await repo.get_pin(primary.id)
    assert record.message_id == pin_lifted.message_id > new
    assert unpin.message_id == old.message_id


async def test_removing_back_to_one_address_untags_the_last_pin(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    primary, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    removed, kept = await repo.get_pin(second.id), await repo.get_pin(primary.id)

    assert await manager.remove_address(CHAT, second.id, NOW) is True

    assert bot.calls == [UnpinChatMessage, EditMessageText]
    unpin, edit = bot.requests
    assert unpin.message_id == removed.message_id
    assert edit.message_id == kept.message_id
    assert edit.text == shown(today)  # byte for byte the single-address message


async def test_a_rename_edits_once(bot, repo: Repo, manager: PinnedManager) -> None:
    today = make_day()
    await store(repo, today)
    _, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    await repo.rename_address(CHAT, second.id, "Офіс")

    await manager.refresh(CHAT, NOW)

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert edit.message_id == (await repo.get_pin(second.id)).message_id
    assert edit.text == text_for(await repo.get_address(CHAT, second.id), 2, today)
    assert "Офіс" in edit.text.splitlines()[0]
    bot.requests.clear()
    await manager.refresh(CHAT, NOW)
    assert bot.calls == []


@pytest.mark.parametrize("lang", LANGS)
async def test_the_default_name_tag_follows_the_chats_language(
    bot, repo: Repo, manager: PinnedManager, lang: Lang
) -> None:
    other = next(language for language in LANGS if language != lang)
    await repo.update_user_settings(CHAT, language=lang)
    today = make_day()
    await store(repo, today)
    primary, second = await with_addresses(repo, "Робота")

    await manager.refresh(CHAT, NOW)

    second_send, primary_send = bot.requests_of(SendMessage)
    assert primary_send.text == text_for(primary, 2, today, lang=lang)
    assert tx(lang).ADDRESS_NAME_DEFAULT in primary_send.text.splitlines()[0]
    assert second_send.text == text_for(second, 2, today, lang=lang)
    bot.requests.clear()
    await repo.update_user_settings(CHAT, language=other)

    await manager.refresh(CHAT, NOW)

    assert bot.calls == [EditMessageText, EditMessageText]  # each pin once
    second_edit, primary_edit = bot.requests
    assert primary_edit.text == text_for(primary, 2, today, lang=other)  # the neutral heading
    assert tx(other).ADDRESS_NAME_DEFAULT in primary_edit.text.splitlines()[0]
    assert second_edit.text == text_for(second, 2, today, lang=other)
    assert address_tag(second, 2, other) == address_tag(second, 2, lang)  # a custom name


# lift: the primary's pin on top


@pytest.mark.parametrize(
    "case",
    [
        "one address",
        "the primary's pin off",
        "the primary without a pin",
        "the primary newest",
        "a late job",
    ],
)
async def test_lift_does_nothing_when_not_needed(
    bot, repo: Repo, manager: PinnedManager, case: str
) -> None:
    await store(repo, make_day(), make_day(NEXT_DAY))
    if case == "one address":
        await manager.refresh(CHAT, NOW)
    else:
        primary, second = await with_addresses(repo, "Робота")
        if case == "the primary without a pin":
            await manager.refresh(CHAT, NOW, address_id=second.id)
        elif case == "the primary newest":
            await manager.refresh(CHAT, NOW)
        else:  # the second's pin is newer than the primary's
            # A late job reads the clock (NOW) before the pins moved on to the next day.
            pinned_at = MIDNIGHT if case == "a late job" else NOW
            await manager.refresh(CHAT, pinned_at)
            await manager.adopt(
                CHAT, await sent(bot), None, PinKind.REFRESH, pinned_at, address_id=second.id
            )
            if case == "the primary's pin off":
                await repo.set_address_pin(CHAT, primary.id, False)
    bot.requests.clear()

    assert await manager.lift(CHAT, NOW) is False

    assert bot.calls == []


async def test_a_second_lift_is_a_no_op(bot, repo: Repo, manager: PinnedManager) -> None:
    await store(repo, make_day())
    _, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    await manager.adopt(CHAT, await sent(bot), None, PinKind.REFRESH, NOW, address_id=second.id)
    assert await manager.lift(CHAT, NOW) is True
    bot.requests.clear()

    assert await manager.lift(CHAT, NOW) is False

    assert bot.calls == []


async def test_lift_sends_pins_saves_and_unpins(
    bot, repo: Repo, manager: PinnedManager, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.bot.pinned")
    today = make_day()
    await store(repo, today)
    primary, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    old = await repo.get_pin(primary.id)
    await manager.adopt(
        CHAT, await sent(bot), RU.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=second.id
    )
    bot.requests.clear()
    later = NOW + timedelta(minutes=1)

    assert await manager.lift(CHAT, later) is True

    assert bot.calls == [SendMessage, PinChatMessage, UnpinChatMessage]
    send, pin, unpin = bot.requests
    assert send.text == text_for(primary, 2, today, now=later)  # neutral heading, tagged
    assert (send.chat_id, send.parse_mode, send.reply_markup) == (CHAT, "HTML", None)
    assert send.disable_notification is True
    assert pin.disable_notification is True
    assert unpin.message_id == old.message_id
    record = await repo.get_pin(primary.id)
    assert (record.message_id, record.day, record.heading) == (pin.message_id, DAY, "")
    assert (record.kind, record.lang) == (PinKind.SCHEDULE, "ru")
    assert f"message {pin.message_id} replaces {old.message_id}" in caplog.text
    bot.requests.clear()
    await manager.refresh(CHAT, later)  # the stored hash is what the new message shows
    assert bot.calls == []


async def test_a_failed_lift_pin_keeps_the_old_record(
    bot, repo: Repo, manager: PinnedManager, caplog: pytest.LogCaptureFixture
) -> None:
    await store(repo, make_day())
    primary, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    await manager.adopt(CHAT, await sent(bot), None, PinKind.REFRESH, NOW, address_id=second.id)
    old = await repo.get_pin(primary.id)
    bot.requests.clear()
    bad_request(bot, PinChatMessage, "not enough rights to manage pinned messages in the chat")

    assert await manager.lift(CHAT, NOW) is False

    assert bot.calls == [SendMessage, PinChatMessage]  # no unpin
    assert await repo.get_pin(primary.id) == old
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert "not lifted" in caplog.text


async def test_a_non_json_answer_to_the_lift_pin_keeps_the_old_record(
    bot, repo: Repo, manager: PinnedManager, caplog: pytest.LogCaptureFixture
) -> None:
    await store(repo, make_day())
    primary, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    await manager.adopt(CHAT, await sent(bot), None, PinKind.REFRESH, NOW, address_id=second.id)
    old = await repo.get_pin(primary.id)
    bot.requests.clear()
    bad_gateway(bot, PinChatMessage)

    assert await manager.lift(CHAT, NOW) is False

    assert bot.calls == [SendMessage, PinChatMessage]  # no unpin
    assert await repo.get_pin(primary.id) == old
    assert "not lifted" in caplog.text
    assert "</html>" not in caplog.text


async def test_lift_follows_make_primary(bot, repo: Repo, manager: PinnedManager) -> None:
    today = make_day()
    await store(repo, today)
    _, chosen = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)  # the first address is the primary and newest
    old = await repo.get_pin(chosen.id)
    assert await repo.make_primary(CHAT, chosen.id)

    assert await manager.lift(CHAT, NOW) is True

    assert bot.calls == [SendMessage, PinChatMessage, UnpinChatMessage]
    send, pin, unpin = bot.requests
    assert send.text == text_for(chosen, 2, today)
    assert unpin.message_id == old.message_id
    assert (await repo.get_pin(chosen.id)).message_id == pin.message_id


async def test_a_lift_of_a_tomorrow_notice_keeps_tomorrow_first_that_day(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today, tomorrow = make_day(), make_day(NEXT_DAY, off=range(4))
    await store(repo, today, tomorrow)
    primary, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    await manager.adopt(
        CHAT, await sent(bot), RU.TOMORROW_PUBLISHED, PinKind.TOMORROW, NOW, address_id=primary.id
    )
    await manager.adopt(CHAT, await sent(bot), None, PinKind.REFRESH, NOW, address_id=second.id)
    bot.requests.clear()
    later = NOW + timedelta(minutes=1)

    assert await manager.lift(CHAT, later) is True

    send, pin, _ = bot.requests
    assert send.text == text_for(primary, 2, today, tomorrow, now=later, tomorrow_first=True)
    assert send.text.index("Завтра, 14 октября") < send.text.index("Сегодня, 13 октября")
    record = await repo.get_pin(primary.id)
    assert (record.message_id, record.day, record.heading) == (pin.message_id, DAY, "")
    assert record.kind == PinKind.TOMORROW
    bot.requests.clear()
    await manager.refresh(CHAT, later)  # the stored hash is what the new message shows
    assert bot.calls == []


async def test_a_lift_of_yesterdays_tomorrow_notice_shows_today_first(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today, tomorrow = make_day(), make_day(NEXT_DAY, off=range(4))
    await store(repo, today, tomorrow, make_day(DAY_AFTER, off=range(8)))
    primary, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    await manager.adopt(
        CHAT, await sent(bot), RU.TOMORROW_PUBLISHED, PinKind.TOMORROW, NOW, address_id=primary.id
    )
    await manager.adopt(CHAT, await sent(bot), None, PinKind.REFRESH, NOW, address_id=second.id)
    bot.requests.clear()

    assert await manager.lift(CHAT, MIDNIGHT) is True  # before any refresh of the new day

    send = bot.requests_of(SendMessage)[0]
    day_after = make_day(DAY_AFTER, off=range(8))
    assert send.text == text_for(primary, 2, tomorrow, day_after, now=MIDNIGHT)
    record = await repo.get_pin(primary.id)
    assert (record.day, record.kind) == (NEXT_DAY, PinKind.SCHEDULE)


# remove_address


async def test_remove_address_unpins_and_deletes(bot, repo: Repo, manager: PinnedManager) -> None:
    await store(repo, make_day())
    _, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    record = await repo.get_pin(second.id)

    assert await manager.remove_address(CHAT, second.id, NOW) is True

    (unpin,) = bot.requests_of(UnpinChatMessage)
    assert (unpin.chat_id, unpin.message_id) == (CHAT, record.message_id)
    assert await repo.get_address(CHAT, second.id) is None
    assert await repo.get_pin(second.id) is None
    assert SendMessage not in bot.calls
    assert DeleteMessage not in bot.calls  # the message stays in the chat


async def test_remove_address_of_another_chat_changes_nothing(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    await add_user(repo, OTHER)
    await manager.refresh(OTHER, NOW)
    other = await primary_of(repo, OTHER)
    record = await repo.get_pin(other.id)
    bot.requests.clear()

    assert await manager.remove_address(CHAT, other.id, NOW) is False

    assert bot.calls == []
    assert await repo.get_address(OTHER, other.id) == other
    assert await repo.get_pin(other.id) == record


async def test_remove_address_without_a_pin_only_deletes(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    await manager.refresh(CHAT, NOW)  # the primary, pinned while it is the only address
    second = await add_address(repo, CHAT, "2", name="Робота")
    bot.requests.clear()

    assert await manager.remove_address(CHAT, second.id, NOW) is True

    assert bot.calls == []
    assert await repo.get_address(CHAT, second.id) is None


async def test_remove_address_survives_a_failed_unpin_and_a_failed_refresh(
    bot, repo: Repo, manager: PinnedManager, caplog: pytest.LogCaptureFixture
) -> None:
    await store(repo, make_day())
    _, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    bad_request(bot, UnpinChatMessage, "message to unpin not found")
    bad_request(bot, EditMessageText, "chat not found")

    assert await manager.remove_address(CHAT, second.id, NOW) is True

    assert bot.calls == [UnpinChatMessage, EditMessageText]
    assert await repo.get_address(CHAT, second.id) is None
    assert f"Pins of chat {CHAT} not updated after removing address {second.id}" in caplog.text


async def test_remove_address_survives_non_json_answers(
    bot, repo: Repo, manager: PinnedManager, caplog: pytest.LogCaptureFixture
) -> None:
    await store(repo, make_day())
    _, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    bad_gateway(bot, UnpinChatMessage)
    bad_gateway(bot, EditMessageText)

    assert await manager.remove_address(CHAT, second.id, NOW) is True

    assert bot.calls == [UnpinChatMessage, EditMessageText]
    assert await repo.get_address(CHAT, second.id) is None
    assert f"Pins of chat {CHAT} not updated after removing address {second.id}" in caplog.text
    assert "</html>" not in caplog.text


async def test_removing_the_last_address_leaves_nothing_to_refresh(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    await manager.refresh(CHAT, NOW)
    primary = await primary_of(repo)
    record = await repo.get_pin(primary.id)
    bot.requests.clear()

    assert await manager.remove_address(CHAT, primary.id, NOW) is True

    (unpin,) = bot.requests
    assert isinstance(unpin, UnpinChatMessage)
    assert unpin.message_id == record.message_id
    assert await repo.addresses_of(CHAT) == []


async def test_removing_the_primary_lifts_the_next_when_an_older_pin_would_be_on_top(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    primary, second, third = await with_addresses(repo, "Робота", "Батьки")
    await pin_all(bot, manager)
    await manager.adopt(CHAT, await sent(bot), None, PinKind.REFRESH, NOW, address_id=third.id)
    removed, second_old = await repo.get_pin(primary.id), await repo.get_pin(second.id)
    bot.requests.clear()

    assert await manager.remove_address(CHAT, primary.id, NOW) is True

    assert bot.calls == [UnpinChatMessage, SendMessage, PinChatMessage, UnpinChatMessage]
    unpin_removed, lifted, pin, unpin_old = bot.requests
    assert unpin_removed.message_id == removed.message_id
    assert lifted.text == text_for(second, 2, today)  # the new primary, on top again
    assert unpin_old.message_id == second_old.message_id
    assert (await repo.get_pin(second.id)).message_id == pin.message_id


@pytest.mark.parametrize("order", ["remove first", "refresh first", "after a send for it"])
async def test_a_concurrent_refresh_never_leaves_a_pin_for_the_removed_address(
    bot, repo: Repo, manager: PinnedManager, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    today = make_day()
    await store(repo, today)
    primary, second = await with_addresses(repo, "Робота")
    deleted_after: list[int] = []  # how many requests were made when the row went
    delete = repo.delete_address

    async def recorded(chat_id: int, address_id: int) -> bool:
        deleted = await delete(chat_id, address_id)
        deleted_after.append(len(bot.requests))
        return deleted

    monkeypatch.setattr(repo, "delete_address", recorded)
    first_send = asyncio.Event()

    async def watch(make_request: Any, bot: Any, method: Any) -> Any:
        response = await make_request(bot, method)
        if isinstance(method, SendMessage):
            first_send.set()
        return response

    bot.session.middleware(watch)

    async def remove_after_a_send() -> None:  # the refresh holds the lock meanwhile
        await first_send.wait()
        await manager.remove_address(CHAT, second.id, NOW)

    refresh = manager.refresh(CHAT, NOW)

    if order == "after a send for it":
        await asyncio.gather(refresh, remove_after_a_send())
        assert bot.calls[:2] == [SendMessage, PinChatMessage]  # the removed address's pin
        assert bot.requests[0].text == text_for(second, 2, today)
    else:
        remove = manager.remove_address(CHAT, second.id, NOW)
        await asyncio.gather(*((remove, refresh) if order == "remove first" else (refresh, remove)))

    assert await repo.get_pin(second.id) is None
    sends = bot.requests_of(SendMessage)
    ids = {id(send): 101 + n for n, send in enumerate(sends)}  # the mock counts from 101
    about_second = text_for(second, 2, today)
    for message_id in (ids[id(send)] for send in sends if send.text == about_second):
        pinned_at = [
            n
            for n, request in enumerate(bot.requests)
            if isinstance(request, PinChatMessage) and request.message_id == message_id
        ]
        for n in pinned_at:
            assert any(
                isinstance(request, UnpinChatMessage) and request.message_id == message_id
                for request in bot.requests[n + 1 :]
            )
    (cut,) = deleted_after
    assert not any(
        isinstance(request, SendMessage) and request.text == about_second
        for request in bot.requests[cut:]
    )
    record = await repo.get_pin(primary.id)
    assert record is not None
    assert record.message_id in [r.message_id for r in bot.requests_of(PinChatMessage)]
    last_text = [
        request.text
        for request in bot.requests
        if (isinstance(request, SendMessage) and ids[id(request)] == record.message_id)
        or (isinstance(request, EditMessageText) and request.message_id == record.message_id)
    ][-1]
    assert last_text == shown(today)  # untagged: the primary is the only address left


# disable


async def test_disable_one_address_drops_only_its_pin(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    primary, second = await with_addresses(repo, "Робота")
    await pin_all(bot, manager)
    dropped, kept = await repo.get_pin(second.id), await repo.get_pin(primary.id)

    await manager.disable(CHAT, second.id)

    (unpin,) = bot.requests
    assert isinstance(unpin, UnpinChatMessage)
    assert unpin.message_id == dropped.message_id
    assert await repo.get_pin(second.id) is None
    assert await repo.get_pin(primary.id) == kept


async def test_disable_without_an_address_drops_every_pin_of_the_chat(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    await add_user(repo, OTHER)
    await with_addresses(repo, "Робота", "Батьки")
    await manager.refresh(OTHER, NOW)
    await pin_all(bot, manager)
    pinned = {record.message_id for record in await repo.chat_pins(CHAT)}
    other = await repo.chat_pins(OTHER)

    await manager.disable(CHAT)

    assert bot.calls == [UnpinChatMessage] * 3
    assert {unpin.message_id for unpin in bot.requests} == pinned
    assert await repo.chat_pins(CHAT) == []
    assert await repo.chat_pins(OTHER) == other


async def test_disable_ignores_another_chats_address(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    await add_user(repo, OTHER)
    await manager.refresh(OTHER, NOW)
    other = await primary_of(repo, OTHER)
    record = await repo.get_pin(other.id)
    bot.requests.clear()

    await manager.disable(CHAT, other.id)

    assert bot.calls == []
    assert await repo.get_pin(other.id) == record


# --- the DTEK pin line (v9) ---------------------------------------------------------
# While DTEK has an open record that is no stabilization at an address, its pinned message
# shows `power.pin_line` under the name line and above the heading. The line is part of
# the hashed body, so it appearing, changing or going away edits the message; it carries
# no clock, so a new DTEK answer with the same record edits nothing. The tests use a fixed
# `now` where they check that nothing changes: an ETA on another day more than 12 h away
# shows its date, and that form changes once as it comes closer.

CHECKED = NOW - timedelta(minutes=4)  # the street's last DTEK answer
ACCIDENT = DtekRecord(
    datetime(2026, 10, 13, 7, 30, tzinfo=KYIV),
    datetime(2026, 10, 13, 11, 30, tzinfo=KYIV),
    "2",
    OutageClass.ACCIDENT,
)
STABILIZATION = replace(ACCIDENT, outage_class=OutageClass.STABILIZATION)
ACCIDENT_LINE = {
    "ru": "🔴 Авария (ДТЭК): света нет, ориентировочно до 11:30",
    "uk": "🔴 Аварія (ДТЕК): світла немає, орієнтовно до 11:30",
}


async def store_dtek(
    repo: Repo,
    phase: Phase = Phase.OPEN,
    found: DtekRecord | None = ACCIDENT,
    *,
    address_id: int = HOME,
    match: DtekMatch = DtekMatch.OK,
    checked: datetime = CHECKED,
) -> DtekStatus:
    """Store the address's DTEK row as the poller writes it after an answer at `checked`."""
    stamp = checked - timedelta(minutes=1)
    row = DtekStatus(address_id, match, checked, HouseState(phase, found), checked, stamp)
    assert await repo.save_dtek_statuses([row]) == 1
    return row


def line_of(phase: Phase, found: DtekRecord, now: datetime = NOW, lang: Lang = "ru") -> str:
    """The pin line of a fresh row with this record (`power.pin_line`)."""
    row = DtekStatus(HOME, DtekMatch.OK, now, HouseState(phase, found), now, now)
    line = pin_line(power_status(row, make_day(), None, now), tx(lang))
    assert line is not None
    return line


async def test_shown_days_of_an_address_carry_its_dtek_row(repo: Repo) -> None:
    row = await store_dtek(repo)
    other = await add_address(repo, CHAT, "2")

    assert (await shown_days(repo, "57.1", DAY)).dtek is None  # a group's days: no address
    assert (await shown_days(repo, "57.1", DAY, address_id=HOME)).dtek == row
    assert (await shown_days(repo, "57.1", DAY, address_id=other.id)).dtek is None  # no row


async def test_an_open_accident_puts_its_line_on_the_pin_and_its_close_takes_it_off(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    await manager.refresh(CHAT, NOW)  # pinned before DTEK knows of anything
    bot.requests.clear()

    await store_dtek(repo)
    await manager.refresh(CHAT, NOW)

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert edit.text == shown(today, power_line=ACCIDENT_LINE["ru"])
    assert edit.text.startswith(ACCIDENT_LINE["ru"] + "\n" + NEUTRAL + "\n\n")
    assert (await pin_of(repo)).heading == ""  # the line is never stored as the heading
    bot.requests.clear()
    await manager.refresh(CHAT, NOW)
    assert bot.calls == []

    await store_dtek(repo, Phase.CLOSED)  # a closed state keeps its record
    await manager.refresh(CHAT, NOW)

    (edit,) = bot.requests
    assert edit.text == shown(today)
    bot.requests.clear()
    await store_dtek(repo, Phase.NONE, None)  # no record either: the same message
    await manager.refresh(CHAT, NOW)
    assert bot.calls == []


async def test_each_change_of_the_record_edits_the_line_once(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    await store_dtek(repo)
    await manager.refresh(CHAT, NOW)
    bot.requests.clear()
    moved = replace(ACCIDENT, end_est=datetime(2026, 10, 13, 13, 0, tzinfo=KYIV))
    steps = [
        (Phase.OPEN, moved, "🔴 Авария (ДТЭК): света нет, ориентировочно до 13:00"),
        (Phase.EXPIRED_UNCLEAR, moved, line_of(Phase.EXPIRED_UNCLEAR, moved)),
        (Phase.CLOSED, moved, None),
    ]

    for phase, found, line in steps:
        await store_dtek(repo, phase, found)
        await manager.refresh(CHAT, NOW)
        (edit,) = bot.requests
        assert edit.text == shown(today, power_line=line), phase
        bot.requests.clear()
        await manager.refresh(CHAT, NOW)
        assert bot.calls == [], phase

    assert "13:00" in steps[1][2] and steps[1][2].startswith("❔ Авария (ДТЭК): ")


@pytest.mark.parametrize(
    "row",
    [
        dict(found=STABILIZATION),
        dict(phase=Phase.EXPIRED_UNCLEAR, found=STABILIZATION),
        dict(checked=NOW - STALE_AFTER),
        dict(match=DtekMatch.NOT_WATCHED),
        dict(match=DtekMatch.NO_HOUSE),
    ],
    ids=["stabilization", "stabilization-expired", "stale", "not-watched", "no-house"],
)
async def test_no_line_for_a_stabilization_record_stale_data_or_an_unknown_house(
    bot, repo: Repo, manager: PinnedManager, row: dict[str, Any]
) -> None:
    today = make_day()
    await store(repo, today)
    await store_dtek(repo, **row)

    await manager.refresh(CHAT, NOW)

    send, _ = bot.requests
    assert send.text == shown(today)


async def test_the_line_goes_away_once_the_dtek_data_is_stale(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    await store_dtek(repo)
    await manager.refresh(CHAT, NOW)
    bot.requests.clear()
    await manager.refresh(CHAT, CHECKED + STALE_AFTER - timedelta(seconds=1))
    assert bot.calls == []

    stale = CHECKED + STALE_AFTER  # no DTEK answer for the street for 30 minutes
    await manager.refresh(CHAT, stale)

    (edit,) = bot.requests
    assert edit.text == shown(today, now=stale)


async def test_a_new_dtek_answer_with_the_same_record_edits_nothing(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    await store(repo, make_day())
    await store_dtek(repo)
    await manager.refresh(CHAT, NOW)
    bot.requests.clear()

    await store_dtek(repo, checked=NOW)  # asked again: a new answer and DTEK stamp
    await manager.refresh(CHAT, NOW)
    later = NOW + timedelta(minutes=5)
    await store_dtek(repo, checked=later)
    await manager.refresh(CHAT, later)

    assert bot.calls == []


async def test_the_line_sits_under_the_name_and_only_on_its_addresses_pin(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    primary, second = await with_addresses(repo, "Робота")
    await store_dtek(repo, address_id=second.id)

    await manager.refresh(CHAT, NOW)

    second_send, _, primary_send, _ = bot.requests
    line = ACCIDENT_LINE["ru"]
    assert second_send.text == text_for(second, 2, today, power_line=line)
    tag = address_tag(second, 2, "ru")
    assert second_send.text.startswith(f"<b>{tag}</b>\n{line}\n{NEUTRAL}\n\n")
    assert primary_send.text == text_for(primary, 2, today)


async def test_adopt_hashes_the_line_and_keeps_it_out_of_the_stored_heading(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    await store_dtek(repo)

    await manager.adopt(CHAT, 41, RU.TODAY_CHANGED, PinKind.TODAY, NOW, address_id=HOME)

    assert (await pin_of(repo)).heading == RU.TODAY_CHANGED
    bot.requests.clear()
    await manager.refresh(CHAT, NOW)  # its hash has the line: nothing to edit
    assert bot.calls == []
    await store_dtek(repo, Phase.CLOSED)
    await manager.refresh(CHAT, NOW)
    (edit,) = bot.requests
    assert edit.text == shown(today, heading=RU.TODAY_CHANGED)  # the heading stays


async def test_a_message_rendered_without_the_line_gets_it_by_the_next_refresh(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    # A notice rendered from its group's days (no address, so no DTEK row) is pinned with
    # the hash of what it shows; the next refresh adds the line.
    today = make_day()
    await store(repo, today)
    await store_dtek(repo)
    rendered = await shown_days(repo, "57.1", DAY)

    await manager.adopt(
        CHAT, 41, RU.TODAY_CHANGED, PinKind.TODAY, NOW, shown=rendered, address_id=HOME
    )
    bot.requests.clear()
    await manager.refresh(CHAT, NOW)

    (edit,) = bot.requests
    assert edit.message_id == 41
    assert edit.text == shown(today, heading=RU.TODAY_CHANGED, power_line=ACCIDENT_LINE["ru"])


@pytest.mark.parametrize("lang", LANGS)
async def test_the_line_is_in_the_chats_language(
    bot, repo: Repo, manager: PinnedManager, lang: Lang
) -> None:
    await repo.update_user_settings(CHAT, language=lang)
    today = make_day()
    await store(repo, today)
    await store_dtek(repo)

    await manager.refresh(CHAT, NOW)

    send, _ = bot.requests
    assert send.text == shown(today, lang=lang, power_line=ACCIDENT_LINE[lang])


async def test_a_lift_carries_the_primarys_line(bot, repo: Repo, manager: PinnedManager) -> None:
    today = make_day()
    await store(repo, today)
    primary, second = await with_addresses(repo, "Робота")
    await store_dtek(repo, address_id=primary.id)
    await pin_all(bot, manager)
    await manager.adopt(CHAT, await sent(bot), None, PinKind.REFRESH, NOW, address_id=second.id)
    bot.requests.clear()

    assert await manager.lift(CHAT, NOW) is True

    send, _, _ = bot.requests
    assert send.text == text_for(primary, 2, today, power_line=ACCIDENT_LINE["ru"])
    bot.requests.clear()
    await manager.refresh(CHAT, NOW)  # the lifted message's hash has the line
    assert bot.calls == []


async def test_the_line_stays_the_same_through_the_repeated_hour_of_2026_10_25(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    """On 2026-10-25 the Kyiv clock shows 03:00-04:00 twice. The street is asked every 5 min
    while the accident is open: each answer is fresh by real time, the end keeps its HH:MM
    form, so the line, and the pin, never change."""

    def at(hour: int, minute: int) -> datetime:  # UTC on 2026-10-25, shown in Kyiv time
        return datetime(2026, 10, 25, hour, minute, tzinfo=UTC).astimezone(KYIV)

    def before(moment: datetime, minutes: int) -> datetime:  # real time, not the wall clock
        return (moment.astimezone(UTC) - timedelta(minutes=minutes)).astimezone(KYIV)

    dst_day = date(2026, 10, 25)
    accident = DtekRecord(before(at(0, 0), 50), at(3, 30), "2", OutageClass.ACCIDENT)
    line = "🔴 Авария (ДТЭК): света нет, ориентировочно до 05:30"
    await store(repo, make_day(dst_day), at=at(0, 0))
    moments = [at(0, 20), at(0, 55), at(1, 5), at(1, 40), at(2, 10)]  # 03:20, 03:55, 03:05 …
    assert [f"{m:%H:%M %z}" for m in moments[1:3]] == ["03:55 +0300", "03:05 +0200"]

    for i, now in enumerate(moments):
        await store_dtek(repo, Phase.OPEN, accident, checked=before(now, 2))
        await manager.refresh(CHAT, now)
        if i == 0:
            send, _ = bot.requests
            assert send.text.startswith(f"{line}\n{NEUTRAL}\n\n")
            bot.requests.clear()
        assert bot.calls == [], f"{now:%H:%M %z}"


# --- a channel-announced emergency (release gate of 2026-10-24) -------------------------
# DTEK's channel may announce emergency shutdowns before YASNO reports them. While such an
# emergency is in force (an active `emergency_state` row) and covers an address, every
# message about it shows today as suspended, with the stored day as the planned schedule
# (`pinned.as_emergency`): the pins, a lift, and DTEK's line edits too, so that an edit never
# takes the emergency view away and the stored hash is always of the view refresh shows.

EMERGENCY_STARTED = NOW - timedelta(hours=1)


async def channel_emergency(repo: Repo, scope: str = "kyiv", *, active: bool = True) -> None:
    """The emergency state `Engine.poll_tg` stores for a channel post about `scope`."""
    ended = None if active else NOW
    kind = "on" if active else "off"
    record = EmergencyRecord(scope, active, kind, EMERGENCY_STARTED, ended, "dtek_ua/4601")
    await repo.set_emergency_state(record)


def suspended(day: ScheduleDay) -> ScheduleDay:
    return replace(day, status=DayStatus.EMERGENCY)


@pytest.mark.parametrize(
    ("scope", "bank", "covered"),
    [
        ("kyiv", "left", True),
        ("kyiv", "right", True),
        ("kyiv", None, True),
        ("left", "left", True),
        ("left", "right", False),
        ("left", None, True),  # the notifier tells it a conditional start
        ("right", "right", True),
        ("right", "left", False),
        ("right", None, True),
        ("kyiv_region", None, False),  # no scope of the channel's: never restored either
    ],
)
def test_a_channel_emergency_covers_the_addresses_its_start_is_told_to(
    scope: str, bank: Bank | None, covered: bool
) -> None:
    record = EmergencyRecord(scope, True, "on", EMERGENCY_STARTED, None, "dtek_ua/4601")
    ended = replace(record, active=False, kind="off", ended_at=NOW)

    assert emergency_covers([record], bank) is covered
    assert emergency_covers([ended], bank) is False
    assert emergency_covers([ended, record], bank) is covered
    assert emergency_covers([], bank) is False


def test_as_emergency_suspends_a_published_day_under_its_own_plan() -> None:
    today = make_day()
    waiting = unknown_day(DayStatus.WAITING)
    yasno_emergency = ShownDays(unknown_day(DayStatus.EMERGENCY), planned_today=make_day(off=[]))

    assert as_emergency(ShownDays(today)) == ShownDays(suspended(today), planned_today=today)
    assert as_emergency(ShownDays(waiting)) == ShownDays(suspended(waiting))  # the status only
    assert as_emergency(yasno_emergency) == yasno_emergency  # YASNO's own plan stays
    assert as_emergency(as_emergency(ShownDays(today))) == as_emergency(ShownDays(today))


def test_under_a_channel_emergency_the_light_check_never_says_power_by_the_plan() -> None:
    """Release gate S1: the plan says on at noon, DTEK has no record, but the channel says
    the schedule does not apply: «⚠️ Экстренные отключения», never «🟢 Свет есть»."""
    on_all_day = make_day(off=[])
    noon = NOW.replace(hour=12)
    row = DtekStatus(HOME, DtekMatch.OK, noon, HouseState(), noon, noon)
    record = EmergencyRecord("kyiv", True, "on", EMERGENCY_STARTED, None, "dtek_ua/4601")

    plain = ShownDays(on_all_day)
    overlaid = under_emergency(plain, "right", [record])

    assert power_status(row, plain.today, plain.planned_today, noon).kind is PowerKind.ON
    status = power_status(row, overlaid.today, overlaid.planned_today, noon)
    assert status.kind is PowerKind.EMERGENCY
    assert under_emergency(plain, "right", [replace(record, active=False)]) == plain


async def test_a_pin_under_a_channel_emergency_shows_the_emergency_view(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    await channel_emergency(repo)

    await manager.refresh(CHAT, NOW)

    send, _ = bot.requests
    assert send.text == shown(suspended(today), planned_today=today)
    bot.requests.clear()
    await manager.refresh(CHAT, NOW)  # its hash is of that view
    assert bot.calls == []


async def test_a_dtek_edit_during_a_channel_emergency_keeps_the_emergency_view(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    """Release gate S5: DTEK's line appearing, changing or going away edits the pin, and the
    edit keeps the view of the emergency the channel announced."""
    today = make_day()
    await store(repo, today)
    await channel_emergency(repo)
    await manager.refresh(CHAT, NOW)
    bot.requests.clear()

    await store_dtek(repo)
    await manager.refresh(CHAT, NOW)

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert edit.text == shown(suspended(today), planned_today=today, power_line=ACCIDENT_LINE["ru"])
    bot.requests.clear()
    await manager.refresh(CHAT, NOW)  # render and hash agree: nothing to edit
    assert bot.calls == []

    await store_dtek(repo, Phase.CLOSED)
    await manager.refresh(CHAT, NOW)

    (edit,) = bot.requests
    assert edit.text == shown(suspended(today), planned_today=today)


async def test_the_emergency_view_goes_once_the_channel_emergency_ends(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    await channel_emergency(repo)
    await manager.refresh(CHAT, NOW)
    bot.requests.clear()

    await channel_emergency(repo, active=False)
    await manager.refresh(CHAT, NOW)

    (edit,) = bot.requests
    assert edit.text == shown(today)


async def test_a_channel_emergency_of_the_other_bank_leaves_the_pin_alone(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    await channel_emergency(repo, "left")  # the fixture's address is on the right bank

    await manager.refresh(CHAT, NOW)

    send, _ = bot.requests
    assert send.text == shown(today)


async def test_a_lift_during_a_channel_emergency_carries_the_emergency_view(
    bot, repo: Repo, manager: PinnedManager
) -> None:
    today = make_day()
    await store(repo, today)
    primary, second = await with_addresses(repo, "Робота")
    await channel_emergency(repo)
    await pin_all(bot, manager)
    await manager.adopt(CHAT, await sent(bot), None, PinKind.REFRESH, NOW, address_id=second.id)
    bot.requests.clear()

    assert await manager.lift(CHAT, NOW) is True

    send, _, _ = bot.requests
    assert send.text == text_for(primary, 2, suspended(today), planned_today=today)
    bot.requests.clear()
    await manager.refresh(CHAT, NOW)  # the lifted message's hash is of that view
    assert bot.calls == []
