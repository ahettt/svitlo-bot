"""Handlers fed through `Dispatcher.feed_update` with the mocked bot session and a fake YASNO."""

import asyncio
import itertools
import json
import logging
import string
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.middlewares.base import (
    BaseRequestMiddleware,
    NextRequestMiddlewareType,
)
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters.callback_data import CallbackData
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageReplyMarkup,
    EditMessageText,
    PinChatMessage,
    SendChatAction,
    SendMessage,
    TelegramMethod,
    UnpinChatMessage,
)
from aiogram.types import (
    CallbackQuery,
    Chat,
    InaccessibleMessage,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
    Update,
    User,
)

import svitlo.bot.handlers.address as address_module
import svitlo.bot.handlers.admin as admin_module
import svitlo.bot.handlers.light as light_module
import svitlo.bot.handlers.refresh as refresh_module
import svitlo.bot.handlers.settings as settings_module
import svitlo.bot.handlers.start as start_module
from svitlo.analytics.report import MESSAGE_UNITS, build_report, render_report
from svitlo.bot import keyboards, menu, services
from svitlo.bot.handlers import make_router
from svitlo.bot.handlers.addresses import Full, Gone, Refused, Saved, StartNew, name_input
from svitlo.bot.inputs import InputError
from svitlo.bot.keyboards import (
    AddressBank,
    AddressBankEdit,
    BankEdit,
    BankPick,
    HousePick,
    NoticeBank,
    StreetPick,
)
from svitlo.bot.menu import Act, Context, Input, Menu, Problem, Screen
from svitlo.bot.pinned import PinKind, PinnedManager, address_tag, shown_days
from svitlo.bot.power import power_status, status_line
from svitlo.bot.render import (
    address_name_html,
    format_address,
    render_schedule_message,
    style_for,
    tagged,
    utf16_len,
)
from svitlo.bot.texts import RU, UK, Texts, tx
from svitlo.bot.texts import RU as texts
from svitlo.emergency.dtek_house import DtekRecord, HouseState, OutageClass, Phase
from svitlo.engine.dtek_history import OUTAGE_KEYS, POLL_KEYS
from svitlo.engine.notifier import Notifier
from svitlo.lang import Lang
from svitlo.schedule.model import DayStatus, ScheduleDay, SlotState
from svitlo.sources.http import make_client
from svitlo.sources.yasno import YasnoClient
from svitlo.storage.db import Database
from svitlo.storage.repo import (
    Address,
    Bank,
    DtekMatch,
    DtekStatus,
    EmergencyRecord,
    HistoryEvent,
    HistoryKind,
    Location,
    PinRecord,
    Repo,
    ScheduleMode,
    UserSettings,
)
from svitlo.timeutil import KYIV, SLOTS_PER_DAY

FIXTURES = Path(__file__).parent.parent / "fixtures"
PLANNED = (FIXTURES / "yasno_planned_outages.json").read_bytes()
CHAT = 1001
NOW = datetime(2026, 10, 13, 8, 0, tzinfo=KYIV)
PCHILKY = "вул. Пчілки Олени"


def bank_choices(address_id: int = 1) -> list[list[tuple[str, str]]]:
    """The bank buttons under the confirmation of the address `address_id`."""
    return [
        [
            (texts.BTN_BANK["left"], AddressBank(a=address_id, bank="left").pack()),
            (texts.BTN_BANK["right"], AddressBank(a=address_id, bank="right").pack()),
            (texts.BTN_BANK_UNKNOWN, AddressBank(a=address_id, bank="unknown").pack()),
        ]
    ]


def change_bank(address_id: int = 1) -> list[list[tuple[str, str]]]:
    """«Изменить берег» under the confirmation of the address `address_id`."""
    return [[(texts.BTN_BANK_CHANGE, AddressBankEdit(a=address_id).pack())]]


# A tapped choice: answer, mark it picked, confirm the address, send the schedule, pin it.
PICK_AND_SAVE = [AnswerCallbackQuery, EditMessageText, SendMessage, SendMessage, PinChatMessage]
# Saving an address: the confirmation, then the schedule message, which is pinned.
SAVE = [SendMessage, SendMessage, PinChatMessage]


class YasnoServer:
    """Fake YASNO HTTP API behind `httpx.MockTransport`."""

    def __init__(self) -> None:
        self.streets: dict[str, list[dict[str, Any]]] = {
            "пчілки": [{"id": 450, "value": PCHILKY}],
            "спортивна": [
                {"id": 2059, "value": "пл. Спортивна"},
                {"id": 2194, "value": "вул. Спортивна"},
            ],
            "українки": [{"id": 900, "value": "вул. Українки Лесі"}],
            "лесі": [{"id": 900, "value": "вул. Українки Лесі"}],
            "приймаченко": [{"id": 950, "value": "бул. Приймаченко"}],
        }
        self.houses: dict[int, list[dict[str, Any]]] = {
            450: [{"id": 20596, "value": "1"}, {"id": 20597, "value": "10"}],
            2194: [{"id": 31, "value": "5"}],
            900: [{"id": 41, "value": "5"}],
            950: [{"id": 51, "value": "3"}],
        }
        self.groups: dict[tuple[int, int], dict[str, int]] = {
            (450, 20596): {"group": 57, "subgroup": 1},
            (2194, 31): {"group": 12, "subgroup": 1},
            (900, 41): {"group": 53, "subgroup": 1},
            (950, 51): {"group": 22, "subgroup": 1},
        }
        self.planned: dict[str, Any] = json.loads(PLANNED)
        self.down = False
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            return httpx.Response(503, json={"error": "down"})
        path, params = request.url.path, request.url.params
        if path.endswith("/planned-outages"):
            headers = {"content-type": "application/json", "etag": '"v1"'}
            return httpx.Response(200, json=self.planned, headers=headers)
        if path.endswith("/streets"):
            return httpx.Response(200, json=self.streets.get(params["query"], []))
        if path.endswith("/houses"):
            query = params["query"].casefold()
            houses = self.houses.get(int(params["streetId"]), [])
            return httpx.Response(200, json=[h for h in houses if query in h["value"].casefold()])
        if path.endswith("/group"):
            key = (int(params["streetId"]), int(params["houseId"]))
            if key in self.groups:
                return httpx.Response(200, json=self.groups[key])
            body = json.dumps({"title": "Not Found", "status": 404}).encode()
            return httpx.Response(
                404, content=body, headers={"content-type": "application/problem+json"}
            )
        raise AssertionError(f"unexpected request {request.url}")

    def paths(self, suffix: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith(suffix)]


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
async def repo(tmp_path: Path) -> AsyncIterator[Repo]:
    async with Database(tmp_path / "svitlo.db") as db:
        yield Repo(db)


@pytest.fixture
def server() -> YasnoServer:
    return YasnoServer()


@pytest.fixture
async def yasno(server: YasnoServer) -> AsyncIterator[YasnoClient]:
    async with make_client(transport=httpx.MockTransport(server)) as client:
        yield YasnoClient(client)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    modules = (
        start_module,
        address_module,
        refresh_module,
        settings_module,
        admin_module,
        light_module,
    )
    for module in modules:
        monkeypatch.setattr(module, "now_kyiv", clock)
    return clock


@pytest.fixture
def dp(bot, repo: Repo, yasno: YasnoClient, clock: Clock) -> Dispatcher:
    dispatcher = Dispatcher(repo=repo, yasno=yasno, pinned=PinnedManager(bot, repo))
    dispatcher.include_router(make_router())
    return dispatcher


_ids = itertools.count(1)


def _user(language_code: str | None = "ru", chat_id: int = CHAT) -> User:
    """The test user of the private chat `chat_id`; its Telegram app language is Russian
    unless a test says otherwise."""
    return User(id=chat_id, is_bot=False, first_name="Антон", language_code=language_code)


def _message(
    message_id: int, text: str, language_code: str | None = "ru", chat_id: int = CHAT
) -> Message:
    return Message(
        message_id=message_id,
        date=datetime.now(UTC),
        chat=Chat(id=chat_id, type="private"),
        from_user=_user(language_code, chat_id),
        text=text,
    )


async def send(
    dp: Dispatcher, bot, text: str, language_code: str | None = "ru", chat_id: int = CHAT
) -> None:
    update_id = next(_ids)
    message = _message(update_id, text, language_code, chat_id)
    await dp.feed_update(bot, Update(update_id=update_id, message=message))


async def tap(
    dp: Dispatcher,
    bot,
    data: CallbackData | str,
    message_id: int = 500,
    language_code: str | None = "ru",
    chat_id: int = CHAT,
) -> None:
    """Tap a button with this callback data (or raw data) on the bot's message `message_id`."""
    update_id = next(_ids)
    query = CallbackQuery(
        id=str(update_id),
        from_user=_user(language_code, chat_id),
        chat_instance="test",
        data=data if isinstance(data, str) else data.pack(),
        message=_message(message_id, "…", chat_id=chat_id),
    )
    await dp.feed_update(bot, Update(update_id=update_id, callback_query=query))


def pin_notice(bot) -> Update:
    """«Свiтло закрепил(а) «…»»: the notice message 900 after the bot pinned message 899."""
    chat = Chat(id=CHAT, type="private")
    notice = Message(
        message_id=900,
        date=datetime.now(UTC),
        chat=chat,
        from_user=User(id=bot.id, is_bot=True, first_name="Свiтло"),
        pinned_message=Message(message_id=899, date=datetime.now(UTC), chat=chat, text="…"),
    )
    return Update(update_id=next(_ids), message=notice)


def answer_with_ids(bot, *message_ids: int) -> None:
    """Answer the next `SendMessage` calls with messages of these ids, in order."""
    for message_id in message_ids:
        chat = Chat(id=CHAT, type="private")
        sent = Message(message_id=message_id, date=datetime.now(UTC), chat=chat, text="…")
        bot.add_result_for(SendMessage, result=sent)


def buttons(request: Any) -> list[list[tuple[str, str | None]]]:
    markup = request.reply_markup
    return [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard]


class TelegramEditRule(BaseRequestMiddleware):
    """Telegram's rule in the mocked API: «it is currently only possible to edit messages
    without reply_markup or with inline keyboards» (Bot API, «Updating messages»).

    Editing a message that was sent with the reply keyboard fails as in Telegram, with
    «Bad Request: message can't be edited»; the refused request is recorded too.
    """

    def __init__(self, requests: list[TelegramMethod[Any]]) -> None:
        self._requests = requests
        self._with_reply_keyboard: set[int] = set()

    async def __call__(
        self, make_request: NextRequestMiddlewareType[Any], bot: Bot, method: TelegramMethod[Any]
    ) -> Any:
        if isinstance(method, EditMessageText) and method.message_id in self._with_reply_keyboard:
            self._requests.append(method)
            raise TelegramBadRequest(method, "Bad Request: message can't be edited")
        result = await make_request(bot, method)
        if isinstance(method, SendMessage) and isinstance(method.reply_markup, ReplyKeyboardMarkup):
            self._with_reply_keyboard.add(result.message_id)
        return result


@pytest.fixture(autouse=True)
def telegram_edit_rule(bot) -> None:
    """Every test here runs with `TelegramEditRule`: a flow that edits a message it sent
    with the reply keyboard fails as it would in Telegram."""
    bot.session.middleware(TelegramEditRule(bot.requests))


async def primary_of(repo: Repo, chat_id: int = CHAT) -> Address | None:
    """The chat's primary address, None when it has none."""
    addresses = await repo.addresses_of(chat_id)
    return addresses[0] if addresses else None


async def pin_of(repo: Repo, chat_id: int = CHAT) -> PinRecord | None:
    """The pin of the chat's primary address."""
    address = await primary_of(repo, chat_id)
    return None if address is None else await repo.get_pin(address.id)


# --- /start, /help, «Обновить» without an address -----------------------------


