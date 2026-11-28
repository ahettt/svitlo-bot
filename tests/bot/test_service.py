"""The service router deletes the bot's own pin notices, and only them (mocked bot session)."""

import itertools
import logging
from datetime import UTC, datetime
from typing import Any

import pytest
from aiogram import Dispatcher
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.methods import DeleteMessage
from aiogram.types import Chat, InaccessibleMessage, Message, Update, User

import svitlo.bot.handlers.service as service

CHAT = 1001
BOT_ID = 42  # MockedBot's token is "42:TEST"
NOTICE = 900  # the «Свiтло закрепил(а) «…»» notice
PINNED = 899  # the schedule message the notice is about
LOGGER = "svitlo.bot.handlers.service"
NOT_DELETED = f"Pin notice {NOTICE} in chat {CHAT} not deleted: "

_ids = itertools.count(1)


def pin_notice(*, from_id: int = BOT_ID, accessible: bool = True) -> Update:
    """The service message Telegram adds when `from_id` pins message `PINNED`."""
    chat = Chat(id=CHAT, type="private")
    pinned: Message | InaccessibleMessage
    if accessible:
        pinned = Message(message_id=PINNED, date=datetime.now(UTC), chat=chat, text="🗓 График")
    else:
        pinned = InaccessibleMessage(chat=chat, message_id=PINNED)
    author = User(id=from_id, is_bot=from_id == BOT_ID, first_name="Свiтло")
    message = Message(
        message_id=NOTICE,
        date=datetime.now(UTC),
        chat=chat,
        from_user=author,
        pinned_message=pinned,
    )
    return Update(update_id=next(_ids), message=message)


def bot_text_message() -> Update:
    """A plain message from the bot itself: not a pin notice."""
    message = Message(
        message_id=NOTICE,
        date=datetime.now(UTC),
        chat=Chat(id=CHAT, type="private"),
        from_user=User(id=BOT_ID, is_bot=True, first_name="Свiтло"),
        text="🗓 График",
    )
    return Update(update_id=next(_ids), message=message)


@pytest.fixture
def dp() -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher.include_router(service.make_router())
    return dispatcher


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits of flood control, recorded instead of slept."""
    waited: list[float] = []

    async def record(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(service, "sleep", record)
    return waited


@pytest.fixture
def logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO, logger=LOGGER)
    return caplog


def deletes(bot) -> list[tuple[int | str, int]]:
    return [(r.chat_id, r.message_id) for r in bot.requests_of(DeleteMessage)]


def records(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == level]


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def refuse(bot, *, error_code: int, description: str, retry_after: int | None = None) -> None:
    bot.add_result_for(
        DeleteMessage,
        ok=False,
        error_code=error_code,
        description=description,
        retry_after=retry_after,
    )


class _BadGateway(BaseRequestMiddleware):
    """Telegram's front proxy answers the request with an HTML 502 page (not JSON)."""

    async def __call__(self, make_request: Any, bot: Any, method: Any) -> Any:
        bot.session.requests.append(method)
        page = "<html><body><h1>502 Bad Gateway</h1>" + "x" * 1000 + "</body></html>"
        bot.session.check_response(bot=bot, method=method, status_code=502, content=page)
        return await make_request(bot, method)  # pragma: no cover - check_response raises


# --- The bot's own notice -----------------------------------------------------


async def test_the_bots_own_pin_notice_is_deleted(
    dp: Dispatcher, bot, logs: pytest.LogCaptureFixture
) -> None:
    result = await dp.feed_update(bot, pin_notice())

    assert result is not UNHANDLED
    assert bot.calls == [DeleteMessage]  # nothing sent, pinned or unpinned
    assert deletes(bot) == [(CHAT, NOTICE)]
    assert records(logs, logging.INFO) == [f"Pin notice {NOTICE} deleted in chat {CHAT}"]
    assert warnings(logs) == []


async def test_a_notice_about_an_inaccessible_message_is_deleted_too(dp: Dispatcher, bot) -> None:
    result = await dp.feed_update(bot, pin_notice(accessible=False))

    assert result is not UNHANDLED
    assert deletes(bot) == [(CHAT, NOTICE)]


@pytest.mark.parametrize("accessible", [True, False])
async def test_the_pinned_schedule_message_itself_is_never_deleted(
    dp: Dispatcher, bot, sleeps: list[float], accessible: bool
) -> None:
    refuse(bot, error_code=429, description="Too Many Requests: retry after 1", retry_after=1)
    refuse(bot, error_code=400, description="Bad Request: message to delete not found")

    await dp.feed_update(bot, pin_notice(accessible=accessible))
    await dp.feed_update(bot, pin_notice(accessible=accessible))

    assert deletes(bot) == [(CHAT, NOTICE)] * 3
    assert all(r.message_id != PINNED for r in bot.requests_of(DeleteMessage))


@pytest.mark.parametrize("update", [pin_notice(from_id=CHAT), bot_text_message()])
async def test_anything_but_the_bots_pin_notice_is_left_alone(
    dp: Dispatcher, bot, update: Update
) -> None:
    result = await dp.feed_update(bot, update)

    assert result is UNHANDLED
    assert bot.requests == []


# --- Telegram refuses ----------------------------------------------------------


@pytest.mark.parametrize(
    "description",
    ["Bad Request: message to delete not found", "Bad Request: message can't be deleted"],
)
async def test_a_notice_that_cannot_be_deleted_is_logged_at_info(
    dp: Dispatcher, bot, logs: pytest.LogCaptureFixture, description: str
) -> None:
    refuse(bot, error_code=400, description=description)

    result = await dp.feed_update(bot, pin_notice())

    assert result is not UNHANDLED
    assert deletes(bot) == [(CHAT, NOTICE)]
    assert records(logs, logging.INFO) == [NOT_DELETED + description]
    assert warnings(logs) == []


async def test_flood_control_is_waited_out(
    dp: Dispatcher, bot, sleeps: list[float], logs: pytest.LogCaptureFixture
) -> None:
    refuse(bot, error_code=429, description="Too Many Requests: retry after 1", retry_after=1)

    await dp.feed_update(bot, pin_notice())

    assert deletes(bot) == [(CHAT, NOTICE)] * 2
    assert sleeps == [1]
    assert f"Pin notice {NOTICE} deleted in chat {CHAT}" in records(logs, logging.INFO)


async def test_flood_control_gives_up_after_three_attempts(
    dp: Dispatcher, bot, sleeps: list[float], logs: pytest.LogCaptureFixture
) -> None:
    for _ in range(service.MAX_ATTEMPTS):
        refuse(bot, error_code=429, description="Too Many Requests: retry after 1", retry_after=1)

    result = await dp.feed_update(bot, pin_notice())

    assert result is not UNHANDLED
    assert deletes(bot) == [(CHAT, NOTICE)] * 3
    assert sleeps == [1, 1]
    expected = f"Flood control: pin notice {NOTICE} in chat {CHAT} not deleted"
    assert expected in records(logs, logging.WARNING)
    assert not any("deleted in chat" in m for m in records(logs, logging.INFO))


async def test_a_blocked_bot_is_a_warning(
    dp: Dispatcher, bot, logs: pytest.LogCaptureFixture
) -> None:
    refuse(bot, error_code=403, description="Forbidden: bot was blocked by the user")

    result = await dp.feed_update(bot, pin_notice())

    assert result is not UNHANDLED
    (warning,) = warnings(logs)
    assert warning.startswith(NOT_DELETED)
    assert "bot was blocked by the user" in warning


async def test_another_bad_request_is_a_short_warning(
    dp: Dispatcher, bot, logs: pytest.LogCaptureFixture
) -> None:
    description = "Bad Request: " + "x" * 1000
    refuse(bot, error_code=400, description=description)

    await dp.feed_update(bot, pin_notice())

    (warning,) = warnings(logs)
    assert warning.startswith(NOT_DELETED)
    assert len(warning) <= len(NOT_DELETED) + service.MAX_ERROR_CHARS
    assert records(logs, logging.INFO) == []


async def test_an_undecodable_answer_is_a_short_warning(
    dp: Dispatcher, bot, logs: pytest.LogCaptureFixture
) -> None:
    bot.session.middleware(_BadGateway())

    result = await dp.feed_update(bot, pin_notice())

    assert result is not UNHANDLED
    assert deletes(bot) == [(CHAT, NOTICE)]
    (warning,) = warnings(logs)
    assert warning.startswith(NOT_DELETED)
    assert len(warning) <= len(NOT_DELETED) + service.MAX_ERROR_CHARS