async def test_start_sends_the_address_prompt(
    dp: Dispatcher, bot, repo: Repo, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.bot.handlers.start")

    await send(dp, bot, "/start")

    (answer,) = bot.requests
    assert isinstance(answer, SendMessage)
    assert answer.chat_id == CHAT
    assert texts.ASK_ADDRESS in answer.text
    keyboard = answer.reply_markup
    assert isinstance(keyboard, ReplyKeyboardMarkup)
    assert [b.text for b in keyboard.keyboard[0]] == [texts.BTN_REFRESH, texts.BTN_ADDRESSES]
    assert [b.text for b in keyboard.keyboard[1]] == [texts.BTN_LIGHT, texts.BTN_SETTINGS]
    assert keyboard.is_persistent is True
    assert await repo.get_settings(CHAT) == {"language": "ru"}  # the user is stored
    assert f"chat_id={CHAT}" in caplog.text


async def test_refresh_without_an_address_asks_for_one(
    dp: Dispatcher, bot, server: YasnoServer
) -> None:
    await send(dp, bot, texts.BTN_REFRESH)

    (answer,) = bot.requests_of(SendMessage)
    assert texts.ADDRESS_NEEDED in answer.text
    assert texts.ASK_ADDRESS in answer.text
    assert answer.reply_markup == keyboards.main_menu(texts)
    assert server.requests == []


async def test_start_for_a_known_user_shows_the_address(dp: Dispatcher, bot) -> None:
    await send(dp, bot, "Пчілки 1")
    bot.requests.clear()

    await send(dp, bot, "/start")

    (answer,) = bot.requests
    assert f"{PCHILKY}, 1" in answer.text
    assert "57.1" in answer.text
    assert texts.ASK_ADDRESS not in answer.text


async def test_help(dp: Dispatcher, bot) -> None:
    await send(dp, bot, "/help")

    (answer,) = bot.requests
    assert answer.text == texts.HELP
    assert isinstance(answer.reply_markup, ReplyKeyboardMarkup)


# --- The address flow ---------------------------------------------------------


async def test_address_confirmation_is_followed_by_the_pinned_schedule(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    await send(dp, bot, "/start")
    bot.requests.clear()
    answer_with_ids(bot, 201, 202)

    await send(dp, bot, "Пчілки 1")

    assert bot.calls == SAVE
    confirmation, schedule, pin = bot.requests
    assert "57.1" in confirmation.text
    assert f"{PCHILKY}, 1" in confirmation.text
    assert "Дарницький р-н, левый берег" in confirmation.text
    assert buttons(confirmation) == change_bank(1)
    assert schedule.text.startswith("<b>📅 Сегодня, 13 октября · группа 57.1</b>")
    assert "❌ 09:00–12:30" in schedule.text
    assert "Обновлено: 08:00" in schedule.text
    assert schedule.disable_notification is None  # a reply: with sound
    assert schedule.reply_markup is None  # pinned: Telegram edits it only without a keyboard
    assert (pin.message_id, pin.disable_notification) == (202, True)
    record = await pin_of(repo)
    assert record is not None
    assert (record.message_id, record.heading, record.kind) == (202, "", PinKind.ADDRESS)
    address = await primary_of(repo)
    assert address is not None
    stored = (address.street_label, address.house_label, address.yasno_street_id_hint)
    assert stored == (PCHILKY, "1", 450)
    assert (address.group_key, address.bank) == ("57.1", "left")


async def test_refresh_replies_with_the_schedule_and_pins_the_reply(
    dp: Dispatcher, bot, repo: Repo, server: YasnoServer, clock: Clock
) -> None:
    answer_with_ids(bot, 201, 202)
    await send(dp, bot, "Пчілки 1")  # the confirmation, then the schedule (pinned)
    clock.now = NOW + timedelta(minutes=5)
    server.requests.clear()
    bot.requests.clear()
    answer_with_ids(bot, 203)

    await send(dp, bot, texts.BTN_REFRESH)

    assert bot.calls == [SendMessage, PinChatMessage, UnpinChatMessage]
    reply, pin, unpin = bot.requests
    today = await repo.get_schedule_day("57.1", NOW.date())
    assert today is not None
    label = f"{PCHILKY}, 1"
    assert reply.text == render_schedule_message(
        None, label, today, None, clock.now, style=style_for(UserSettings(language="ru"))
    )
    assert "❌ 09:00–12:30" in reply.text
    assert "Обновлено: 08:05" in reply.text
    assert reply.disable_notification is None
    # No reply keyboard: Telegram edits only messages without one (Bot API, «Updating
    # messages»), and the pinned reply is kept current by edits.
    assert reply.reply_markup is None
    assert (pin.message_id, pin.disable_notification) == (203, True)
    assert unpin.message_id == 202  # the schedule pinned after the confirmation
    record = await pin_of(repo)
    assert (record.message_id, record.heading, record.kind) == (203, "", PinKind.REFRESH)
    assert len(server.paths("/group")) == 1  # the group is looked up again
    (fetch,) = server.paths("/planned-outages")
    assert "if-none-match" not in fetch.headers


async def test_refresh_reply_brings_the_keyboard_and_is_not_pinned_while_the_pin_is_off(
    dp: Dispatcher, bot, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await send(dp, bot, "Пчілки 1")
    (address,) = await repo.addresses_of(CHAT)
    await repo.set_address_pin(CHAT, address.id, False)
    await dp["pinned"].disable(CHAT, address.id)  # as the card's 📌 switch does
    bot.requests.clear()
    adopt = PinnedManager.adopt

    async def pin_switched_on_meanwhile(self: PinnedManager, *args: Any, **kwargs: Any) -> bool:
        await repo.set_address_pin(CHAT, address.id, True)
        return await adopt(self, *args, **kwargs)

    monkeypatch.setattr(PinnedManager, "adopt", pin_switched_on_meanwhile)

    await send(dp, bot, texts.BTN_REFRESH)

    # Never pinned, not even when the pin is switched on while the reply is on its way:
    # with the keyboard Telegram could not edit it.
    assert bot.calls == [SendMessage]
    (reply,) = bot.requests
    assert "❌ 09:00–12:30" in reply.text
    assert reply.reply_markup == keyboards.main_menu(texts)  # never edited, so it can bring it
    assert await repo.get_pin(address.id) is None


async def test_the_pinned_refresh_reply_is_edited_on_changes_and_at_midnight(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    answer_with_ids(bot, 201, 202, 203)
    await send(dp, bot, "Пчілки 1")
    await send(dp, bot, texts.BTN_REFRESH)  # the reply 203 is pinned
    bot.requests.clear()
    midnight = datetime(2026, 10, 14, 0, 0, 30, tzinfo=KYIV)

    await tap(dp, bot, Menu(s=Screen.LOOK, a="marks", v="circle"), message_id=600)
    await dp["pinned"].refresh(CHAT, midnight)  # the midnight run

    # Telegram lets the bot edit the reply because it carries no reply keyboard, so the
    # pinned message stays the reply: no new message, neither on a change nor at midnight.
    assert SendMessage not in bot.calls
    pinned_edits = [r for r in bot.requests_of(EditMessageText) if r.message_id != 600]
    assert [r.message_id for r in pinned_edits] == [203, 203]
    look_change, new_day = pinned_edits
    assert "🔴 09:00–12:30" in look_change.text
    assert new_day.text.startswith(texts.PIN_HEADING_NEUTRAL)
    assert "Сегодня, 14 октября" in new_day.text
    record = await pin_of(repo)
    assert (record.message_id, record.day) == (203, midnight.date())


async def test_refresh_reply_has_the_users_look(dp: Dispatcher, bot, repo: Repo) -> None:
    await send(dp, bot, "Пчілки 1")
    await repo.update_user_settings(CHAT, mark_off="🔴")
    bot.requests.clear()

    await send(dp, bot, texts.BTN_REFRESH)

    reply = bot.requests_of(SendMessage)[0]
    assert "🔴 09:00–12:30" in reply.text


def publish_tomorrow(server: YasnoServer) -> None:
    """Make YASNO answer with a published tomorrow for group 57.1 (outage 00:00–12:00)."""
    tomorrow = server.planned["57.1"]["tomorrow"]
    tomorrow["status"] = "ScheduleApplies"
    tomorrow["slots"] = [
        {"start": 0, "end": 720, "type": "Definite"},
        {"start": 720, "end": 1440, "type": "NotPlanned"},
    ]


async def test_the_schedule_after_the_confirmation_carries_published_tomorrow(
    dp: Dispatcher, bot, repo: Repo, server: YasnoServer
) -> None:
    publish_tomorrow(server)
    await send(dp, bot, "/start")
    bot.requests.clear()

    await send(dp, bot, "Пчілки 1")

    assert bot.calls == SAVE  # no separate tomorrow message
    confirmation, schedule, _ = bot.requests
    assert "57.1" in confirmation.text
    today_at = schedule.text.index("Сегодня, 13 октября · группа 57.1")
    assert today_at < schedule.text.index("Завтра, 14 октября · группа 57.1")
    off = texts.RANGE_OFF.format(start="00:00", end="12:00")
    on = texts.RANGE_ON.format(start="12:00", end="24:00")
    assert f"{off}\n{on}" in schedule.text
    assert schedule.reply_markup is None


async def test_tomorrow_published_by_the_registration_fetch_comes_once(
    bot, repo: Repo, yasno: YasnoClient, server: YasnoServer, clock: Clock
) -> None:
    pinned = PinnedManager(bot, repo)
    notifier = Notifier(bot, repo, pinned)

    async def on_change(old: ScheduleDay | None, new: ScheduleDay) -> None:
        await notifier.schedule_changed(old, new, clock.now)

    dispatcher = Dispatcher(repo=repo, yasno=yasno, pinned=pinned, on_schedule_change=on_change)
    dispatcher.include_router(make_router())
    await services.fetch_schedule(yasno, repo, NOW - timedelta(hours=1))  # tomorrow WAITING
    publish_tomorrow(server)
    bot.requests.clear()

    await send(dispatcher, bot, "Пчілки 1")

    sent = bot.requests_of(SendMessage)
    assert [r.chat_id for r in sent if "Завтра, 14 октября" in r.text] == [CHAT]
    assert not any(texts.TOMORROW_PUBLISHED in r.text for r in sent)


async def test_refresh_reports_a_changed_group(
    dp: Dispatcher, bot, repo: Repo, server: YasnoServer, clock: Clock
) -> None:
    await send(dp, bot, "Пчілки 1")
    server.groups[(450, 20596)] = {"group": 53, "subgroup": 1}
    clock.now = NOW + timedelta(hours=1)
    bot.requests.clear()

    await send(dp, bot, texts.BTN_REFRESH)

    assert bot.calls == [SendMessage, PinChatMessage, UnpinChatMessage]
    reply = bot.requests_of(SendMessage)[0]
    assert reply.text.startswith("🔁 Группа вашего адреса изменилась: 57.1 → 53.1\n\n")
    assert "группа 53.1" in reply.text
    assert (await primary_of(repo)).group_key == "53.1"
    record = await pin_of(repo)  # the reply is pinned now: the new group's schedule
    assert (record.kind, record.heading) == (PinKind.REFRESH, "")  # the note is not kept


async def test_refresh_with_yasno_down_shows_the_stored_schedule(
    dp: Dispatcher, bot, server: YasnoServer, clock: Clock
) -> None:
    await send(dp, bot, "Пчілки 1")
    server.down = True
    clock.now = NOW + timedelta(hours=1)
    bot.requests.clear()

    await send(dp, bot, texts.BTN_REFRESH)

    reply = bot.requests_of(SendMessage)[0]
    assert reply.text.startswith(texts.REFRESH_FAILED + "\n\n")
    assert "❌ 09:00–12:30" in reply.text
    assert "Обновлено: 08:00" in reply.text  # when the shown data was fetched
    assert PinChatMessage in bot.calls


async def test_several_streets_are_offered_as_buttons(
    dp: Dispatcher, bot, repo: Repo, server: YasnoServer
) -> None:
    await send(dp, bot, "Спортивна 5")

    (choice,) = bot.requests
    assert texts.CHOOSE_STREET in choice.text
    assert buttons(choice) == [
        [("пл. Спортивна", StreetPick(id=2059).pack())],
        [("вул. Спортивна", StreetPick(id=2194).pack())],
    ]
    assert server.paths("/houses") == []
    bot.requests.clear()

    await tap(dp, bot, StreetPick(id=2194), message_id=777)

    assert bot.calls == PICK_AND_SAVE
    picked = bot.requests[1]
    assert (picked.message_id, picked.reply_markup) == (777, None)
    assert "вул. Спортивна" in picked.text
    address = await primary_of(repo)
    assert (address.street_label, address.house_label, address.group_key) == (
        "вул. Спортивна",
        "5",
        "12.1",
    )


async def test_street_without_house_asks_for_the_number(dp: Dispatcher, bot, repo: Repo) -> None:
    await send(dp, bot, "Пчілки")

    (question,) = bot.requests
    assert PCHILKY in question.text
    bot.requests.clear()

    await send(dp, bot, "1")

    assert bot.calls == SAVE
    assert (await primary_of(repo)).house_label == "1"


async def test_close_houses_are_offered_and_picked(
    dp: Dispatcher, bot, repo: Repo, server: YasnoServer
) -> None:
    server.houses[450] = [
        {"id": 1, "value": "1А"},
        {"id": 2, "value": "1Б"},
        {"id": 3, "value": "10"},
    ]
    server.groups[(450, 1)] = {"group": 57, "subgroup": 1}

    await send(dp, bot, "Пчілки 1")

    (choice,) = bot.requests
    assert buttons(choice) == [[("1А", HousePick(id=1).pack()), ("1Б", HousePick(id=2).pack())]]
    bot.requests.clear()

    await tap(dp, bot, HousePick(id=1))

    assert bot.calls == PICK_AND_SAVE
    address = await primary_of(repo)
    assert (address.house_label, address.group_key) == ("1А", "57.1")


async def test_unknown_house_says_so(dp: Dispatcher, bot, repo: Repo) -> None:
    await send(dp, bot, "Пчілки 7")

    (answer,) = bot.requests
    assert "«7»" in answer.text
    assert await primary_of(repo) is None


async def test_unknown_street_gives_a_hint(dp: Dispatcher, bot) -> None:
    await send(dp, bot, "Абырвалг 1")

    (answer,) = bot.requests
    assert answer.text == texts.STREET_NOT_FOUND


async def test_russian_street_name_offers_the_ukrainian_street(
    dp: Dispatcher, bot, repo: Repo, server: YasnoServer
) -> None:
    server.streets["олени"] = [{"id": 450, "value": PCHILKY}]

    await send(dp, bot, "Пчилки 1")

    (choice,) = bot.requests
    assert choice.text == "Не нашёл «Пчилки». Возможно, вы имели в виду:"
    assert buttons(choice) == [[(PCHILKY, StreetPick(id=450).pack())]]
    assert server.paths("/houses") == []
    bot.requests.clear()

    await tap(dp, bot, StreetPick(id=450))

    assert bot.calls == PICK_AND_SAVE
    address = await primary_of(repo)
    assert (address.street_label, address.house_label, address.group_key) == (PCHILKY, "1", "57.1")


async def test_suggestion_header_escapes_the_typed_text(
    dp: Dispatcher, bot, server: YasnoServer
) -> None:
    server.streets["олени"] = [{"id": 450, "value": PCHILKY}]

    await send(dp, bot, "<Пчилки> 1")

    (choice,) = bot.requests
    assert choice.text.startswith("Не нашёл «&lt;Пчилки&gt;».")


async def test_yasno_down_during_the_search(dp: Dispatcher, bot, server: YasnoServer) -> None:
    server.down = True

    await send(dp, bot, "Пчілки 1")

    (answer,) = bot.requests
    assert answer.text == texts.SOURCE_DOWN
    assert answer.reply_markup == keyboards.main_menu(texts)


@pytest.mark.parametrize(
    ("text", "reply"),
    [
        ("Пчілки", texts.ASK_HOUSE.format(street=PCHILKY)),
        ("Пчілки 7", texts.HOUSE_NOT_FOUND.format(street=PCHILKY, house="7")),
        ("Пчілки 10", texts.GROUP_NOT_FOUND.format(address=f"{PCHILKY}, 10")),  # YASNO: 404
        ("Абырвалг 1", texts.STREET_NOT_FOUND),
        ("12", f"{texts.ADDRESS_NOT_UNDERSTOOD} {texts.ASK_ADDRESS}"),
    ],
    ids=["ask-house", "no-house", "no-group", "no-street", "not-understood"],
)
async def test_address_prompts_and_errors_bring_the_reply_keyboard(
    dp: Dispatcher, bot, text: str, reply: str
) -> None:
    await send(dp, bot, text)

    (answer,) = bot.requests
    assert answer.text == reply
    assert answer.reply_markup == keyboards.main_menu(texts)  # e.g. the «⚙️ Настройки» button


async def test_a_house_number_prompt_after_a_street_choice_brings_the_reply_keyboard(
    dp: Dispatcher, bot
) -> None:
    await send(dp, bot, "Спортивна")
    bot.requests.clear()

    await tap(dp, bot, StreetPick(id=2194))

    question = bot.requests_of(SendMessage)[0]
    assert question.text == texts.ASK_HOUSE.format(street="вул. Спортивна")
    assert question.reply_markup == keyboards.main_menu(texts)


async def test_stale_street_button(dp: Dispatcher, bot) -> None:
    await tap(dp, bot, StreetPick(id=450))

    (answer,) = bot.requests
    assert isinstance(answer, AnswerCallbackQuery)
    assert (answer.text, answer.show_alert) == (texts.STALE_CHOICE, True)


@pytest.mark.parametrize("lang", ["uk", "ru"])
async def test_change_address_button_changes_the_only_address_in_place(
    dp: Dispatcher, bot, repo: Repo, lang: Lang
) -> None:
    """Old keyboards still send «📍 Изменить адрес» (or «📍 Змінити адресу»)."""
    await send(dp, bot, "Пчілки 1")
    (before,) = await repo.addresses_of(CHAT)
    pin = await repo.get_pin(before.id)
    bot.requests.clear()

    await send(dp, bot, tx(lang).BTN_CHANGE_ADDRESS)
    (prompt,) = bot.requests
    assert prompt.text == texts.ASK_ADDRESS  # one address: the prompt names nothing
    assert prompt.reply_markup == keyboards.main_menu(texts)
    bot.requests.clear()

    await send(dp, bot, "вул. Українки Лесі 5")

    (after,) = await repo.addresses_of(CHAT)
    assert after.street_label == "вул. Українки Лесі"
    assert (after.id, after.position, after.name, after.notify, after.pin) == (
        before.id,
        before.position,
        None,
        True,
        True,
    )
    assert (await repo.get_pin(after.id)).message_id > pin.message_id  # its new schedule


async def test_other_text_does_not_change_a_saved_address(dp: Dispatcher, bot, repo: Repo) -> None:
    await send(dp, bot, "Пчілки 1")
    bot.requests.clear()

    await send(dp, bot, "Спортивна 5")

    (answer,) = bot.requests
    assert answer.text == texts.OTHER_TEXT
    assert answer.reply_markup == keyboards.main_menu(texts)
    assert (await primary_of(repo)).street_label == PCHILKY


async def test_the_bots_pin_notice_is_deleted_without_touching_the_address_flow(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    await send(dp, bot, "вул. Українки Лесі 5")  # the first address
    await send(dp, bot, texts.BTN_CHANGE_ADDRESS)  # waiting for an address now
    bot.requests.clear()

    await dp.feed_update(bot, pin_notice(bot))

    (delete,) = bot.requests
    assert isinstance(delete, DeleteMessage)
    assert (delete.chat_id, delete.message_id) == (CHAT, 900)

    await send(dp, bot, "Пчілки 1")  # still the address flow: searched, not OTHER_TEXT

    assert (await primary_of(repo)).street_label == PCHILKY


# --- The bank -----------------------------------------------------------------


async def test_uncertain_bank_is_asked_and_the_choice_stored(
    dp: Dispatcher, bot, repo: Repo, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.bot.services")
    await send(dp, bot, "вул. Українки Лесі 5")

    confirmation, _ = bot.requests_of(SendMessage)  # the schedule follows it
    assert "53.1" in confirmation.text
    assert "Левый или правый берег?" in confirmation.text
    assert buttons(confirmation) == bank_choices(1)
    assert (await primary_of(repo)).bank is None
    bot.requests.clear()

    await tap(dp, bot, AddressBank(a=1, bank="right"))

    assert (await primary_of(repo)).bank == "right"
    assert bot.calls == [AnswerCallbackQuery, EditMessageText]
    edited = bot.requests[1]
    assert "53.1" in edited.text
    assert "Берег: правый" in edited.text
    assert "Левый или правый берег?" not in edited.text
    assert buttons(edited) == change_bank(1)
    assert "'вул. Українки Лесі'" in caplog.text
    assert "-> right" in caplog.text


async def test_weak_bank_match_preselects_the_suggestion(dp: Dispatcher, bot, repo: Repo) -> None:
    await send(dp, bot, "Приймаченко 3")

    confirmation, _ = bot.requests_of(SendMessage)  # the schedule follows it
    assert "Похоже, это правый берег (Печерський р-н)" in confirmation.text
    assert buttons(confirmation) == [
        [(texts.BTN_BANK_YES.format(bank="правый"), AddressBank(a=1, bank="right").pack())],
        [
            (texts.BTN_BANK["left"], AddressBank(a=1, bank="left").pack()),
            (texts.BTN_BANK_UNKNOWN, AddressBank(a=1, bank="unknown").pack()),
        ],
    ]
    assert (await primary_of(repo)).bank is None

    await tap(dp, bot, AddressBank(a=1, bank="right"))

    assert (await primary_of(repo)).bank == "right"


async def test_change_bank_then_dont_know(dp: Dispatcher, bot, repo: Repo) -> None:
    await send(dp, bot, "Пчілки 1")
    bot.requests.clear()

    await tap(dp, bot, AddressBankEdit(a=1), message_id=321)

    assert bot.calls == [AnswerCallbackQuery, EditMessageReplyMarkup]
    edit = bot.requests[1]
    assert edit.message_id == 321
    assert buttons(edit) == bank_choices(1)
    bot.requests.clear()

    await tap(dp, bot, AddressBank(a=1, bank="unknown"), message_id=321)

    assert (await primary_of(repo)).bank is None
    edited = bot.requests_of(EditMessageText)[0]
    assert texts.BANK_UNSET in edited.text


async def test_bank_button_without_an_address(dp: Dispatcher, bot) -> None:
    await tap(dp, bot, BankPick(bank="left"))

    (answer,) = bot.requests
    assert isinstance(answer, AnswerCallbackQuery)
    assert answer.show_alert is True


# --- Several addresses: the flow's target and name, address-bound bank buttons -------

LESI = "вул. Українки Лесі"
PRYIMACHENKO = "бул. Приймаченко"
WORK = "💼 Работа"
OTHER_CHAT = 2002


async def add_address(
    repo: Repo,
    chat_id: int,
    street_id: int,
    street: str,
    house: str,
    group: str,
    *,
    name: str | None = None,
    bank: Bank | None = None,
    notify: bool = True,
    pin: bool = True,
) -> Address:
    """Store an address of `chat_id` (and its user, in Russian) through the Repo API."""
    await repo.add_user(chat_id, NOW, language="ru")
    location = Location(street, house, street_id, group, bank, NOW)
    stored = await repo.add_address(chat_id, location, name=name, notify=notify, pin=pin)
    assert stored is not None
    return stored


async def two_addresses(repo: Repo) -> tuple[Address, Address]:
    """The primary «вул. Українки Лесі 5», then «бул. Приймаченко 3» named «💼 Работа»
    with its notifications and pin off."""
    primary = await add_address(repo, CHAT, 900, LESI, "5", "53.1")
    second = await add_address(
        repo, CHAT, 950, PRYIMACHENKO, "3", "22.1", name=WORK, notify=False, pin=False
    )
    return primary, second


async def start_flow(dp: Dispatcher, bot, **kwargs: Any) -> SendMessage:
    """Start the address flow as a caller of `ask_address` does, and return its prompt."""
    state = dp.fsm.get_context(bot, chat_id=CHAT, user_id=CHAT)
    await address_module.ask_address(_message(next(_ids), "…").as_(bot), state, texts, **kwargs)
    prompt = bot.requests[-1]
    bot.requests.clear()
    return prompt


def flow_state(dp: Dispatcher, bot) -> Any:
    return dp.fsm.get_context(bot, chat_id=CHAT, user_id=CHAT)


@pytest.mark.parametrize(
    "step",
    [
        "street-choices",
        "suggestions",
        "need-house",
        "house-choices",
        "house-not-found",
        "group-not-found",
        "no-streets",
        "need-input",
        "unavailable",
    ],
)
async def test_an_edit_keeps_its_target_through_every_step(
    dp: Dispatcher, bot, repo: Repo, server: YasnoServer, step: str
) -> None:
    primary, second = await two_addresses(repo)
    await start_flow(dp, bot, target=second.id)
    street = PCHILKY

    match step:
        case "street-choices":
            await send(dp, bot, "Спортивна 5")
            await tap(dp, bot, StreetPick(id=2194))
            street = "вул. Спортивна"
        case "suggestions":
            server.streets["олени"] = [{"id": 450, "value": PCHILKY}]
            await send(dp, bot, "Пчилки 1")
            await tap(dp, bot, StreetPick(id=450))
        case "need-house":
            await send(dp, bot, "Пчілки")
            await send(dp, bot, "1")
        case "house-choices":
            await send(dp, bot, "Пчілки 1Б")  # no 1Б: the houses numbered 1 are offered
            await tap(dp, bot, HousePick(id=20596))
        case "house-not-found":
            await send(dp, bot, "Пчілки 7")
            await send(dp, bot, "1")
        case "group-not-found":
            await send(dp, bot, "Пчілки 10")  # YASNO: 404
            await send(dp, bot, "1")
        case "no-streets":
            await send(dp, bot, "Абырвалг 1")
            await send(dp, bot, "Пчілки 1")
        case "need-input":
            await send(dp, bot, "12")
            await send(dp, bot, "Пчілки 1")
        case "unavailable":
            server.down = True
            await send(dp, bot, "Пчілки 1")
            server.down = False
            await send(dp, bot, "Пчілки 1")

    assert await flow_state(dp, bot).get_state() is None  # saved
    stored_primary, stored = await repo.addresses_of(CHAT)
    assert stored_primary == primary
    assert (stored.id, stored.position, stored.name) == (second.id, second.position, WORK)
    assert (stored.notify, stored.pin) == (False, False)
    assert stored.street_label == street


async def test_an_address_deleted_during_its_edit_is_not_added_back(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    primary, second = await two_addresses(repo)
    await start_flow(dp, bot, target=second.id)
    await send(dp, bot, "Пчілки")
    await repo.delete_address(CHAT, second.id)
    bot.requests.clear()

    await send(dp, bot, "1")

    (answer,) = bot.requests
    assert answer.text == texts.ADDRESS_GONE
    assert answer.reply_markup == keyboards.main_menu(texts)
    assert await repo.addresses_of(CHAT) == [primary]
    assert await flow_state(dp, bot).get_state() is None


async def test_a_stale_street_button_in_a_chat_with_addresses_starts_nothing(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    primary = await add_address(repo, CHAT, 900, LESI, "5", "53.1")

    await tap(dp, bot, StreetPick(id=450))

    (answer,) = bot.requests
    assert isinstance(answer, AnswerCallbackQuery)
    assert (answer.text, answer.show_alert) == (texts.STALE_LIST, True)
    assert await flow_state(dp, bot).get_state() is None
    bot.requests.clear()

    await send(dp, bot, "Пчілки 1")

    (reply,) = bot.requests
    assert reply.text == texts.OTHER_TEXT
    assert await repo.addresses_of(CHAT) == [primary]


@pytest.mark.parametrize("waiting", ["address", "house"])
async def test_a_flow_without_a_target_is_stopped_in_a_chat_with_addresses(
    dp: Dispatcher, bot, repo: Repo, server: YasnoServer, waiting: str
) -> None:
    primary = await add_address(repo, CHAT, 900, LESI, "5", "53.1")
    state = flow_state(dp, bot)
    if waiting == "address":
        await state.set_state(address_module.AddressForm.address)
    else:
        await state.set_state(address_module.AddressForm.house)  # a street, but no target
        await state.set_data({address_module._STREET: [450, PCHILKY]})

    await send(dp, bot, "Пчілки 1" if waiting == "address" else "1")

    (answer,) = bot.requests
    assert answer.text == texts.STALE_FLOW
    assert answer.reply_markup == keyboards.main_menu(texts)
    assert await state.get_state() is None
    assert await repo.addresses_of(CHAT) == [primary]
    assert server.requests == []  # never searched


async def test_a_flow_without_a_target_saves_a_first_address_with_the_default_name(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    await flow_state(dp, bot).set_state(address_module.AddressForm.address)  # no data

    await send(dp, bot, "Пчілки 1")

    assert bot.calls == SAVE
    (address,) = await repo.addresses_of(CHAT)
    assert (address.name, address.position, address.street_label) == (None, 1, PCHILKY)


async def test_a_new_address_at_the_limit_is_refused(dp: Dispatcher, bot, repo: Repo) -> None:
    for house in ("2", "3", "4", "5", "6"):
        name = None if house == "2" else f"№{house}"
        await add_address(repo, CHAT, 450, PCHILKY, house, "57.1", name=name)
    await start_flow(dp, bot, target=services.NEW, name="Дача")

    await send(dp, bot, "Пчілки 1")

    (answer,) = bot.requests
    assert answer.text == texts.ADDRESSES_FULL.format(count=5)
    assert answer.reply_markup == keyboards.main_menu(texts)
    assert len(await repo.addresses_of(CHAT)) == 5
    assert await flow_state(dp, bot).get_state() is None


async def test_a_building_saved_twice_is_refused_and_the_flow_waits(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    await add_address(repo, CHAT, 450, PCHILKY, "1", "57.1", pin=False)  # no pin to re-tag
    await start_flow(dp, bot, target=services.NEW, name=WORK)

    await send(dp, bot, "Пчілки 1")

    (answer,) = bot.requests
    assert answer.text == texts.ADDRESS_DUPLICATE.format(name=address_name_html(None, texts))
    assert texts.ADDRESS_NAME_DEFAULT in answer.text  # a Russian user reads «🏠 Дом»
    assert answer.reply_markup == keyboards.main_menu(texts)
    state = flow_state(dp, bot)
    assert await state.get_state() == address_module.AddressForm.address.state
    bot.requests.clear()

    await send(dp, bot, "Приймаченко 3")  # another building: the new address and its name

    assert bot.calls == SAVE
    assert [a.name for a in await repo.addresses_of(CHAT)] == [None, WORK]


async def test_a_new_address_whose_name_was_taken_meanwhile_is_refused(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    primary = await add_address(repo, CHAT, 900, LESI, "5", "53.1")
    await start_flow(dp, bot, target=services.NEW, name=WORK)
    await repo.rename_address(CHAT, primary.id, "💼 работа")

    await send(dp, bot, "Пчілки 1")

    (answer,) = bot.requests
    assert answer.text == f"{RU.NAME_TAKEN}\n{RU.STALE_FLOW}"
    assert await flow_state(dp, bot).get_state() is None
    assert [a.id for a in await repo.addresses_of(CHAT)] == [primary.id]


@pytest.mark.parametrize(
    ("kwargs", "intro"),
    [
        ({"target": services.NEW}, None),  # a first address: the default name, unnamed
        (
            {"target": services.NEW, "name": 'Квартира "мамы"'},
            texts.ASK_ADDRESS_NEW.format(name=address_name_html('Квартира "мамы"', texts)),
        ),
        ({"target": 7}, None),  # the only address: the prompt names nothing
        ({"target": 7, "editing": "Дача"}, texts.ASK_ADDRESS_EDIT.format(name="Дача")),
    ],
    ids=["first", "new-named", "edit-only-address", "edit-named"],
)
async def test_the_address_prompt_names_a_new_or_changed_address(
    dp: Dispatcher, bot, kwargs: dict[str, Any], intro: str | None
) -> None:
    prompt = await start_flow(dp, bot, **kwargs)

    expected = texts.ASK_ADDRESS if intro is None else f"{intro}\n\n{texts.ASK_ADDRESS}"
    assert prompt.text == expected
    assert prompt.reply_markup == keyboards.main_menu(texts)


async def test_the_new_address_prompt_and_confirmation_name_it(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    await add_address(repo, CHAT, 900, LESI, "5", "53.1", pin=False)  # no pin to re-tag
    name = address_name_html(WORK, texts)

    prompt = await start_flow(dp, bot, target=services.NEW, name=WORK)
    await send(dp, bot, "Пчілки 1")

    assert prompt.text == f"{texts.ASK_ADDRESS_NEW.format(name=name)}\n\n{texts.ASK_ADDRESS}"
    assert bot.calls == SAVE
    confirmation = bot.requests[0]
    saved = texts.ADDRESS_SAVED_NAMED.format(name=name, address=f"{PCHILKY}, 1", group="57.1")
    districts = texts.DISTRICT.format(names="Дарницький")
    bank = texts.BANK_DETECTED.format(districts=districts, bank=texts.BANK_NAMES["left"])
    assert confirmation.text == f"{saved}\n{bank}"
    assert buttons(confirmation) == change_bank(2)


async def test_confirmation_bank_buttons_change_that_address_only(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    primary, second = await two_addresses(repo)

    await tap(dp, bot, AddressBank(a=second.id, bank="right"), message_id=321)

    assert bot.calls == [AnswerCallbackQuery, EditMessageText]
    answer, edited = bot.requests
    assert answer.text == texts.BANK_SAVED
    name = address_name_html(WORK, texts)
    saved = texts.ADDRESS_SAVED_NAMED.format(name=name, address=f"{PRYIMACHENKO}, 3", group="22.1")
    assert edited.text == f"{saved}\n{texts.BANK_SET.format(bank=texts.BANK_NAMES['right'])}"
    assert buttons(edited) == change_bank(second.id)
    assert (await repo.get_address(CHAT, second.id)).bank == "right"
    assert await repo.get_address(CHAT, primary.id) == primary
    bot.requests.clear()

    await tap(dp, bot, AddressBankEdit(a=second.id), message_id=321)

    assert bot.calls == [AnswerCallbackQuery, EditMessageReplyMarkup]
    assert buttons(bot.requests[1]) == bank_choices(second.id)


async def test_address_bank_buttons_of_another_chat_get_address_gone(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    theirs = await add_address(repo, OTHER_CHAT, 900, LESI, "5", "53.1")
    await add_address(repo, CHAT, 450, PCHILKY, "1", "57.1")

    await tap(dp, bot, AddressBank(a=theirs.id, bank="right"))
    await tap(dp, bot, AddressBankEdit(a=theirs.id))

    assert bot.calls == [AnswerCallbackQuery, AnswerCallbackQuery]
    for answer in bot.requests:
        assert (answer.text, answer.show_alert) == (texts.ADDRESS_GONE, True)
    assert await repo.addresses_of(OTHER_CHAT) == [theirs]


@pytest.mark.parametrize("count", [0, 1, 2])
async def test_legacy_bank_buttons_act_on_the_only_address(
    dp: Dispatcher, bot, repo: Repo, count: int
) -> None:
    if count:
        await add_address(repo, CHAT, 900, LESI, "5", "53.1")
    if count == 2:
        await add_address(repo, CHAT, 950, PRYIMACHENKO, "3", "22.1", name=WORK)

    await tap(dp, bot, BankPick(bank="right"), message_id=321)
    await tap(dp, bot, BankEdit(), message_id=321)

    if count == 1:
        assert bot.calls == [
            AnswerCallbackQuery,
            EditMessageText,
            AnswerCallbackQuery,
            EditMessageReplyMarkup,
        ]
        answer, edited, _, edit = bot.requests
        assert answer.text == texts.BANK_SAVED
        saved = texts.ADDRESS_SAVED.format(address=f"{LESI}, 5", group="53.1")
        assert edited.text == f"{saved}\n{texts.BANK_SET.format(bank=texts.BANK_NAMES['right'])}"
        assert buttons(edited) == change_bank(1)
        assert buttons(edit) == bank_choices(1)
        assert (await repo.get_address(CHAT, 1)).bank == "right"
        return
    alert = texts.ADDRESS_NEEDED if count == 0 else texts.CHOOSE_ADDRESS_FIRST
    assert bot.calls == [AnswerCallbackQuery, AnswerCallbackQuery]
    for answer in bot.requests:
        assert (answer.text, answer.show_alert) == (alert, True)
    assert [a.bank for a in await repo.addresses_of(CHAT)] == [None] * count


@pytest.mark.parametrize(("choice", "stored"), [("left", "left"), ("unknown", None)])
async def test_a_notice_bank_button_stores_the_bank_and_keeps_the_notice(
    dp: Dispatcher, bot, repo: Repo, choice: str, stored: str | None
) -> None:
    address = await add_address(repo, CHAT, 900, LESI, "5", "53.1", bank="right")

    await tap(dp, bot, NoticeBank(a=address.id, bank=choice), message_id=700)

    assert bot.calls == [AnswerCallbackQuery, EditMessageReplyMarkup]  # no EditMessageText
    answer, edit = bot.requests
    assert answer.text == texts.BANK_SAVED
    assert (edit.message_id, edit.reply_markup) == (700, None)  # only the buttons go
    assert (await repo.get_address(CHAT, address.id)).bank == stored


async def test_a_notice_bank_button_for_a_missing_address_alerts(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    address = await add_address(repo, CHAT, 900, LESI, "5", "53.1")
    await repo.delete_address(CHAT, address.id)

    await tap(dp, bot, NoticeBank(a=address.id, bank="left"), message_id=700)

    (answer,) = bot.requests
    assert (answer.text, answer.show_alert) == (texts.ADDRESS_GONE, True)


# --- Settings -----------------------------------------------------------------


def menu_rows(request: Any) -> list[list[tuple[str, Menu]]]:
    """The menu buttons of a sent or edited message, as (label, callback) rows."""
    markup = request.reply_markup
    return [[(b.text, Menu.unpack(b.callback_data)) for b in row] for row in markup.inline_keyboard]


def drawn(
    screen: Screen,
    settings: UserSettings | None = None,
    addresses: tuple[Address, ...] = (),
    param: str = "",
    note: str | None = None,
) -> tuple[str, InlineKeyboardMarkup | None]:
    """What the menu draws for `screen` (defaults: a Russian user with no changed settings,
    no address)."""
    settings = settings or UserSettings(language="ru")
    return menu.render(screen, Context(settings, addresses=addresses, param=param, note=note))


@pytest.mark.parametrize(
    "text", ["/settings", texts.BTN_SETTINGS, "настройки", "Меню", "settings!", "⚙️ Налаштування"]
)
async def test_settings_open_the_main_screen(dp: Dispatcher, bot, repo: Repo, text: str) -> None:
    await send(dp, bot, text)

    (answer,) = bot.requests
    assert isinstance(answer, SendMessage)
    assert (answer.text, answer.reply_markup) == drawn(Screen.MAIN)
    assert await repo.get_settings(CHAT) is None  # opening the menu stores nothing


async def test_the_main_screen_sums_up_the_saved_address(dp: Dispatcher, bot, repo: Repo) -> None:
    await send(dp, bot, "Пчілки 1")
    bot.requests.clear()

    await send(dp, bot, "меню")

    (answer,) = bot.requests
    assert answer.text == drawn(Screen.MAIN, addresses=tuple(await repo.addresses_of(CHAT)))[0]
    assert f"📍 Адрес: {PCHILKY}, 1 · группа 57.1" in answer.text


async def test_settings_words_during_the_address_flow_are_not_searched(
    dp: Dispatcher, bot, repo: Repo, server: YasnoServer
) -> None:
    await send(dp, bot, "/start")
    bot.requests.clear()

    await send(dp, bot, "Настройки")

    (answer,) = bot.requests
    assert answer.text == drawn(Screen.MAIN)[0]
    assert server.requests == []  # not searched as a street

    await send(dp, bot, "Пчілки 1")  # the address flow goes on

    assert (await primary_of(repo)).street_label == PCHILKY


async def test_settings_button_after_a_street_choice_opens_settings(
    dp: Dispatcher, bot, server: YasnoServer
) -> None:
    await send(dp, bot, "Пчілки")  # waiting for the house number
    server.requests.clear()
    bot.requests.clear()

    await send(dp, bot, texts.BTN_SETTINGS)

    (answer,) = bot.requests
    assert answer.text == drawn(Screen.MAIN)[0]
    assert server.requests == []


async def test_navigation_edits_the_menu_in_place(dp: Dispatcher, bot, repo: Repo) -> None:
    await tap(dp, bot, Menu(s=Screen.REMIND), message_id=600)

    assert bot.calls == [AnswerCallbackQuery, EditMessageText]
    answer, edited = bot.requests
    assert answer.text is None
    assert edited.message_id == 600
    assert (edited.text, edited.reply_markup) == drawn(Screen.REMIND)
    assert await repo.get_settings(CHAT) is None


async def test_a_picked_value_is_stored_and_its_section_shown(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    await tap(dp, bot, Menu(s=Screen.REMIND, a="roff", v="15"), message_id=600)

    answer, edited = bot.requests
    assert answer.text == texts.SETTINGS_SAVED
    stored = await repo.get_user_settings(CHAT)
    assert (stored.remind_off, stored.remind_on) == (15, 30)
    assert edited.message_id == 600
    assert (edited.text, edited.reply_markup) == drawn(Screen.REMIND, stored)
    assert menu_rows(edited)[0] == [
        ("Перед отключением: 15 мин ›", Menu(s=Screen.REMIND_PICK, v="off"))
    ]


async def test_tapping_the_current_value_again_is_harmless(dp: Dispatcher, bot, repo: Repo) -> None:
    bot.add_result_for(
        EditMessageText,
        ok=False,
        error_code=400,
        description="Bad Request: message is not modified: specified new message content "
        "and reply markup are exactly the same",
    )

    await tap(dp, bot, Menu(s=Screen.REMIND, a="roff", v="30"))

    assert bot.calls == [AnswerCallbackQuery, EditMessageText]
    assert await repo.get_settings(CHAT) is None  # nothing changed, so nothing written


async def test_a_forged_value_is_refused_and_nothing_stored(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    await tap(dp, bot, Menu(s=Screen.REMIND, a="roff", v="7"))

    (answer,) = bot.requests
    assert isinstance(answer, AnswerCallbackQuery)
    assert (answer.text, answer.show_alert) == (texts.SETTINGS_INVALID, True)
    assert await repo.get_settings(CHAT) is None  # nothing stored, not even a user row


async def test_a_button_on_an_inaccessible_message_asks_to_reopen(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    query = CallbackQuery(
        id="1",
        from_user=_user(),
        chat_instance="test",
        data=Menu(s=Screen.REMIND, a="roff", v="15").pack(),
        message=InaccessibleMessage(chat=Chat(id=CHAT, type="private"), message_id=600),
    )

    await dp.feed_update(bot, Update(update_id=next(_ids), callback_query=query))

    (answer,) = bot.requests
    assert (answer.text, answer.show_alert) == (texts.MENU_UNAVAILABLE, True)
    assert await repo.get_settings(CHAT) is None


async def test_custom_minutes_are_typed_and_mistakes_explained(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    await send(dp, bot, "Пчілки 1")
    bot.requests.clear()
    await tap(dp, bot, Menu(s=Screen.INPUT, v="ron"), message_id=600)
    edited = bot.requests_of(EditMessageText)[0]
    assert (edited.text, edited.reply_markup) == drawn(Screen.INPUT, param="ron")
    bot.requests.clear()

    await send(dp, bot, "500")

    (problem,) = bot.requests
    assert problem.text.startswith("⚠️ Можно от 3 до 240 минут.\n\n")
    assert menu_rows(problem) == [[(texts.BTN_BACK, Menu(s=Screen.REMIND_PICK, v="on"))]]
    assert (await repo.get_user_settings(CHAT)).remind_on == 30
    bot.requests.clear()

    await send(dp, bot, "20 мин")  # still waiting after the mistake

    (reply,) = bot.requests
    stored = await repo.get_user_settings(CHAT)
    assert (stored.remind_off, stored.remind_on) == (30, 20)
    assert (reply.text, reply.reply_markup) == drawn(Screen.REMIND, stored, note=texts.INPUT_SAVED)
    bot.requests.clear()

    await send(dp, bot, "25")  # the input is over: plain text again

    (answer,) = bot.requests
    assert answer.text == texts.OTHER_TEXT
    assert (await repo.get_user_settings(CHAT)).remind_on == 20


async def test_custom_emojis_are_typed_and_redraw_the_pinned_schedule(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    answer_with_ids(bot, 201, 202)
    await send(dp, bot, "Пчілки 1")  # the schedule 202 is pinned
    await tap(dp, bot, Menu(s=Screen.INPUT, v="marks"), message_id=600)
    bot.requests.clear()

    await send(dp, bot, "a b")

    (problem,) = bot.requests
    assert problem.text.startswith(f"⚠️ {texts.INPUT_ERROR['not_emoji']}\n\n")
    bot.requests.clear()

    await send(dp, bot, "🟢 🔴")

    stored = await repo.get_user_settings(CHAT)
    assert (stored.mark_on, stored.mark_off, stored.mark_possible) == ("🟢", "🔴", None)
    assert bot.calls == [SendMessage, EditMessageText]
    reply, pinned_edit = bot.requests
    assert reply.text == drawn(Screen.LOOK, stored, note=texts.INPUT_SAVED)[0]
    assert pinned_edit.message_id == 202
    assert "🔴 09:00–12:30" in pinned_edit.text


async def test_a_digest_time_is_typed(dp: Dispatcher, bot, repo: Repo) -> None:
    await tap(dp, bot, Menu(s=Screen.SCHEDULE, a="mode", v="scheduled"), message_id=600)
    opened = bot.requests_of(EditMessageText)[0]  # no time yet: the times open
    assert opened.text == drawn(Screen.TIMES, await repo.get_user_settings(CHAT))[0]
    await tap(dp, bot, Menu(s=Screen.INPUT, v="time"), message_id=600)
    bot.requests.clear()

    await send(dp, bot, "7:30")

    (reply,) = bot.requests
    stored = await repo.get_user_settings(CHAT)
    assert (stored.schedule_mode, stored.digest_times) == (ScheduleMode.SCHEDULED, (time(7, 30),))
    assert reply.text == drawn(Screen.TIMES, stored, note=texts.INPUT_SAVED)[0]
    assert menu_rows(reply)[0] == [("❌ 07:30", Menu(s=Screen.TIMES, a="tdel", v="450"))]


async def test_quiet_hours_are_typed(dp: Dispatcher, bot, repo: Repo) -> None:
    await tap(dp, bot, Menu(s=Screen.INPUT, v="quiet"))
    await send(dp, bot, "7-7")
    assert bot.requests[-1].text.startswith(f"⚠️ {texts.INPUT_ERROR['same']}\n\n")
    bot.requests.clear()

    await send(dp, bot, "23:30-7:00")

    stored = await repo.get_user_settings(CHAT)
    assert (stored.quiet_start, stored.quiet_end) == (time(23, 30), time(7))
    (reply,) = bot.requests
    assert reply.text == drawn(Screen.QUIET, stored, note=texts.INPUT_SAVED)[0]


async def test_a_picker_tap_after_a_restart_works(
    dp: Dispatcher, bot, repo: Repo, yasno: YasnoClient
) -> None:
    await tap(dp, bot, Menu(s=Screen.MINUTES, v="21"), message_id=600)
    restarted = Dispatcher(repo=repo, yasno=yasno, pinned=PinnedManager(bot, repo))
    restarted.include_router(make_router())  # a new process: its FSM storage is empty
    bot.requests.clear()

    await tap(restarted, bot, Menu(s=Screen.TIMES, a="tadd", v="1290"), message_id=600)

    stored = await repo.get_user_settings(CHAT)
    assert stored.digest_times == (time(21, 30),)
    edited = bot.requests_of(EditMessageText)[0]
    assert (edited.message_id, edited.text) == (600, drawn(Screen.TIMES, stored)[0])


@pytest.mark.parametrize("data", ["remind:15", "quiet:23-07"])
async def test_buttons_of_the_old_settings_open_the_new_menu(
    dp: Dispatcher, bot, repo: Repo, data: str
) -> None:
    await tap(dp, bot, data, message_id=600)

    assert bot.calls == [AnswerCallbackQuery, EditMessageText]
    answer, edited = bot.requests
    assert answer.text == texts.MENU_UPDATED
    assert (edited.message_id, edited.text, edited.reply_markup) == (600, *drawn(Screen.MAIN))
    assert await repo.get_settings(CHAT) is None


@pytest.mark.parametrize("data", ["nonsense", "m:nosuchscreen::", "street:abc"])
async def test_unknown_buttons_get_an_alert(dp: Dispatcher, bot, data: str) -> None:
    await tap(dp, bot, data)

    (answer,) = bot.requests
    assert isinstance(answer, AnswerCallbackQuery)
    assert (answer.text, answer.show_alert) == (texts.BUTTON_OUTDATED, True)


async def test_a_look_change_redraws_the_pinned_schedule(dp: Dispatcher, bot, repo: Repo) -> None:
    answer_with_ids(bot, 201, 202)
    await send(dp, bot, "Пчілки 1")
    bot.requests.clear()

    await tap(dp, bot, Menu(s=Screen.LOOK, a="marks", v="circle"), message_id=600)

    assert bot.calls == [AnswerCallbackQuery, EditMessageText, EditMessageText]
    menu_edit, pinned_edit = bot.requests_of(EditMessageText)
    assert menu_edit.text == drawn(Screen.LOOK, await repo.get_user_settings(CHAT))[0]
    assert pinned_edit.message_id == 202
    assert "🔴 09:00–12:30" in pinned_edit.text


async def test_opening_the_menu_or_going_back_ends_a_typed_input(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    await send(dp, bot, "Пчілки 1")
    await tap(dp, bot, Menu(s=Screen.INPUT, v="roff"))
    await send(dp, bot, "меню")
    await tap(dp, bot, Menu(s=Screen.INPUT, v="ron"))
    await tap(dp, bot, Menu(s=Screen.REMIND_PICK, v="on"))  # «← Назад»
    bot.requests.clear()

    await send(dp, bot, "20")

    (answer,) = bot.requests
    assert answer.text == texts.OTHER_TEXT
    assert await repo.get_user_settings(CHAT) == UserSettings(language="ru")


async def test_reset_asks_first(dp: Dispatcher, bot, repo: Repo) -> None:
    await repo.update_user_settings(CHAT, remind_off=5, mark_off="🔴")

    await tap(dp, bot, Menu(s=Screen.RESET), message_id=600)
    assert (await repo.get_user_settings(CHAT)).remind_off == 5  # only the question so far
    await tap(dp, bot, Menu(s=Screen.MAIN, a="reset"), message_id=600)

    assert await repo.get_settings(CHAT) == {"language": "ru"}  # the language is kept
    assert bot.requests_of(AnswerCallbackQuery)[-1].text == texts.SETTINGS_RESET
    assert bot.requests_of(EditMessageText)[-1].text == drawn(Screen.MAIN)[0]


async def test_close_leaves_the_summary_without_buttons(dp: Dispatcher, bot) -> None:
    await tap(dp, bot, Menu(s=Screen.CLOSE), message_id=600)

    edited = bot.requests_of(EditMessageText)[0]
    assert (edited.message_id, edited.text, edited.reply_markup) == (
        600,
        drawn(Screen.MAIN)[0],
        None,
    )


async def test_input_screens_wait_only_for_their_own_kind(dp: Dispatcher, bot, repo: Repo) -> None:
    await tap(dp, bot, Menu(s=Screen.INPUT, v=Input.MARKS))

    await send(dp, bot, "20")  # not emojis: refused, nothing else changes

    assert await repo.get_settings(CHAT) is None
    assert bot.requests[-1].text.startswith(f"⚠️ {texts.INPUT_ERROR['not_emoji']}")


async def test_a_typed_value_without_its_kind_reopens_the_menu(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    state = dp.fsm.get_context(bot, chat_id=CHAT, user_id=CHAT)
    await state.set_state(settings_module.SettingsInput.value)  # waiting, but not saying what for

    await send(dp, bot, "20")

    (answer,) = bot.requests
    assert answer.text == drawn(Screen.MAIN)[0]
    assert await state.get_state() is None
    assert await repo.get_settings(CHAT) is None


async def test_help_mentions_settings(dp: Dispatcher, bot) -> None:
    await send(dp, bot, "/help")

    (answer,) = bot.requests
    assert "/settings" in answer.text
    assert texts.BTN_SETTINGS in answer.text
    assert "«настройки»" in answer.text


class _TickDuring(BaseRequestMiddleware):
    """Runs `tick` once, while the first SendMessage whose text matches is in flight."""

    def __init__(self, match: str, tick: Any, after: bool = False) -> None:
        self.match, self.tick, self.after, self.done = match, tick, after, False

    async def __call__(
        self, make_request: NextRequestMiddlewareType[Any], bot: Bot, method: TelegramMethod[Any]
    ) -> Any:
        fire = (
            not self.done and isinstance(method, SendMessage) and self.match in (method.text or "")
        )
        if fire:
            self.done = True
            if not self.after:
                await self.tick()
        result = await make_request(bot, method)
        if fire and self.after:
            await self.tick()
        return result


@pytest.mark.parametrize("moment", ["fetch", "confirm", "schedule_before", "schedule_after"])
async def test_a_background_refresh_during_a_first_address_save_sends_no_second_schedule(
    dp: Dispatcher,
    bot,
    repo: Repo,
    yasno: YasnoClient,
    monkeypatch: pytest.MonkeyPatch,
    moment: str,
) -> None:
    from svitlo.engine.jobs import Engine

    pinned = dp["pinned"]

    class _Nothing:
        async def fetch(self, now: datetime) -> dict[str, Any]:
            raise AssertionError

    async def no_posts(before: int | None) -> list[Any]:
        return []

    engine = Engine(
        repo=repo,
        yasno=yasno,
        mirror=_Nothing(),
        fetch_posts=no_posts,
        pinned=pinned,
        notifier=Notifier(bot, repo, pinned),
        clock=lambda: NOW,
    )

    async def tick() -> None:
        await engine.refresh_pinned(NOW)

    if moment == "fetch":
        original = services.fetch_schedule

        async def fetch_with_tick(*args: Any, **kwargs: Any) -> bool:
            await tick()
            return await original(*args, **kwargs)

        monkeypatch.setattr(services, "fetch_schedule", fetch_with_tick)
    elif moment == "confirm":
        bot.session.middleware(_TickDuring("Адрес сохранён", tick))
    else:
        bot.session.middleware(_TickDuring("Сегодня", tick, after=moment == "schedule_after"))

    await send(dp, bot, "Пчілки 1")

    schedules = [m for m in bot.requests_of(SendMessage) if "Сегодня" in m.text]
    assert len(schedules) == 1, [m.text.split("\n")[0] for m in schedules]
    assert len(bot.requests_of(PinChatMessage)) == 1
    record = await pin_of(repo)
    assert record is not None and record.kind == PinKind.ADDRESS


# --- Languages ----------------------------------------------------------------


def spy_language_writes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, Lang]]:
    """Record every `Repo.set_language_if_unset` call; the calls still go through."""
    calls: list[tuple[int, Lang]] = []
    original = Repo.set_language_if_unset

    async def spy(self: Repo, chat_id: int, lang: Lang) -> bool:
        calls.append((chat_id, lang))
        return await original(self, chat_id, lang)

    monkeypatch.setattr(Repo, "set_language_if_unset", spy)
    return calls


@pytest.mark.parametrize(
    ("code", "lang"), [("ru", "ru"), ("ru-UA", "ru"), ("en", "uk"), ("uk", "uk"), (None, "uk")]
)
async def test_start_answers_in_the_client_language_and_stores_it(
    dp: Dispatcher, bot, repo: Repo, code: str | None, lang: Lang
) -> None:
    t = tx(lang)

    await send(dp, bot, "/start", language_code=code)

    (answer,) = bot.requests
    assert answer.text == f"{t.START}\n\n{t.ASK_ADDRESS}"
    assert answer.reply_markup == keyboards.main_menu(t)
    assert await repo.get_settings(CHAT) == {"language": lang}


@pytest.mark.parametrize(("stored", "client"), [("ru", "uk"), ("uk", "ru")])
async def test_a_stored_language_wins_over_the_client_language(
    dp: Dispatcher, bot, repo: Repo, stored: Lang, client: str
) -> None:
    await repo.add_user(CHAT, NOW, language=stored)
    t = tx(stored)

    await send(dp, bot, "/help", language_code=client)
    await send(dp, bot, "/start", language_code=client)

    help_reply, start_reply = bot.requests
    assert (help_reply.text, help_reply.reply_markup) == (t.HELP, keyboards.main_menu(t))
    assert start_reply.text == f"{t.START}\n\n{t.ASK_ADDRESS}"
    assert await repo.get_settings(CHAT) == {"language": stored}


async def test_a_legacy_user_gets_the_language_of_the_first_update(
    dp: Dispatcher, bot, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repo.add_user(CHAT, NOW)  # registered before v5: no language stored
    calls = spy_language_writes(monkeypatch)

    await send(dp, bot, "/help", language_code="ru")

    assert bot.requests[0].text == RU.HELP
    assert await repo.get_settings(CHAT) == {"language": "ru"}
    assert calls == [(CHAT, "ru")]

    await send(dp, bot, "/help", language_code="en")  # stored now: the client no longer counts

    assert bot.requests[1].text == RU.HELP
    assert calls == [(CHAT, "ru")]


async def test_an_outdated_button_from_an_unknown_chat_gets_the_client_language(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    await tap(dp, bot, "old:x", language_code="en")

    (answer,) = bot.requests
    assert (answer.text, answer.show_alert) == (UK.BUTTON_OUTDATED, True)
    assert await repo.get_settings(CHAT) is None  # the middleware never registers anyone


@pytest.mark.parametrize(("stored", "client"), [("uk", "ru"), ("ru", "en")])
async def test_address_button_alerts_come_in_the_stored_language(
    dp: Dispatcher, bot, repo: Repo, stored: Lang, client: str
) -> None:
    await repo.add_user(CHAT, NOW, language=stored)
    t = tx(stored)

    await tap(dp, bot, StreetPick(id=450), language_code=client)  # no street list in the FSM
    await tap(dp, bot, BankPick(bank="left"), language_code=client)  # no address saved

    stale, needed = bot.requests_of(AnswerCallbackQuery)
    assert (stale.text, stale.show_alert) == (t.STALE_CHOICE, True)
    assert (needed.text, needed.show_alert) == (t.ADDRESS_NEEDED, True)


_REPLY_BUTTONS = [  # each reply button's label, and what its handler answers without an address
    (Texts.BTN_REFRESH, lambda t: f"{t.ADDRESS_NEEDED}\n\n{t.ASK_ADDRESS}"),
    (Texts.BTN_CHANGE_ADDRESS, lambda t: t.ASK_ADDRESS),
    (Texts.BTN_SETTINGS, lambda t: drawn(Screen.MAIN, UserSettings(language=t.lang))[0]),
    (Texts.BTN_ADDRESSES, lambda t: drawn(Screen.ALIST, UserSettings(language=t.lang))[0]),
]


@pytest.mark.parametrize("stored", ["uk", "ru"])
@pytest.mark.parametrize(
    ("label", "expected"),
    [
        pytest.param(label, expected, id=f"{pair.name}-{'uk' if label == pair.uk else 'ru'}")
        for pair, expected in _REPLY_BUTTONS
        for label in sorted(pair.variants)
    ],
)
async def test_reply_buttons_work_in_both_languages_whatever_the_stored_one(
    dp: Dispatcher, bot, repo: Repo, server: YasnoServer, stored: Lang, label: str, expected: Any
) -> None:
    await repo.add_user(CHAT, NOW, language=stored)
    t = tx(stored)

    await send(dp, bot, label, language_code="en")

    (answer,) = bot.requests
    assert answer.text == expected(t)
    assert server.paths("/streets") == []  # never taken for an address


@pytest.mark.parametrize(("code", "lang"), [("en", "uk"), ("ru", "ru")])
async def test_the_address_flow_of_a_new_chat_follows_the_client_language(
    dp: Dispatcher, bot, repo: Repo, monkeypatch: pytest.MonkeyPatch, code: str, lang: Lang
) -> None:
    t = tx(lang)

    async def never(self: Repo, chat_id: int, lang: Lang) -> bool:
        return False

    monkeypatch.setattr(Repo, "set_language_if_unset", never)  # only add_user can store it

    await send(dp, bot, "Пчілки", language_code=code)  # no /start: the FSM may be gone

    (question,) = bot.requests
    assert question.text == t.ASK_HOUSE.format(street=PCHILKY)
    assert question.reply_markup == keyboards.main_menu(t)
    assert await repo.get_settings(CHAT) is None
    bot.requests.clear()

    await send(dp, bot, "1", language_code=code)

    assert bot.calls == SAVE
    assert await repo.get_settings(CHAT) == {"language": lang}  # by save_address(language=)
    confirmation = bot.requests[0]
    saved = t.ADDRESS_SAVED.format(address=f"{PCHILKY}, 1", group="57.1")
    districts = t.DISTRICT.format(names="Дарницький")
    bank = t.BANK_DETECTED.format(districts=districts, bank=t.BANK_NAMES["left"])
    assert confirmation.text == f"{saved}\n{bank}"
    assert buttons(confirmation) == [[(t.BTN_BANK_CHANGE, AddressBankEdit(a=1).pack())]]


@pytest.mark.parametrize(("code", "lang"), [("ru", "ru"), ("en", "uk")])
async def test_settings_of_a_chat_without_a_row_follow_the_client_language(
    dp: Dispatcher, bot, repo: Repo, code: str, lang: Lang
) -> None:
    await send(dp, bot, "настройки", language_code=code)

    (answer,) = bot.requests
    assert (answer.text, answer.reply_markup) == drawn(Screen.MAIN, UserSettings(language=lang))
    assert await repo.get_settings(CHAT) is None  # opening the menu still stores nothing


@pytest.mark.parametrize(("code", "lang"), [("ru", "ru"), ("en", "uk")])
async def test_a_settings_change_from_a_new_chat_stores_its_language(
    dp: Dispatcher, bot, repo: Repo, monkeypatch: pytest.MonkeyPatch, code: str, lang: Lang
) -> None:
    followed: list[tuple[UserSettings, UserSettings]] = []

    async def follow(pinned: PinnedManager, chat_id: int, old: Any, new: Any) -> None:
        followed.append((old, new))

    monkeypatch.setattr(settings_module, "_follow_pin", follow)

    await tap(dp, bot, Menu(s=Screen.REMIND, a="roff", v="15"), message_id=600, language_code=code)
    await tap(dp, bot, Menu(s=Screen.INPUT, v="ron"), message_id=600, language_code=code)
    await send(dp, bot, "20", language_code=code)

    assert await repo.get_settings(CHAT) == {"remind_off": 15, "remind_on": 20, "language": lang}
    # Before and after carry the same language, so only the change itself is compared.
    first = UserSettings(language=lang)
    second = replace(first, remind_off=15)
    third = replace(second, remind_on=20)
    assert followed == [(first, second), (second, second), (second, third)]  # 2nd: navigation


async def test_the_bots_pin_notice_in_a_legacy_chat_stores_no_language(
    dp: Dispatcher, bot, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repo.add_user(CHAT, NOW)  # registered before v5: settings {}
    calls = spy_language_writes(monkeypatch)

    await dp.feed_update(bot, pin_notice(bot))  # from the bot itself, with no language_code

    (delete,) = bot.requests
    assert isinstance(delete, DeleteMessage)
    assert (delete.chat_id, delete.message_id) == (CHAT, 900)
    assert await repo.get_settings(CHAT) == {}
    assert calls == []

    await send(dp, bot, "/help", language_code="ru")  # the user's own first update

    assert await repo.get_settings(CHAT) == {"language": "ru"}


# --- Language switch ----------------------------------------------------------

CHAT_B = 1002  # a second user, in their own private chat
LANGUAGE_TRIGGERS = ["/language", "мова", "Язык", "language"]


def day_header(t: Texts, *, tomorrow: bool = False) -> str:
    """The header of group 57.1's schedule for NOW's day (or the next one) in `t`."""
    day = NOW.date() + timedelta(days=int(tomorrow))
    date_text = Texts.DATE.format(day=day.day, month=t.MONTHS_GENITIVE[day.month - 1])
    when = (t.DAY_TOMORROW if tomorrow else t.DAY_TODAY).format(date=date_text)
    return t.DAY_HEADER.format(when=when, group="57.1")


@pytest.mark.parametrize(("client", "old", "new"), [("en", "uk", "ru"), ("ru", "ru", "uk")])
async def test_switching_the_language_redraws_the_menu_keyboard_and_pin_in_the_new_one(
    dp: Dispatcher, bot, repo: Repo, client: str, old: Lang, new: Lang
) -> None:
    answer_with_ids(bot, 201, 202)
    await send(dp, bot, "Пчілки 1", language_code=client)  # the schedule 202 is pinned
    assert await repo.get_settings(CHAT) == {"language": old}
    address = await primary_of(repo)
    bot.requests.clear()
    t = tx(new)

    switch = Menu(s=Screen.LANGUAGE, a=Act.LANGUAGE, v=new)
    await tap(dp, bot, switch, message_id=600, language_code=client)

    assert await repo.get_settings(CHAT) == {"language": new}
    assert bot.calls == [AnswerCallbackQuery, EditMessageText, SendMessage, EditMessageText]
    toast, menu_edit, changed, pin_edit = bot.requests
    assert toast.text == t.SETTINGS_SAVED
    assert menu_edit.message_id == 600
    expected_menu = drawn(Screen.LANGUAGE, UserSettings(language=new), (address,))
    assert (menu_edit.text, menu_edit.reply_markup) == expected_menu
    # Only a new message brings the reply keyboard in the new language; it is not pinned.
    assert (changed.chat_id, changed.text) == (CHAT, t.LANGUAGE_CHANGED)
    assert changed.reply_markup == keyboards.main_menu(t)
    # The pinned message follows silently: the new language under its neutral heading.
    days = await shown_days(repo, "57.1", NOW.date())
    style = style_for(UserSettings(language=new))
    assert pin_edit.message_id == 202
    label = format_address(address)
    assert pin_edit.text == days.message(t.PIN_HEADING_NEUTRAL, label, NOW, style=style)
    record = await pin_of(repo)
    assert (record.message_id, record.heading, record.lang) == (202, "", new)


@pytest.mark.parametrize(("client", "lang"), [("en", "uk"), ("ru", "ru")])
async def test_tapping_the_current_language_sends_nothing_new(
    dp: Dispatcher, bot, repo: Repo, client: str, lang: Lang
) -> None:
    answer_with_ids(bot, 201, 202)
    await send(dp, bot, "Пчілки 1", language_code=client)  # the schedule 202 is pinned
    pin = await pin_of(repo)
    bot.requests.clear()

    current = Menu(s=Screen.LANGUAGE, a=Act.LANGUAGE, v=lang)
    await tap(dp, bot, current, message_id=600, language_code=client)

    assert bot.calls == [AnswerCallbackQuery, EditMessageText]  # no message, no pin edit
    assert bot.requests[1].message_id == 600
    assert await repo.get_settings(CHAT) == {"language": lang}
    assert await pin_of(repo) == pin


@pytest.mark.parametrize("flow", ["address", "refresh"])
async def test_a_switch_while_the_schedule_reply_is_on_its_way_is_redrawn_by_the_next_refresh(
    dp: Dispatcher, bot, repo: Repo, monkeypatch: pytest.MonkeyPatch, flow: str
) -> None:
    """The schedule reply was rendered in Russian; a switch to Ukrainian landed before it
    was pinned. The pin records the language sent, so the next refresh redraws it."""
    if flow == "refresh":
        await send(dp, bot, "Пчілки 1")  # the address first
    adopt = PinnedManager.adopt

    async def switched_meanwhile(self: PinnedManager, *args: Any, **kwargs: Any) -> bool:
        await repo.update_user_settings(CHAT, language="uk")
        return await adopt(self, *args, **kwargs)

    monkeypatch.setattr(PinnedManager, "adopt", switched_meanwhile)
    bot.requests.clear()

    await send(dp, bot, "Пчілки 1" if flow == "address" else texts.BTN_REFRESH)

    reply = bot.requests_of(SendMessage)[-1]
    assert day_header(RU) in reply.text  # rendered before the switch
    (pin,) = bot.requests_of(PinChatMessage)
    record = await pin_of(repo)
    assert (record.message_id, record.lang) == (pin.message_id, "ru")
    bot.requests.clear()
    later = NOW + timedelta(minutes=2)

    await dp["pinned"].refresh(CHAT, later)

    (edit,) = bot.requests
    assert isinstance(edit, EditMessageText)
    assert edit.message_id == record.message_id
    days = await shown_days(repo, "57.1", NOW.date())
    label = format_address(await primary_of(repo))
    style = style_for(UserSettings(language="uk"))
    assert edit.text == days.message(UK.PIN_HEADING_NEUTRAL, label, later, style=style)
    assert (await pin_of(repo)).lang == "uk"


@pytest.mark.parametrize("text", LANGUAGE_TRIGGERS)
@pytest.mark.parametrize(("code", "lang"), [("ru", "ru"), ("en", "uk")])
async def test_the_command_and_the_words_open_the_language_screen(
    dp: Dispatcher, bot, repo: Repo, server: YasnoServer, text: str, code: str, lang: Lang
) -> None:
    await send(dp, bot, text, language_code=code)

    (answer,) = bot.requests
    assert isinstance(answer, SendMessage)
    assert (answer.text, answer.reply_markup) == drawn(Screen.LANGUAGE, UserSettings(language=lang))
    assert await repo.get_settings(CHAT) is None  # opening it stores nothing
    assert server.requests == []  # not searched as a street


@pytest.mark.parametrize("text", LANGUAGE_TRIGGERS)
async def test_the_language_screen_leaves_the_address_flow_waiting(
    dp: Dispatcher, bot, repo: Repo, server: YasnoServer, text: str
) -> None:
    await send(dp, bot, "/start")  # waiting for an address now
    bot.requests.clear()

    await send(dp, bot, text)

    (answer,) = bot.requests
    assert (answer.text, answer.reply_markup) == drawn(Screen.LANGUAGE)
    assert server.requests == []
    state = dp.fsm.get_context(bot, chat_id=CHAT, user_id=CHAT)
    assert await state.get_state() == address_module.AddressForm.address.state

    await send(dp, bot, "Пчілки 1")  # the address flow goes on

    assert (await primary_of(repo)).street_label == PCHILKY


@pytest.mark.parametrize("text", LANGUAGE_TRIGGERS)
async def test_the_language_screen_ends_a_typed_input(
    dp: Dispatcher, bot, repo: Repo, text: str
) -> None:
    await send(dp, bot, "Пчілки 1")
    await tap(dp, bot, Menu(s=Screen.INPUT, v="roff"))  # waiting for typed minutes
    bot.requests.clear()

    await send(dp, bot, text)

    (answer,) = bot.requests
    address = await primary_of(repo)
    assert (answer.text, answer.reply_markup) == drawn(Screen.LANGUAGE, addresses=(address,))
    bot.requests.clear()

    await send(dp, bot, "20")  # plain text again, not the minutes

    (answer,) = bot.requests
    assert answer.text == texts.OTHER_TEXT
    assert await repo.get_user_settings(CHAT) == UserSettings(language="ru")


# Two users of group 57.1 by their Telegram language code, with the language each gets.
FETCH_USERS: dict[int, tuple[str, Lang]] = {CHAT: ("en", "uk"), CHAT_B: ("ru", "ru")}


async def fetch_after_a_moved_outage(
    bot, repo: Repo, yasno: YasnoClient, server: YasnoServer, clock: Clock
) -> None:
    """The `FETCH_USERS` save «Пчілки 1» (group 57.1, off 09:00–12:30 today); then YASNO
    moves today's outage to 10:00–13:00 and publishes tomorrow, and a forced fetch at 08:05
    reports both changes to the notifier. The bot's requests hold only that fetch's."""
    pinned = PinnedManager(bot, repo)
    notifier = Notifier(bot, repo, pinned)

    async def on_change(old: ScheduleDay | None, new: ScheduleDay) -> None:
        await notifier.schedule_changed(old, new, clock.now)

    dispatcher = Dispatcher(repo=repo, yasno=yasno, pinned=pinned, on_schedule_change=on_change)
    dispatcher.include_router(make_router())
    for chat_id, (code, _) in FETCH_USERS.items():
        await send(dispatcher, bot, "/start", language_code=code, chat_id=chat_id)
        await send(dispatcher, bot, "Пчілки 1", language_code=code, chat_id=chat_id)
    assert {chat_id: (await primary_of(repo, chat_id)).group_key for chat_id in FETCH_USERS} == {
        CHAT: "57.1",
        CHAT_B: "57.1",
    }
    server.planned["57.1"]["today"]["slots"] = [
        {"start": 0, "end": 600, "type": "NotPlanned"},
        {"start": 600, "end": 780, "type": "Definite"},
        {"start": 780, "end": 1440, "type": "NotPlanned"},
    ]
    publish_tomorrow(server)
    clock.now = NOW + timedelta(minutes=5)
    bot.requests.clear()

    await services.fetch_schedule(yasno, repo, clock.now, on_change)


async def test_each_user_of_a_group_gets_the_notices_and_the_pin_in_their_own_language(
    bot, repo: Repo, yasno: YasnoClient, server: YasnoServer, clock: Clock
) -> None:
    await fetch_after_a_moved_outage(bot, repo, yasno, server, clock)

    for chat_id, (_, lang) in FETCH_USERS.items():
        t = tx(lang)
        sent = [r.text for r in bot.requests_of(SendMessage) if r.chat_id == chat_id]
        (today_notice,) = [text for text in sent if text.startswith(t.TODAY_CHANGED)]
        (tomorrow_notice,) = [text for text in sent if text.startswith(t.TOMORROW_PUBLISHED)]
        assert len(sent) == 2
        for text in sent:
            assert day_header(t) in text
            assert text.endswith(t.UPDATED_AT.format(time="08:05"))
        assert day_header(t, tomorrow=True) in tomorrow_notice
        assert "10:00–13:00" in today_notice
        record = await pin_of(repo, chat_id)  # the latest notice is the pinned message
        assert (record.heading, record.kind, record.lang) == (
            t.TOMORROW_PUBLISHED,
            PinKind.TOMORROW,
            lang,
        )


async def test_a_forced_fetch_notice_has_only_its_heading_above_the_schedule(
    bot, repo: Repo, yasno: YasnoClient, server: YasnoServer, clock: Clock
) -> None:
    """No «what changed» line and no change count (removed 2026-10-24)."""
    # At 08:05 the outage moves from 09:00–12:30 to 10:00–13:00.
    await fetch_after_a_moved_outage(bot, repo, yasno, server, clock)

    for chat_id, (_, lang) in FETCH_USERS.items():
        t = tx(lang)
        sent = [r.text for r in bot.requests_of(SendMessage) if r.chat_id == chat_id]
        (today_notice,) = [text for text in sent if text.startswith(t.TODAY_CHANGED)]
        assert today_notice.partition("\n\n")[0] == t.TODAY_CHANGED


# --- Multiple addresses: the 📍 Адреса screens, their operations, «Обновить», /start ----

SPORTYVNA = "вул. Спортивна"


def button(request: Any, label: str) -> Menu:
    """The callback of the button labelled `label` on a menu message the bot sent or edited."""
    (data,) = [data for row in menu_rows(request) for text, data in row if text == label]
    return data


def address_screen(request: Any, screen: Screen, address_id: int) -> Menu:
    """The callback of the button that opens `screen` of the address `address_id`."""
    (data,) = [
        data
        for row in menu_rows(request)
        for _, data in row
        if (data.s, data.a, data.v) == (screen, "", str(address_id))
    ]
    return data


async def open_card(dp: Dispatcher, bot, address_id: int) -> Any:
    """Open the card of `address_id` as a user does: «📍 Адреса», then its button."""
    await send(dp, bot, texts.BTN_ADDRESSES)
    listed = bot.requests_of(SendMessage)[-1]
    await tap(dp, bot, address_screen(listed, Screen.ACARD, address_id), message_id=600)
    card = bot.requests_of(EditMessageText)[-1]
    bot.requests.clear()
    return card


async def pin(dp: Dispatcher, address: Address, message_id: int) -> None:
    """Make `message_id` the pinned schedule message of `address`."""
    adopted = await dp["pinned"].adopt(
        address.chat_id, message_id, None, PinKind.ADDRESS, NOW, address_id=address.id
    )
    assert adopted


async def chat_addresses(repo: Repo) -> tuple[Address, ...]:
    return tuple(await repo.addresses_of(CHAT))


def tag_of(name: str | None, t: Texts = texts) -> str:
    """The first line of a message about an address named `name` in a chat with 2+."""
    return tagged("", address_name_html(name, t))


async def test_a_second_address_is_added_named_and_pinned_with_the_primary_on_top(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    answer_with_ids(bot, 201, 202)
    await send(dp, bot, "Пчілки 1")  # the first address, without a name prompt: 202 is pinned
    await send(dp, bot, texts.BTN_ADDRESSES)
    listed = bot.requests[-1]
    bot.requests.clear()

    await tap(dp, bot, button(listed, texts.BTN_ADDRESS_ADD), message_id=600)

    assert bot.calls == [AnswerCallbackQuery, EditMessageText]
    assert bot.requests[1].text == texts.NAME_PROMPT_NEW
    bot.requests.clear()

    await send(dp, bot, "Работа")

    (prompt,) = bot.requests
    intro = texts.ASK_ADDRESS_NEW.format(name=address_name_html("Работа", texts))
    assert prompt.text == f"{intro}\n\n{texts.ASK_ADDRESS}"
    bot.requests.clear()
    answer_with_ids(bot, 301, 302, 303)

    await send(dp, bot, "вул. Українки Лесі 5")

    home, work = await repo.addresses_of(CHAT)
    assert (home.name, work.name, work.street_label) == (None, "Работа", LESI)
    assert bot.calls == [
        SendMessage,  # the confirmation
        SendMessage,  # the new address's schedule, tagged
        PinChatMessage,
        SendMessage,  # the primary sent again silently, tagged, so its pin is on top
        PinChatMessage,
        UnpinChatMessage,
    ]
    confirmation, schedule, pinned, lifted, lift_pin, unpin = bot.requests
    assert (
        texts.ADDRESS_SAVED_NAMED.format(name="Работа", address=f"{LESI}, 5", group="53.1")
        in confirmation.text
    )
    assert schedule.text.startswith(tag_of("Работа"))
    assert (pinned.message_id, schedule.reply_markup) == (302, None)
    assert lifted.text.startswith(tag_of(None))
    assert texts.ADDRESS_NAME_DEFAULT in lifted.text
    assert lifted.disable_notification is True
    assert (lift_pin.message_id, unpin.message_id) == (303, 202)
    assert (await repo.get_pin(home.id)).message_id == 303
    assert (await repo.get_pin(work.id)).message_id == 302


async def test_the_empty_list_asks_for_a_first_address_with_the_default_name(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    await send(dp, bot, texts.BTN_ADDRESSES)
    listed = bot.requests[-1]
    assert listed.text == texts.MENU_ADDRESSES_EMPTY
    bot.requests.clear()

    await tap(dp, bot, button(listed, texts.BTN_ADDRESS_SET), message_id=600)

    assert bot.calls == [SendMessage, AnswerCallbackQuery]  # the menu stays as it is
    assert bot.requests[0].text == texts.ASK_ADDRESS
    bot.requests.clear()

    await send(dp, bot, "Пчілки 1")

    assert bot.calls == SAVE
    (address,) = await repo.addresses_of(CHAT)
    assert (address.name, address.street_label) == (None, PCHILKY)


async def test_menu_taps_on_another_chats_address_get_address_gone(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    theirs = await add_address(repo, OTHER_CHAT, 900, LESI, "5", "53.1", name=WORK)
    await add_address(repo, CHAT, 450, PCHILKY, "1", "57.1")
    mine = await chat_addresses(repo)
    x = str(theirs.id)
    taps = [
        Menu(s=Screen.ACARD, v=x),
        Menu(s=Screen.ACARD, a=Act.NOTIFY, v=f"{x}-0"),
        Menu(s=Screen.ACARD, a=Act.ADDR_PIN, v=f"{x}-0"),
        Menu(s=Screen.ABANK, a=Act.ADDR_BANK, v=f"{x}-left"),
        Menu(s=Screen.ACARD, a=Act.EDIT, v=x),
        Menu(s=Screen.ACARD, a=Act.PRIMARY, v=x),
        Menu(s=Screen.ANAME, v=x),
        Menu(s=Screen.ADEL, a=Act.DELETE, v=x),
    ]

    for data in taps:
        await tap(dp, bot, data, message_id=600)

        assert bot.calls == [AnswerCallbackQuery, EditMessageText], data
        answer, edited = bot.requests
        assert (answer.text, answer.show_alert) == (texts.ADDRESS_GONE, True)
        assert (edited.text, edited.reply_markup) == drawn(Screen.ALIST, addresses=mine)
        assert await flow_state(dp, bot).get_state() is None  # no prompt, no name wait
        bot.requests.clear()

    assert await repo.addresses_of(OTHER_CHAT) == [theirs]
    assert await chat_addresses(repo) == mine


async def test_five_addresses_offer_no_add_button_and_a_stale_one_is_refused(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    for house in ("2", "3", "4", "5"):
        await add_address(repo, CHAT, 450, PCHILKY, house, "57.1", name=f"№{house}")
    await send(dp, bot, texts.BTN_ADDRESSES)
    stale_add = button(bot.requests[-1], texts.BTN_ADDRESS_ADD)  # four: still offered
    await add_address(repo, CHAT, 450, PCHILKY, "6", "57.1", name="№6")
    bot.requests.clear()

    await send(dp, bot, texts.BTN_ADDRESSES)

    assert texts.BTN_ADDRESS_ADD not in [
        text for row in menu_rows(bot.requests[0]) for text, _ in row
    ]
    bot.requests.clear()

    await tap(dp, bot, stale_add, message_id=600)

    answer, edited = bot.requests
    assert (answer.text, answer.show_alert) == (texts.ADDRESSES_FULL.format(count=5), True)
    assert edited.text == drawn(Screen.ALIST, addresses=await chat_addresses(repo))[0]
    assert len(await repo.addresses_of(CHAT)) == 5
    assert await flow_state(dp, bot).get_state() is None


async def test_a_typed_name_is_checked_then_saved_and_the_card_sent(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    await add_address(repo, CHAT, 900, LESI, "5", "53.1", pin=False)  # «🏠 Дом»
    await add_address(repo, CHAT, 950, PRYIMACHENKO, "3", "22.1", name=WORK, pin=False)
    dacha = await add_address(repo, CHAT, 450, PCHILKY, "1", "57.1", name="Дача", pin=False)
    card = await open_card(dp, bot, dacha.id)

    await tap(dp, bot, button(card, texts.BTN_ADDRESS_RENAME), message_id=600)

    edited = bot.requests_of(EditMessageText)[0]
    assert edited.text == tagged(texts.NAME_PROMPT, "Дача")
    state = flow_state(dp, bot)
    assert await state.get_state() == settings_module.SettingsInput.value.state
    target = str(dacha.id)
    refusals = [
        ("Д" * 25, InputError.NAME_LONG),
        ("a<b", InputError.NAME_CHARS),
        ("💼 работа", Problem.TAKEN),  # another address's name, case aside
        ("🏠 дом", Problem.TAKEN),  # the default name of the first address
    ]
    for text, problem in refusals:
        bot.requests.clear()

        await send(dp, bot, text)

        (reply,) = bot.requests
        assert (reply.text, reply.reply_markup) == menu.render_name_problem(target, problem, texts)
        assert await state.get_state() == settings_module.SettingsInput.value.state
    assert (await repo.get_address(CHAT, dacha.id)).name == "Дача"
    bot.requests.clear()

    await send(dp, bot, "  Офис  ")

    assert (await repo.get_address(CHAT, dacha.id)).name == "Офис"  # outer spaces dropped
    assert await state.get_state() is None
    (reply,) = bot.requests  # every pin is off: nothing to re-tag
    addresses = await chat_addresses(repo)
    assert (reply.text, reply.reply_markup) == drawn(
        Screen.ACARD, addresses=addresses, param=target, note=texts.INPUT_SAVED
    )


async def test_a_rename_retags_the_pinned_message(dp: Dispatcher, bot, repo: Repo) -> None:
    home, _ = await two_addresses(repo)
    await pin(dp, home, 301)
    card = await open_card(dp, bot, home.id)
    await tap(dp, bot, button(card, texts.BTN_ADDRESS_RENAME), message_id=600)
    bot.requests.clear()

    await send(dp, bot, "Дом мамы")

    assert bot.calls == [SendMessage, EditMessageText]  # the card, then the pin re-tagged
    edit = bot.requests[1]
    assert edit.message_id == 301
    assert edit.text.startswith(tag_of("Дом мамы"))


async def test_menu_while_naming_an_address_stops_waiting(dp: Dispatcher, bot, repo: Repo) -> None:
    home, _ = await two_addresses(repo)
    card = await open_card(dp, bot, home.id)
    await tap(dp, bot, button(card, texts.BTN_ADDRESS_RENAME), message_id=600)
    bot.requests.clear()

    await send(dp, bot, "меню")

    (answer,) = bot.requests
    assert answer.text == drawn(Screen.MAIN, addresses=await chat_addresses(repo))[0]
    assert await flow_state(dp, bot).get_state() is None
    bot.requests.clear()

    await send(dp, bot, "Офис")  # plain text again, not a name

    (answer,) = bot.requests
    assert answer.text == texts.OTHER_TEXT
    assert (await repo.get_address(CHAT, home.id)).name is None


@pytest.mark.parametrize("outcome", ["full", "gone"])
async def test_a_name_for_a_list_that_changed_meanwhile_is_not_stored(
    dp: Dispatcher, bot, repo: Repo, outcome: str
) -> None:
    _, work = await two_addresses(repo)
    if outcome == "full":
        await send(dp, bot, texts.BTN_ADDRESSES)
        await tap(dp, bot, button(bot.requests[-1], texts.BTN_ADDRESS_ADD), message_id=600)
        for house in ("2", "3", "4"):
            await add_address(repo, CHAT, 450, PCHILKY, house, "57.1", name=f"№{house}")
        note = texts.ADDRESSES_FULL.format(count=5)
    else:
        card = await open_card(dp, bot, work.id)
        await tap(dp, bot, button(card, texts.BTN_ADDRESS_RENAME), message_id=600)
        await repo.delete_address(CHAT, work.id)
        note = texts.ADDRESS_GONE
    bot.requests.clear()

    await send(dp, bot, "Дача")

    (reply,) = bot.requests
    addresses = await chat_addresses(repo)
    assert (reply.text, reply.reply_markup) == drawn(Screen.ALIST, addresses=addresses, note=note)
    assert await flow_state(dp, bot).get_state() is None
    assert "Дача" not in [a.name for a in addresses]


async def test_two_addresses_renamed_to_one_name_at_once_keep_their_names_apart(
    repo: Repo,
) -> None:
    home, work = await two_addresses(repo)
    addresses = await repo.addresses_of(CHAT)

    outcomes = await asyncio.gather(
        name_input("Офис", str(home.id), CHAT, repo, addresses),
        name_input("Офис", str(work.id), CHAT, repo, addresses),
    )

    assert sorted(type(outcome).__name__ for outcome in outcomes) == ["Refused", "Saved"]
    assert [a.name for a in await repo.addresses_of(CHAT)].count("Офис") == 1


async def test_name_input_outcomes(repo: Repo) -> None:
    home, work = await two_addresses(repo)
    addresses = await repo.addresses_of(CHAT)

    assert await name_input("Дача", "new", CHAT, repo, addresses) == StartNew("Дача")
    assert await name_input(WORK, "new", CHAT, repo, addresses) == Refused(Problem.TAKEN)
    assert await name_input("", "new", CHAT, repo, addresses) == Refused(InputError.NAME_LONG)
    assert await name_input(" Дача ", str(work.id), CHAT, repo, addresses) == Saved(work.id)
    assert await name_input("Дача", "999", CHAT, repo, addresses) == Gone()
    assert await name_input("Дача", "07", CHAT, repo, addresses) == Gone()
    five = [*addresses, *(replace(home, id=10 + i, position=10 + i) for i in range(3))]
    assert await name_input("Офис", "new", CHAT, repo, five) == Full()


async def test_deleting_an_address_unpins_it_and_retags_the_other(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    home = await add_address(repo, CHAT, 900, LESI, "5", "53.1")
    work = await add_address(repo, CHAT, 950, PRYIMACHENKO, "3", "22.1", name=WORK)
    await pin(dp, home, 301)
    await pin(dp, work, 302)
    await start_flow(dp, bot, target=work.id)  # an address flow aimed at it
    card = await open_card(dp, bot, work.id)
    await tap(dp, bot, button(card, texts.BTN_ADDRESS_DELETE), message_id=600)
    confirm = bot.requests_of(EditMessageText)[-1]
    assert confirm.text == texts.MENU_ADDRESS_DELETE.format(name=address_name_html(WORK, texts))
    bot.requests.clear()

    await tap(dp, bot, button(confirm, texts.BTN_ADDRESS_DELETE_CONFIRM), message_id=600)

    assert bot.calls == [UnpinChatMessage, EditMessageText, AnswerCallbackQuery, EditMessageText]
    unpin, pin_edit, answer, edited = bot.requests
    assert unpin.message_id == 302  # only unpinned: the message stays in the chat
    assert pin_edit.message_id == 301  # the other pin loses its name line
    days = await shown_days(repo, "53.1", NOW.date())
    style = style_for(UserSettings(language="ru"))
    label = format_address(home)
    assert pin_edit.text == days.message(texts.PIN_HEADING_NEUTRAL, label, NOW, style=style)
    assert answer.text == texts.ADDRESS_DELETED
    assert (edited.text, edited.reply_markup) == drawn(Screen.ALIST, addresses=(home,))
    assert await repo.addresses_of(CHAT) == [home]
    assert await repo.get_pin(work.id) is None
    assert await flow_state(dp, bot).get_state() is None  # the flow aimed at it is over


async def test_deleting_the_last_address_returns_the_chat_to_no_address(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    answer_with_ids(bot, 201, 202)
    await send(dp, bot, "Пчілки 1")  # the schedule 202 is pinned
    (address,) = await repo.addresses_of(CHAT)
    card = await open_card(dp, bot, address.id)
    await tap(dp, bot, button(card, texts.BTN_ADDRESS_DELETE), message_id=600)
    confirm = bot.requests_of(EditMessageText)[-1]
    assert confirm.text == texts.MENU_ADDRESS_DELETE_LAST.format(name=texts.ADDRESS_NAME_DEFAULT)
    bot.requests.clear()

    await tap(dp, bot, button(confirm, texts.BTN_ADDRESS_DELETE_CONFIRM), message_id=600)

    assert bot.calls == [UnpinChatMessage, AnswerCallbackQuery, EditMessageText]
    assert bot.requests[0].message_id == 202
    assert bot.requests[2].text == texts.MENU_ADDRESSES_EMPTY
    assert await repo.addresses_of(CHAT) == []
    bot.requests.clear()

    await send(dp, bot, "/start")

    (answer,) = bot.requests
    assert answer.text == f"{texts.START}\n\n{texts.ASK_ADDRESS}"


async def test_the_notify_switch_stores_only_the_switch(dp: Dispatcher, bot, repo: Repo) -> None:
    answer_with_ids(bot, 201, 202)
    await send(dp, bot, "Пчілки 1")
    (address,) = await repo.addresses_of(CHAT)
    record = await repo.get_pin(address.id)
    card = await open_card(dp, bot, address.id)

    await tap(dp, bot, button(card, texts.BTN_ADDRESS_NOTIFY.format(value=texts.VALUE_ON)))

    assert bot.calls == [AnswerCallbackQuery, EditMessageText]  # the pin keeps updating
    answer, edited = bot.requests
    assert answer.text == texts.SETTINGS_SAVED
    muted = await repo.get_address(CHAT, address.id)
    assert (muted.notify, muted.pin) == (False, True)
    assert edited.text == drawn(Screen.ACARD, addresses=(muted,), param=str(address.id))[0]
    assert texts.ADDRESS_MUTED_NOTE in edited.text
    assert await repo.get_pin(address.id) == record


async def test_the_pin_switch_of_an_address_unpins_and_pins_a_fresh_schedule(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    answer_with_ids(bot, 201, 202)
    await send(dp, bot, "Пчілки 1")  # the schedule 202 is pinned
    (address,) = await repo.addresses_of(CHAT)
    card = await open_card(dp, bot, address.id)

    await tap(dp, bot, button(card, texts.BTN_ADDRESS_PIN.format(value=texts.VALUE_ON)))

    assert bot.calls == [AnswerCallbackQuery, EditMessageText, UnpinChatMessage]
    edited, unpin = bot.requests[1:]
    assert unpin.message_id == 202
    assert await repo.get_pin(address.id) is None
    assert (await repo.get_address(CHAT, address.id)).pin is False
    bot.requests.clear()
    answer_with_ids(bot, 203)

    await tap(dp, bot, button(edited, texts.BTN_ADDRESS_PIN.format(value=texts.VALUE_OFF)))

    assert bot.calls == [AnswerCallbackQuery, EditMessageText, SendMessage, PinChatMessage]
    _, edited, fresh, pinned = bot.requests
    assert button(edited, texts.BTN_ADDRESS_PIN.format(value=texts.VALUE_ON)) == Menu(
        s=Screen.ACARD, a=Act.ADDR_PIN, v=f"{address.id}-0"
    )
    assert fresh.text.startswith(texts.PIN_HEADING_NEUTRAL)  # one address: no name line
    assert "❌ 09:00–12:30" in fresh.text
    assert fresh.disable_notification is True
    assert (pinned.message_id, pinned.disable_notification) == (203, True)
    assert (await repo.get_pin(address.id)).message_id == 203


async def test_pinning_a_secondary_address_lifts_the_primary_on_top(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    home, work = await two_addresses(repo)  # «💼 Работа» has its pin off
    await pin(dp, home, 301)
    card = await open_card(dp, bot, work.id)
    answer_with_ids(bot, 401, 402)

    await tap(dp, bot, button(card, texts.BTN_ADDRESS_PIN.format(value=texts.VALUE_OFF)))

    assert bot.calls == [
        AnswerCallbackQuery,
        EditMessageText,
        SendMessage,  # «💼 Работа»'s schedule, pinned
        PinChatMessage,
        SendMessage,  # the primary again, pinned on top
        PinChatMessage,
        UnpinChatMessage,
    ]
    fresh, fresh_pin, lifted, lift_pin, unpin = bot.requests[2:]
    assert fresh.text.startswith(tag_of(WORK))
    assert lifted.text.startswith(tag_of(None))
    assert (fresh.disable_notification, lifted.disable_notification) == (True, True)
    assert (fresh_pin.message_id, lift_pin.message_id, unpin.message_id) == (401, 402, 301)
    assert (await repo.get_pin(work.id)).message_id == 401
    assert (await repo.get_pin(home.id)).message_id == 402


async def test_a_failed_card_redraw_still_unpins_when_the_pin_is_switched_off(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    answer_with_ids(bot, 201, 202)
    await send(dp, bot, "Пчілки 1")  # the schedule 202 is pinned
    (address,) = await repo.addresses_of(CHAT)
    card = await open_card(dp, bot, address.id)
    bot.add_result_for(
        EditMessageText,
        ok=False,
        error_code=429,
        description="Too Many Requests: retry after 3",
        retry_after=3,
    )

    with pytest.raises(TelegramRetryAfter):
        await tap(dp, bot, button(card, texts.BTN_ADDRESS_PIN.format(value=texts.VALUE_ON)))

    assert bot.calls == [AnswerCallbackQuery, EditMessageText, UnpinChatMessage]
    assert bot.requests[2].message_id == 202
    assert await repo.get_pin(address.id) is None


async def test_the_bank_of_an_address_is_changed_on_its_card(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    home, work = await two_addresses(repo)
    card = await open_card(dp, bot, work.id)
    await tap(dp, bot, button(card, texts.BTN_ADDRESS_BANK.format(bank=texts.BANK_NONE)))
    picker = bot.requests_of(EditMessageText)[-1]
    assert picker.text == tagged(texts.MENU_BANK, address_name_html(WORK, texts))
    bot.requests.clear()

    await tap(dp, bot, button(picker, texts.BTN_BANK["right"]))

    answer, edited = bot.requests
    assert answer.text == texts.BANK_SAVED
    assert (await repo.get_address(CHAT, work.id)).bank == "right"
    assert (await repo.get_address(CHAT, home.id)).bank is None
    assert (
        edited.text
        == drawn(Screen.ACARD, addresses=await chat_addresses(repo), param=str(work.id))[0]
    )


async def test_the_card_change_button_names_the_address_and_changes_it_in_place(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    home, work = await two_addresses(repo)
    card = await open_card(dp, bot, work.id)

    await tap(dp, bot, button(card, texts.BTN_CHANGE_ADDRESS), message_id=600)

    assert bot.calls == [SendMessage, AnswerCallbackQuery]
    intro = texts.ASK_ADDRESS_EDIT.format(name=address_name_html(WORK, texts))
    assert bot.requests[0].text == f"{intro}\n\n{texts.ASK_ADDRESS}"
    assert await address_module.flow_target(flow_state(dp, bot)) == work.id
    bot.requests.clear()

    await send(dp, bot, "Пчілки 1")

    stored_home, stored = await repo.addresses_of(CHAT)
    assert stored_home == home
    assert (stored.id, stored.name, stored.street_label) == (work.id, WORK, PCHILKY)


async def test_make_primary_reorders_the_addresses_and_lifts_its_pin(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    home = await add_address(repo, CHAT, 900, LESI, "5", "53.1")
    work = await add_address(repo, CHAT, 950, PRYIMACHENKO, "3", "22.1", name=WORK)
    await pin(dp, work, 301)
    await pin(dp, home, 302)  # the primary's pin is the newest
    card = await open_card(dp, bot, work.id)
    answer_with_ids(bot, 401)

    await tap(dp, bot, button(card, texts.BTN_ADDRESS_PRIMARY), message_id=600)

    assert bot.calls == [
        AnswerCallbackQuery,
        EditMessageText,
        SendMessage,  # «💼 Работа» again, so its pin is on top
        PinChatMessage,
        UnpinChatMessage,
    ]
    answer, edited, lifted, lift_pin, unpin = bot.requests
    assert answer.text == texts.ADDRESS_PRIMARY_SET
    addresses = await chat_addresses(repo)
    assert [a.id for a in addresses] == [work.id, home.id]
    assert edited.text == drawn(Screen.ACARD, addresses=addresses, param=str(work.id))[0]
    assert edited.text.endswith(texts.ADDRESS_PRIMARY_NOTE)
    assert texts.BTN_ADDRESS_PRIMARY not in [t for row in menu_rows(edited) for t, _ in row]
    assert lifted.text.startswith(tag_of(WORK))
    assert lifted.disable_notification is True
    assert (lift_pin.message_id, unpin.message_id) == (401, 301)
    bot.requests.clear()

    await send(dp, bot, texts.BTN_ADDRESSES)

    listed = bot.requests[0].text.split("\n")
    assert listed[2] == f"{menu.address_line(addresses[0], texts)} {texts.PRIMARY_MARK}"


async def test_make_primary_of_a_deleted_address_alerts(dp: Dispatcher, bot, repo: Repo) -> None:
    home, work = await two_addresses(repo)
    card = await open_card(dp, bot, work.id)
    await repo.delete_address(CHAT, work.id)

    await tap(dp, bot, button(card, texts.BTN_ADDRESS_PRIMARY), message_id=600)

    answer, edited = bot.requests
    assert (answer.text, answer.show_alert) == (texts.ADDRESS_GONE, True)
    assert edited.text == drawn(Screen.ALIST, addresses=(home,))[0]
    assert await repo.addresses_of(CHAT) == [home]


@pytest.mark.parametrize("lang", ["uk", "ru"])
async def test_the_old_change_address_button_opens_the_list_with_several(
    dp: Dispatcher, bot, repo: Repo, lang: Lang
) -> None:
    await two_addresses(repo)

    await send(dp, bot, tx(lang).BTN_CHANGE_ADDRESS)

    (answer,) = bot.requests
    assert isinstance(answer, SendMessage)
    assert (answer.text, answer.reply_markup) == drawn(
        Screen.ALIST, addresses=await chat_addresses(repo)
    )
    assert await flow_state(dp, bot).get_state() is None


@pytest.mark.parametrize("text", [UK.BTN_ADDRESSES, RU.BTN_ADDRESSES, "/address"])
async def test_the_address_list_opens_in_a_new_message_and_an_address_flow_keeps_waiting(
    dp: Dispatcher, bot, repo: Repo, server: YasnoServer, text: str
) -> None:
    home, work = await two_addresses(repo)
    await start_flow(dp, bot, target=work.id)

    await send(dp, bot, text)

    (answer,) = bot.requests
    assert isinstance(answer, SendMessage)
    assert (answer.text, answer.reply_markup) == drawn(Screen.ALIST, addresses=(home, work))
    assert server.requests == []
    assert await flow_state(dp, bot).get_state() == address_module.AddressForm.address.state
    assert await address_module.flow_target(flow_state(dp, bot)) == work.id


async def test_start_lists_every_address(dp: Dispatcher, bot, repo: Repo) -> None:
    home, work = await two_addresses(repo)

    await send(dp, bot, "/start")

    (answer,) = bot.requests
    items = f"{menu.address_line(home, texts)}\n{menu.address_line(work, texts)}"
    assert answer.text == f"{texts.START}\n\n{texts.CURRENT_ADDRESSES.format(items=items)}"
    assert answer.reply_markup == keyboards.main_menu(texts)


async def test_start_with_one_address_shows_it(dp: Dispatcher, bot, repo: Repo) -> None:
    await add_address(repo, CHAT, 900, LESI, "5", "53.1")

    await send(dp, bot, "/start")

    (answer,) = bot.requests
    current = texts.CURRENT_ADDRESS.format(address=f"{LESI}, 5", group="53.1")
    assert answer.text == f"{texts.START}\n\n{current}"


# v3 settings buttons stay on clients: each still gets an answer (`menu.upgrade`).


async def plan3_addresses(dp: Dispatcher, repo: Repo, count: int) -> tuple[Address, ...]:
    """`count` addresses; the first one's schedule message 301 is pinned."""
    if count:
        await pin(dp, await add_address(repo, CHAT, 900, LESI, "5", "53.1"), 301)
    if count == 2:
        await add_address(repo, CHAT, 950, PRYIMACHENKO, "3", "22.1", name=WORK, pin=False)
    return await chat_addresses(repo)


@pytest.mark.parametrize("count", [0, 1, 2])
@pytest.mark.parametrize("data", ["m:addr::", "m:bank::"])
async def test_plan3_address_screens_open_the_list_or_the_only_address(
    dp: Dispatcher, bot, repo: Repo, count: int, data: str
) -> None:
    addresses = await plan3_addresses(dp, repo, count)
    bot.requests.clear()

    await tap(dp, bot, data, message_id=600)

    assert bot.calls == [AnswerCallbackQuery, EditMessageText]
    answer, edited = bot.requests
    assert answer.text is None
    if data == "m:bank::" and count == 1:
        expected = drawn(Screen.ABANK, addresses=addresses, param=str(addresses[0].id))
    else:
        expected = drawn(Screen.ALIST, addresses=addresses)
    assert (edited.text, edited.reply_markup) == expected


@pytest.mark.parametrize("count", [0, 1, 2])
async def test_plan3_change_address_button(dp: Dispatcher, bot, repo: Repo, count: int) -> None:
    addresses = await plan3_addresses(dp, repo, count)
    bot.requests.clear()

    await tap(dp, bot, "m:addr:ask:", message_id=600)

    if count == 2:
        answer, edited = bot.requests
        assert (answer.text, answer.show_alert) == (texts.MENU_UPDATED, False)
        assert edited.text == drawn(Screen.ALIST, addresses=addresses)[0]
        return
    assert bot.calls == [SendMessage, AnswerCallbackQuery]
    assert bot.requests[0].text == texts.ASK_ADDRESS
    bot.requests.clear()

    await send(dp, bot, "Пчілки 1")

    (stored,) = await repo.addresses_of(CHAT)
    assert stored.street_label == PCHILKY
    if count == 1:
        assert stored.id == addresses[0].id  # changed in place


@pytest.mark.parametrize("count", [0, 1, 2])
async def test_plan3_bank_button(dp: Dispatcher, bot, repo: Repo, count: int) -> None:
    addresses = await plan3_addresses(dp, repo, count)
    bot.requests.clear()

    await tap(dp, bot, "m:addr:bank:right", message_id=600)

    banks = [a.bank for a in await repo.addresses_of(CHAT)]
    if count == 0:
        (answer,) = bot.requests
        assert (answer.text, answer.show_alert) == (texts.ADDRESS_NEEDED, True)
        assert await repo.get_settings(CHAT) is None  # nothing stored, not even a user
        return
    answer, edited = bot.requests
    if count == 1:
        assert (answer.text, answer.show_alert) == (texts.BANK_SAVED, False)
        assert banks == ["right"]
        stored = await chat_addresses(repo)
        assert edited.text == drawn(Screen.ACARD, addresses=stored, param=str(stored[0].id))[0]
    else:
        assert (answer.text, answer.show_alert) == (texts.CHOOSE_ADDRESS_FIRST, True)
        assert banks == [None, None]
        assert edited.text == drawn(Screen.ALIST, addresses=addresses)[0]


@pytest.mark.parametrize("count", [0, 1, 2])
async def test_plan3_pin_switch(dp: Dispatcher, bot, repo: Repo, count: int) -> None:
    addresses = await plan3_addresses(dp, repo, count)
    bot.requests.clear()

    await tap(dp, bot, "m:sch:pin:0", message_id=600)

    if count == 1:
        assert bot.calls == [AnswerCallbackQuery, EditMessageText, UnpinChatMessage]
        answer, edited, unpin = bot.requests
        assert answer.text == texts.SETTINGS_SAVED
        assert unpin.message_id == 301
        (stored,) = await repo.addresses_of(CHAT)
        assert stored.pin is False
        assert await repo.get_pin(stored.id) is None
        assert edited.text == drawn(Screen.ACARD, addresses=(stored,), param=str(stored.id))[0]
        return
    assert bot.calls == [AnswerCallbackQuery, EditMessageText]
    answer, edited = bot.requests
    assert answer.text == texts.MENU_UPDATED
    assert edited.text == drawn(Screen.ALIST, addresses=addresses)[0]
    assert await chat_addresses(repo) == addresses  # nothing changed


async def test_plan3_pin_switch_on_pins_the_only_address_again(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    address = await add_address(repo, CHAT, 900, LESI, "5", "53.1", pin=False)
    answer_with_ids(bot, 401)

    await tap(dp, bot, "m:sch:pin:1", message_id=600)

    assert bot.calls == [AnswerCallbackQuery, EditMessageText, SendMessage, PinChatMessage]
    assert bot.requests[0].text == texts.SETTINGS_SAVED
    assert (await repo.get_address(CHAT, address.id)).pin is True
    assert (await repo.get_pin(address.id)).message_id == 401


async def three_addresses(repo: Repo) -> tuple[Address, Address, Address]:
    """The primary «🏠 Дом», a muted «Офис» and «Дача» with its pin off."""
    home = await add_address(repo, CHAT, 900, LESI, "5", "53.1")
    office = await add_address(
        repo, CHAT, 950, PRYIMACHENKO, "3", "22.1", name="Офис", notify=False
    )
    dacha = await add_address(repo, CHAT, 2194, SPORTYVNA, "5", "12.1", name="Дача", pin=False)
    return home, office, dacha


async def test_refresh_sends_one_reply_per_address_with_the_primary_last(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    home, office, dacha = await three_addresses(repo)
    answer_with_ids(bot, 401, 402, 403)

    await send(dp, bot, texts.BTN_REFRESH)

    assert bot.calls == [
        SendChatAction,
        SendMessage,  # «Дача»: its pin is off
        SendMessage,  # «Офис», muted but shown
        PinChatMessage,
        SendMessage,  # the primary last, so its pin is on top: no lift needed
        PinChatMessage,
    ]
    action, dacha_reply, office_reply, office_pin, home_reply, home_pin = bot.requests
    assert action.action == "typing"
    assert dacha_reply.text.startswith(tag_of("Дача"))
    assert office_reply.text.startswith(tag_of("Офис"))
    assert home_reply.text.startswith(tag_of(None))
    assert "группа 12.1" in dacha_reply.text
    assert dacha_reply.reply_markup == keyboards.main_menu(texts)  # never pinned
    assert (office_reply.reply_markup, home_reply.reply_markup) == (None, None)
    assert (office_pin.message_id, home_pin.message_id) == (402, 403)
    assert await repo.get_pin(dacha.id) is None
    assert (await repo.get_pin(office.id)).kind == PinKind.REFRESH
    assert (await repo.get_pin(office.id)).message_id == 402
    assert (await repo.get_pin(home.id)).message_id == 403


async def test_refresh_waits_out_flood_control_and_sends_every_reply(
    dp: Dispatcher, bot, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await three_addresses(repo)
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(refresh_module, "sleep", sleep)
    answer_with_ids(bot, 401)
    bot.add_result_for(
        SendMessage,
        ok=False,
        error_code=429,
        description="Too Many Requests: retry after 1",
        retry_after=1,
    )

    await send(dp, bot, texts.BTN_REFRESH)

    assert waited == [1]
    sent = bot.requests_of(SendMessage)
    assert len(sent) == 4  # the second reply was sent again
    assert [r.text.split("\n")[0] for r in sent] == [
        tag_of("Дача").rstrip("\n"),
        tag_of("Офис").rstrip("\n"),
        tag_of("Офис").rstrip("\n"),
        tag_of(None).rstrip("\n"),
    ]
    assert len(bot.requests_of(PinChatMessage)) == 2


async def test_refresh_skips_a_reply_flood_control_keeps_refusing(
    dp: Dispatcher, bot, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, office, _ = await three_addresses(repo)

    async def sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(refresh_module, "sleep", sleep)
    answer_with_ids(bot, 401)
    for _ in range(refresh_module.MAX_ATTEMPTS):
        bot.add_result_for(
            SendMessage,
            ok=False,
            error_code=429,
            description="Too Many Requests: retry after 1",
            retry_after=1,
        )

    await send(dp, bot, texts.BTN_REFRESH)

    replies = bot.requests_of(SendMessage)
    assert len(replies) == 2 + refresh_module.MAX_ATTEMPTS  # «Офис» given up, then the primary
    assert replies[-1].text.startswith(tag_of(None))
    assert await repo.get_pin(office.id) is None
    assert await repo.get_pin(home.id) is not None


# --- «💡 Есть ли свет?», /light and the legacy 📊 and /stats (v9) -----------------

LIGHT_TRIGGERS = ["/light", UK.BTN_LIGHT, RU.BTN_LIGHT, "свет", "Світло!", "есть ли свет"]
LIGHT_TRIGGERS += ["Чи є світло?", "light"]
# v7's statistics, removed on 2026-10-24: old keyboards and habits still send them.
LEGACY_STATS_TRIGGERS = ["/stats", UK.BTN_STATS, RU.BTN_STATS, "статистика", "Stats"]
CHECKED = NOW - timedelta(minutes=4)  # the street's last DTEK answer, 07:56
STAMPED = NOW - timedelta(minutes=5)  # DTEK's update stamp of that answer, 07:55
ACCIDENT = DtekRecord(
    datetime(2026, 10, 13, 7, 30, tzinfo=KYIV),
    datetime(2026, 10, 13, 11, 30, tzinfo=KYIV),
    "2",
    OutageClass.ACCIDENT,
)
# The literal answers (ru) with these rows and plans at 08:00: the primary, 53.1, is off by
# the plan 07:00-10:00 and DTEK has no record; «💼 Работа», 22.1, has an open accident.
HOME_OFF = "⚫ По графику света нет до 10:00 (ДТЭК, 07:55)"
WORK_ACCIDENT = "🔴 Света нет — авария, с 07:30, ориентировочно до 11:30 (ДТЭК, 07:55)"


def dtek_row(
    address: Address,
    phase: Phase = Phase.NONE,
    found: DtekRecord | None = None,
    *,
    match: DtekMatch = DtekMatch.OK,
    checked: datetime = CHECKED,
) -> DtekStatus:
    """A `dtek_status` row of `address` as the DTEK poller writes it."""
    stamp = checked - timedelta(minutes=1)
    return DtekStatus(address.id, match, checked, HouseState(phase, found), checked, stamp)


async def store_plan(repo: Repo, group: str, off: range = range(0)) -> None:
    """Today's published schedule of `group`, off in the slots `off`, on otherwise."""
    slots = tuple(SlotState.OFF if i in off else SlotState.ON for i in range(SLOTS_PER_DAY))
    day = ScheduleDay(group, NOW.date(), DayStatus.SCHEDULE_APPLIES, slots, "yasno")
    await repo.upsert_schedule_day(day, NOW - timedelta(hours=1))


async def light_addresses(repo: Repo) -> tuple[Address, Address]:
    """`two_addresses` with today's plans: 53.1 off 07:00-10:00, 22.1 on all day."""
    home, work = await two_addresses(repo)
    await store_plan(repo, "53.1", range(14, 20))
    await store_plan(repo, "22.1")
    return home, work


class FakeCheck:
    """A `DtekCheck` that records the address ids it is given and, like the poller,
    stores `rows` before it returns; it can also hang or fail instead."""

    def __init__(
        self, repo: Repo, rows: tuple[DtekStatus, ...] = (), *, hang: bool = False
    ) -> None:
        self.repo = repo
        self.rows = rows
        self.hang = hang
        self.error: Exception | None = None
        self.calls: list[list[int]] = []

    async def __call__(self, address_ids: Any) -> None:
        self.calls.append(list(address_ids))
        if self.hang:
            await asyncio.Event().wait()  # never set: the caller's timeout ends the wait
        if self.error is not None:
            raise self.error
        await self.repo.save_dtek_statuses(self.rows)


def light_dispatcher(bot, repo: Repo, yasno: YasnoClient, check: FakeCheck | None) -> Dispatcher:
    dispatcher = Dispatcher(
        repo=repo, yasno=yasno, pinned=PinnedManager(bot, repo), dtek_check=check
    )
    dispatcher.include_router(make_router())
    return dispatcher


async def light_answer(repo: Repo, t: Texts = texts, *, dtek: bool = True) -> str:
    """The «💡» answer the chat should get at NOW from the stored rows and days (none
    without `dtek`): one block per address, each under its name with 2 or more."""
    addresses = await chat_addresses(repo)
    rows = await repo.dtek_statuses(a.id for a in addresses) if dtek else {}
    blocks = []
    for address in addresses:
        shown = await shown_days(repo, address.group_key, NOW.date())
        status = power_status(
            rows.get(address.id),
            shown.today,
            shown.planned_today,
            NOW,
            tomorrow=shown.tomorrow,
            planned_tomorrow=shown.planned_tomorrow,
        )
        blocks.append(tagged(status_line(status, t), address_tag(address, len(addresses), t.lang)))
    return "\n\n".join(blocks)


@pytest.mark.parametrize("text", [*LIGHT_TRIGGERS, *LEGACY_STATS_TRIGGERS])
async def test_every_trigger_answers_with_the_light_check(
    bot, repo: Repo, yasno: YasnoClient, server: YasnoServer, clock: Clock, text: str
) -> None:
    home, work = await light_addresses(repo)
    check = FakeCheck(repo, (dtek_row(home), dtek_row(work, Phase.OPEN, ACCIDENT)))
    dp = light_dispatcher(bot, repo, yasno, check)

    await send(dp, bot, text)

    assert bot.calls == [SendChatAction, SendMessage]
    action, answer = bot.requests
    assert (action.chat_id, action.action) == (CHAT, "typing")
    assert check.calls == [[home.id, work.id]]  # the chat's ids, the primary first
    assert answer.text == (
        f"{tag_of(None)}{HOME_OFF}\n\n{tag_of(WORK)}{WORK_ACCIDENT}"
    )  # what the check stored
    assert answer.text == await light_answer(repo)
    assert answer.parse_mode == "HTML"
    assert answer.reply_markup == keyboards.main_menu(texts)  # old keyboards heal
    assert bot.requests_of(PinChatMessage) == []  # never pinned
    assert server.requests == []  # not searched as a street


async def test_the_old_statistics_button_gets_the_light_answer(
    bot, repo: Repo, yasno: YasnoClient, clock: Clock
) -> None:
    """Old keyboards keep «📊 Статистика» until their next plain reply (no broadcast,
    owner 2026-10-24): it opens the light check, and that reply brings the new keyboard."""
    home, work = await light_addresses(repo)
    check = FakeCheck(repo, (dtek_row(home), dtek_row(work, Phase.OPEN, ACCIDENT)))

    await send(light_dispatcher(bot, repo, yasno, check), bot, "📊 Статистика")

    answer = bot.requests[-1]
    assert isinstance(answer, SendMessage)
    assert HOME_OFF in answer.text and WORK_ACCIDENT in answer.text
    assert [b.text for b in answer.reply_markup.keyboard[1]] == [
        texts.BTN_LIGHT,
        texts.BTN_SETTINGS,
    ]


async def test_light_with_two_addresses_answers_two_tagged_lines(
    bot, repo: Repo, yasno: YasnoClient, clock: Clock
) -> None:
    home, work = await light_addresses(repo)
    check = FakeCheck(repo, (dtek_row(home), dtek_row(work, Phase.OPEN, ACCIDENT)))

    await send(light_dispatcher(bot, repo, yasno, check), bot, "/light")

    home_block, work_block = bot.requests[-1].text.split("\n\n")
    assert home_block.split("\n") == [f"<b>{texts.ADDRESS_NAME_DEFAULT}</b>", HOME_OFF]
    assert work_block.split("\n") == [f"<b>{WORK}</b>", WORK_ACCIDENT]


async def test_a_single_address_has_no_name_line(
    bot, repo: Repo, yasno: YasnoClient, clock: Clock
) -> None:
    home = await add_address(repo, CHAT, 900, LESI, "5", "53.1")
    await store_plan(repo, "53.1", range(14, 20))
    check = FakeCheck(repo, (dtek_row(home),))

    await send(light_dispatcher(bot, repo, yasno, check), bot, "/light")

    assert bot.requests[-1].text == HOME_OFF
    assert check.calls == [[home.id]]


@pytest.mark.parametrize("text", ["/light", RU.BTN_LIGHT, "/stats", UK.BTN_STATS])
async def test_the_light_check_without_an_address_asks_for_one(
    bot, repo: Repo, yasno: YasnoClient, server: YasnoServer, clock: Clock, text: str
) -> None:
    check = FakeCheck(repo)
    dp = light_dispatcher(bot, repo, yasno, check)

    await send(dp, bot, text)

    (answer,) = bot.requests
    assert isinstance(answer, SendMessage)
    assert answer.text == f"{texts.ADDRESS_NEEDED}\n\n{texts.ASK_ADDRESS}"
    assert answer.reply_markup == keyboards.main_menu(texts)
    assert await flow_state(dp, bot).get_state() == address_module.AddressForm.address.state
    assert await address_module.flow_target(flow_state(dp, bot)) == services.NEW
    assert check.calls == []
    assert server.requests == []


async def test_a_slow_check_falls_back_to_the_stored_state(
    bot,
    repo: Repo,
    yasno: YasnoClient,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.bot.handlers.light")
    monkeypatch.setattr(light_module, "CHECK_TIMEOUT", 0.01)
    home, work = await light_addresses(repo)
    await repo.save_dtek_statuses([dtek_row(home), dtek_row(work, Phase.OPEN, ACCIDENT)])
    check = FakeCheck(repo, hang=True)

    await send(light_dispatcher(bot, repo, yasno, check), bot, "/light")

    assert bot.calls == [SendChatAction, SendMessage]
    assert bot.requests[-1].text == f"{tag_of(None)}{HOME_OFF}\n\n{tag_of(WORK)}{WORK_ACCIDENT}"
    assert check.calls == [[home.id, work.id]]
    (logged,) = [r for r in caplog.records if r.name == "svitlo.bot.handlers.light"]
    assert "stored" in logged.getMessage()
    assert str(CHAT) not in caplog.text  # DTEK log lines name no chat


def test_the_check_waits_20_seconds_at_most() -> None:
    assert light_module.CHECK_TIMEOUT == 20


async def test_a_failing_check_falls_back_to_the_stored_state(
    bot, repo: Repo, yasno: YasnoClient, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    home, work = await light_addresses(repo)
    await repo.save_dtek_statuses([dtek_row(home), dtek_row(work, Phase.OPEN, ACCIDENT)])
    check = FakeCheck(repo)
    check.error = RuntimeError(f"chat {CHAT}")  # a check never raises; if one did

    await send(light_dispatcher(bot, repo, yasno, check), bot, "/light")

    assert bot.requests[-1].text == f"{tag_of(None)}{HOME_OFF}\n\n{tag_of(WORK)}{WORK_ACCIDENT}"
    assert "RuntimeError" in caplog.text
    assert str(CHAT) not in caplog.text


async def test_with_dtek_off_the_light_check_still_answers_without_dtek_data(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    """The kill switch: no `dtek_check`, so no request and no chat action, and old rows
    are not read: «❔ Нет данных ДТЭК» and the plan, never «нет свежих»."""
    home, work = await light_addresses(repo)
    await repo.save_dtek_statuses([dtek_row(home), dtek_row(work, Phase.OPEN, ACCIDENT)])

    await send(dp, bot, "/light")

    (answer,) = bot.requests
    assert answer.text == await light_answer(repo, dtek=False)
    home_block, work_block = answer.text.split("\n\n")
    assert home_block.split("\n")[1:] == [
        texts.POWER_NO_DATA,
        texts.POWER_PLAN["off"].format(until=" до 10:00"),
    ]
    assert work_block.split("\n")[1:] == [
        texts.POWER_NO_DATA,
        texts.POWER_PLAN["on"].format(until=""),
    ]
    assert texts.POWER_STALE["never"] not in answer.text  # nor the one with a time
    assert answer.reply_markup == keyboards.main_menu(texts)


async def test_the_light_check_leaves_the_address_flow_waiting(
    bot, repo: Repo, yasno: YasnoClient, server: YasnoServer, clock: Clock
) -> None:
    home, work = await light_addresses(repo)
    check = FakeCheck(repo, (dtek_row(home), dtek_row(work, Phase.OPEN, ACCIDENT)))
    dp = light_dispatcher(bot, repo, yasno, check)
    await start_flow(dp, bot, target=services.NEW, name="Дача")
    state = flow_state(dp, bot)
    before = (await state.get_state(), await state.get_data())
    assert before[0] == address_module.AddressForm.address.state

    await send(dp, bot, RU.BTN_LIGHT)

    assert bot.requests[-1].text == await light_answer(repo)
    assert (await state.get_state(), await state.get_data()) == before
    assert server.requests == []


async def test_a_ukrainian_chat_gets_the_light_check_in_ukrainian(
    bot, repo: Repo, yasno: YasnoClient, clock: Clock
) -> None:
    home, work = await light_addresses(repo)
    await repo.update_user_settings(CHAT, language="uk")
    check = FakeCheck(repo, (dtek_row(home), dtek_row(work, Phase.OPEN, ACCIDENT)))

    await send(light_dispatcher(bot, repo, yasno, check), bot, "/light", language_code="uk")

    answer = bot.requests[-1]
    assert answer.text == (
        f"<b>{UK.ADDRESS_NAME_DEFAULT}</b>\n⚫ За графіком світла немає до 10:00 (ДТЕК, 07:55)"
        f"\n\n<b>{WORK}</b>\n🔴 Світла немає — аварія, з 07:30, орієнтовно до 11:30 (ДТЕК, 07:55)"
    )
    assert answer.text == await light_answer(repo, UK)
    assert answer.reply_markup == keyboards.main_menu(UK)


async def test_a_channel_emergency_turns_the_plans_power_into_the_emergency_line(
    bot, repo: Repo, yasno: YasnoClient, clock: Clock
) -> None:
    """Release gate S1: DTEK's channel announced Kyiv-wide emergency shutdowns that YASNO
    does not report yet. The plan says on and DTEK has no record, yet the schedule does not
    apply: never «🟢 Свет есть»."""
    home = await add_address(repo, CHAT, 900, LESI, "5", "53.1")
    await store_plan(repo, "53.1")  # on all day
    record = EmergencyRecord("kyiv", True, "on", NOW - timedelta(hours=1), None, "dtek_ua/4601")
    await repo.set_emergency_state(record)
    check = FakeCheck(repo, (dtek_row(home),))
    dp = light_dispatcher(bot, repo, yasno, check)

    await send(dp, bot, "/light")

    freshness = texts.POWER_FRESHNESS.format(time="07:55")
    assert bot.requests[-1].text == texts.POWER_EMERGENCY + freshness
    await repo.set_emergency_state(replace(record, active=False, kind="off", ended_at=NOW))
    await send(dp, bot, "/light")
    assert bot.requests[-1].text == texts.POWER_ON + freshness  # the emergency is over


# --- «🔄 Обновить» with an open DTEK record: the pin line (v9) -------------------

ACCIDENT_PIN = "🔴 Авария (ДТЭК): света нет, ориентировочно до 11:30"


async def test_the_refresh_reply_shows_the_dtek_pin_line_and_its_pin_keeps_it(
    dp: Dispatcher, bot, repo: Repo, clock: Clock
) -> None:
    answer_with_ids(bot, 201, 202, 203)
    await send(dp, bot, "Пчілки 1")  # the confirmation, then the schedule (pinned)
    address = await primary_of(repo)
    assert address is not None
    await repo.save_dtek_statuses([dtek_row(address, Phase.OPEN, ACCIDENT)])
    clock.now = NOW + timedelta(minutes=5)
    bot.requests.clear()

    await send(dp, bot, texts.BTN_REFRESH)

    reply = bot.requests_of(SendMessage)[0]
    assert reply.text.startswith(ACCIDENT_PIN + "\n\n<b>📅 Сегодня, 13 октября · группа 57.1</b>")
    assert (await pin_of(repo)).message_id == 203
    bot.requests.clear()
    await dp["pinned"].refresh(CHAT, clock.now)  # the pin's hash has the line
    assert bot.calls == []

    await repo.save_dtek_statuses([dtek_row(address, Phase.CLOSED, ACCIDENT, checked=clock.now)])
    await dp["pinned"].refresh(CHAT, clock.now)

    (edit,) = bot.requests_of(EditMessageText)
    assert edit.message_id == 203
    assert ACCIDENT_PIN not in edit.text
    assert edit.text.startswith(texts.PIN_HEADING_NEUTRAL)


async def test_a_ukrainian_refresh_reply_shows_the_ukrainian_pin_line(
    dp: Dispatcher, bot, repo: Repo, clock: Clock
) -> None:
    answer_with_ids(bot, 201, 202, 203)
    await send(dp, bot, "Пчілки 1", language_code="uk")  # a new user: stored as uk
    address = await primary_of(repo)
    assert address is not None
    await repo.save_dtek_statuses([dtek_row(address, Phase.OPEN, ACCIDENT)])
    clock.now = NOW + timedelta(minutes=5)
    bot.requests.clear()

    await send(dp, bot, UK.BTN_REFRESH, language_code="uk")

    reply = bot.requests_of(SendMessage)[0]
    line = "🔴 Аварія (ДТЕК): світла немає, орієнтовно до 11:30"
    assert reply.text.startswith(f"{line}\n\n{day_header(UK)}\n")
    bot.requests.clear()
    await dp["pinned"].refresh(CHAT, clock.now)  # pinned with the line it shows
    assert bot.calls == []


async def test_each_refresh_reply_shows_its_own_addresses_pin_line(
    dp: Dispatcher, bot, repo: Repo
) -> None:
    home, office, dacha = await three_addresses(repo)
    planned = replace(ACCIDENT, outage_class=OutageClass.PLANNED)
    rows = [
        dtek_row(home),
        dtek_row(office, Phase.OPEN, ACCIDENT),
        dtek_row(dacha, Phase.OPEN, planned),
    ]
    await repo.save_dtek_statuses(rows)
    answer_with_ids(bot, 401, 402, 403)

    await send(dp, bot, texts.BTN_REFRESH)

    dacha_reply, office_reply, home_reply = bot.requests_of(SendMessage)
    assert office_reply.text.startswith(tag_of("Офис") + ACCIDENT_PIN + "\n\n<b>📅")
    planned_pin = "🔴 Плановые работы (ДТЭК): света нет, ориентировочно до 11:30"
    assert dacha_reply.text.startswith(tag_of("Дача") + planned_pin + "\n\n<b>📅")  # pin off
    assert home_reply.text.startswith(tag_of(None) + "<b>📅")  # no record: no line
    bot.requests.clear()
    await dp["pinned"].refresh(CHAT, NOW)  # both pins' hashes match what they show
    assert bot.calls == []


async def test_the_refresh_reply_during_a_channel_emergency_shows_and_pins_its_view(
    dp: Dispatcher, bot, repo: Repo, clock: Clock
) -> None:
    """The reply becomes the pin: it shows today suspended, as the pin's refresh does."""
    answer_with_ids(bot, 201, 202, 203)
    await send(dp, bot, "Пчілки 1")  # the confirmation, then the schedule (pinned)
    record = EmergencyRecord("kyiv", True, "on", NOW, None, "dtek_ua/4601")
    await repo.set_emergency_state(record)
    clock.now = NOW + timedelta(minutes=5)
    bot.requests.clear()

    await send(dp, bot, texts.BTN_REFRESH)

    reply = bot.requests_of(SendMessage)[0]
    assert texts.STATUS_EMERGENCY in reply.text
    assert texts.PLANNED_HEADING in reply.text
    assert (await pin_of(repo)).message_id == 203
    bot.requests.clear()
    await dp["pinned"].refresh(CHAT, clock.now)  # its hash is of the view it shows
    assert bot.calls == []


# --- /report: the admin report (DTEK and source health) -----------------------------


YESTERDAY = NOW.date() - timedelta(days=1)
DTEK_REF = "0123456789abcdef"


def at_yesterday(hour: int, minute: int = 0) -> datetime:
    return datetime.combine(YESTERDAY, time(hour, minute), tzinfo=KYIV)


async def with_history(repo: Repo) -> None:
    """Yesterday's history: rows the report no longer reads (a start, YASNO's schedule of
    53.1 published the evening before, an air-raid alert, a channel post), a mirror outage,
    an outage of the retired alerts source, and an hour of the DTEK collector with one
    opened record."""
    start = datetime(2026, 10, 10, 12, 0, tzinfo=KYIV)
    await repo.record_events([HistoryEvent(HistoryKind.BOT_START, start, "bot")], start)
    unknown = (SlotState.UNKNOWN,) * SLOTS_PER_DAY
    planned = tuple(SlotState.OFF if 20 <= i < 27 else SlotState.ON for i in range(SLOTS_PER_DAY))
    waiting = ScheduleDay("53.1", YESTERDAY, DayStatus.WAITING, unknown, "yasno")
    published = ScheduleDay("53.1", YESTERDAY, DayStatus.SCHEDULE_APPLIES, planned, "yasno")
    await repo.record_versions([waiting], datetime(2026, 10, 11, 0, 5, tzinfo=KYIV))
    await repo.record_versions([published], datetime(2026, 10, 11, 21, 10, tzinfo=KYIV))
    window = at_yesterday(10)
    poll = dict.fromkeys(POLL_KEYS, 0) | {
        "window_end": (window + timedelta(hours=1)).isoformat(),
        "requests": 14,
        "bootstraps": 1,
        "ok": 12,
        "streets": 1,
        "houses": 2,
    }
    opened = window + timedelta(minutes=12)
    outage = dict.fromkeys(OUTAGE_KEYS) | {
        "phase": "open",
        "class": "accident",
        "type": "2",
        "start": opened.isoformat(),
        "end_est": (opened + timedelta(hours=4)).isoformat(),
        "groups": ["53.1"],
        "plan_at_start": "off",
        "street_houses": 7,
        "street_houses_with_record": 1,
    }
    mirror_ok = at_yesterday(9, 0)
    events = [
        HistoryEvent(HistoryKind.AIR_ALERT_ON, at_yesterday(8), "alerts", ref="a1", key="a:1"),
        HistoryEvent(
            HistoryKind.TG_POST,
            at_yesterday(8, 30),
            "tg",
            scope="kyiv",
            ref="dtek_ua/4600",
            payload={"class": "intraday"},
            key="tg:dtek_ua/4600",
        ),
        HistoryEvent(
            HistoryKind.SOURCE_DOWN,
            at_yesterday(9, 5),
            "mirror",
            payload={"error": "HTTP 503", "last_ok_at": mirror_ok.isoformat()},
            key="down:mirror:1",
        ),
        HistoryEvent(
            HistoryKind.SOURCE_UP,
            at_yesterday(9, 40),
            "mirror",
            payload={"failures": 3, "last_ok_at": mirror_ok.isoformat()},
            key="up:mirror:1",
        ),
        HistoryEvent(
            HistoryKind.SOURCE_DOWN,
            at_yesterday(9, 50),
            "alerts",
            payload={"error": "HTTP 503", "last_ok_at": None},
            key="down:alerts:1",
        ),
        HistoryEvent(
            HistoryKind.SOURCE_UP,
            at_yesterday(10, 20),
            "alerts",
            payload={"failures": 2, "last_ok_at": None},
            key="up:alerts:1",
        ),
        HistoryEvent(HistoryKind.DTEK_POLL, window, "dtek_house", payload=poll, key="dtekpoll:1"),
        HistoryEvent(
            HistoryKind.DTEK_OUTAGE,
            opened + timedelta(minutes=8),
            "dtek_house",
            scope="53.1",
            ref=DTEK_REF,
            payload=outage,
            key=f"dtek:{DTEK_REF}:{opened.isoformat()}:open",
        ),
    ]
    assert await repo.record_events(events, window + timedelta(hours=1)) == len(events)


GROUP_CHAT = -1001234


def admin_dispatcher(bot, repo: Repo, yasno: YasnoClient, admin_chat_id: int) -> Dispatcher:
    dispatcher = Dispatcher(
        repo=repo, yasno=yasno, pinned=PinnedManager(bot, repo), admin_chat_id=admin_chat_id
    )
    dispatcher.include_router(make_router())
    return dispatcher


@pytest.fixture
def admin_dp(bot, repo: Repo, yasno: YasnoClient, clock: Clock) -> Dispatcher:
    """The bot with this test chat as its admin chat (ADMIN_CHAT_ID)."""
    return admin_dispatcher(bot, repo, yasno, CHAT)


def report_title(days: int, t: Texts = texts) -> str:
    first = NOW.date() - timedelta(days=days - 1)
    return t.REPORT_TITLE.format(start=f"{first:%d.%m}", end=f"{NOW.date():%d.%m}", days=days)


def report_head(day: date) -> str:
    return Texts.REPORT_DAY.format(date=f"{day:%d.%m}")


def dtek_day_line(t: Texts) -> str:
    """REPORT_DTEK["day"] of `with_history`'s hour: 14 requests, one opened record."""
    template = t.REPORT_DTEK["day"]
    values: dict[str, object] = {f: 0 for _, f, _, _ in string.Formatter().parse(template) if f}
    values.update(requests=14, opened=1, houses=2, longest=Texts.REPORT_NONE)
    return template.format(**values)


async def test_report_answers_in_the_admin_chat(admin_dp: Dispatcher, bot, repo: Repo) -> None:
    await send(admin_dp, bot, "/report")

    (answer,) = bot.requests  # an empty history fits in one message
    assert isinstance(answer, SendMessage)
    first = NOW.date() - timedelta(days=6)
    empty = build_report([], first=first, last=NOW.date(), now=NOW)
    assert answer.text == "\n\n".join(render_report(empty, texts))
    assert answer.text.startswith(report_title(7))
    assert answer.parse_mode == "HTML"
    assert answer.reply_markup == keyboards.main_menu(texts)  # a private admin chat


@pytest.mark.parametrize(
    ("command", "days"), [("/report 3", 3), ("/report 99", 31), ("/report x", 7), ("/report 0", 1)]
)
async def test_report_takes_the_number_of_days(
    admin_dp: Dispatcher, bot, command: str, days: int
) -> None:
    await send(admin_dp, bot, command)

    assert bot.requests[0].text.startswith(report_title(days))
    shown = "\n\n".join(r.text for r in bot.requests_of(SendMessage))
    assert shown.count("\n\n<b>") == days + 1  # the day blocks and the totals


@pytest.mark.parametrize("t", [UK, RU], ids=["uk", "ru"])
async def test_report_shows_only_the_dtek_block_source_downtime_and_the_dtek_totals(
    admin_dp: Dispatcher, bot, repo: Repo, t: Texts
) -> None:
    """Decided 2026-10-24: /report is about DTEK and source health only. Old
    alert outages still render by name; schedules, alerts and posts add no line."""
    await with_history(repo)

    await send(admin_dp, bot, "/report 7", language_code=t.lang)

    sent = bot.requests_of(SendMessage)
    assert all(utf16_len(message.text) <= MESSAGE_UNITS for message in sent)
    found = "\n\n".join(message.text for message in sent).split("\n\n")
    assert found[0] == report_title(7, t)
    days = [NOW.date() - timedelta(days=n) for n in range(6, -1, -1)]
    mirror = t.REPORT_DOWNTIME.format(
        source=t.SOURCE_NAMES["mirror"],
        start="09:00",
        end="09:40",
        length=t.LENGTH_MINUTES.format(minutes=40),
        error="HTTP 503",
    )
    alerts = t.REPORT_DOWNTIME.format(  # a retired source: an outage it recovered from
        source=t.SOURCE_NAMES["alerts"],
        start="09:50",
        end="10:20",
        length=t.LENGTH_MINUTES.format(minutes=30),
        error="HTTP 503",
    )
    expected = {day: [report_head(day)] for day in days}
    expected[YESTERDAY] += [mirror, alerts, dtek_day_line(t)]  # the first DTEK day
    expected[NOW.date()].append(t.REPORT_DTEK["none"])  # today: no rows yet
    assert found[1:-1] == ["\n".join(expected[day]) for day in days]
    classes = ", ".join(
        f"{t.REPORT_DTEK_CLASSES[c]}: {int(c == 'accident')}" for c in t.REPORT_DTEK_CLASSES
    )
    plans = ", ".join(f"{t.REPORT_DTEK_PLAN[p]}: {int(p == 'off')}" for p in t.REPORT_DTEK_PLAN)
    assert found[-1] == "\n".join(
        [
            t.REPORT_TOTALS,
            dtek_day_line(t),
            t.REPORT_DTEK_TOTALS.format(share="0,0", classes=classes, plans=plans),
            t.REPORT_DTEK_TYPES.format(types=Texts.REPORT_NONE),
        ]
    )


async def test_report_failure_is_answered_and_logged(
    admin_dp: Dispatcher,
    bot,
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(repo, "history_events_between", broken)

    with caplog.at_level(logging.INFO, logger="svitlo.bot.handlers.admin"):
        await send(admin_dp, bot, "/report")

    (answer,) = bot.requests
    assert answer.text == texts.REPORT_FAILED
    (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert error.exc_info is not None and "disk I/O error" in str(error.exc_info[1])


async def test_report_logs_its_size(
    admin_dp: Dispatcher, bot, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="svitlo.bot.handlers.admin"):
        await send(admin_dp, bot, "/report 5")

    assert "/report: 5 days, 1 message(s)" in caplog.text


async def test_report_outside_the_admin_chat_is_other_text(
    admin_dp: Dispatcher, bot, repo: Repo
) -> None:
    await add_address(repo, OTHER_CHAT, 900, LESI, "5", "53.1")

    await send(admin_dp, bot, "/report", chat_id=OTHER_CHAT)

    (answer,) = bot.requests
    assert answer.text == texts.OTHER_TEXT


async def test_report_without_an_admin_chat_is_other_text(dp: Dispatcher, bot, repo: Repo) -> None:
    await add_address(repo, CHAT, 900, LESI, "5", "53.1")

    await send(dp, bot, "/report")

    (answer,) = bot.requests
    assert answer.text == texts.OTHER_TEXT


async def test_report_in_a_group_admin_chat_carries_no_reply_keyboard(
    bot, repo: Repo, yasno: YasnoClient, clock: Clock
) -> None:
    group_dp = admin_dispatcher(bot, repo, yasno, GROUP_CHAT)
    update_id = next(_ids)
    message = Message(
        message_id=update_id,
        date=datetime.now(UTC),
        chat=Chat(id=GROUP_CHAT, type="supergroup", title="Admins"),
        from_user=_user(),
        text="/report 2",
    )

    await group_dp.feed_update(bot, Update(update_id=update_id, message=message))

    (answer,) = bot.requests
    assert answer.chat_id == GROUP_CHAT
    assert answer.text.startswith(report_title(2))
    assert answer.reply_markup is None
