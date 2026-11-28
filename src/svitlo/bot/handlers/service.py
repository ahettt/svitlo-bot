"""Service messages: the notice Telegram leaves in the chat when the bot pins a message.

Every schedule message is pinned silently (`svitlo.bot.pinned.PinnedManager`), yet each
pin still adds «Свiтло закрепил(а) «…»» to the private chat. The notice reaches the bot
as a message whose author is the bot itself, with ``pinned_message`` set, and carries no
text. This router deletes it, so only the schedule messages remain. Notices of pins the
user makes are left alone.
"""

import logging
from asyncio import sleep

from aiogram import Bot, F, Router
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramRetryAfter,
)
from aiogram.methods import DeleteMessage
from aiogram.types import Message

from svitlo.bot.handlers.common import FromThisBot

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3  # while Telegram answers with flood control (RetryAfter)
MAX_ERROR_CHARS = 300  # of an error in the log: a non-JSON answer embeds a whole HTML page

# Substrings of Telegram's "Bad Request" descriptions, compared in lower case: the notice
# is gone already, or too old to delete.
_NOT_DELETABLE = ("message to delete not found", "message can't be deleted")


async def on_own_pin_notice(message: Message, bot: Bot) -> None:
    """Delete the bot's own pin notice: the notice itself, never the pinned message.

    ``message.pinned_message`` is the schedule message; deleting it would end the pin.
    Flood control is waited out up to `MAX_ATTEMPTS` times. Every failure is logged and
    nothing propagates; the FSM and the stored pin records are not touched.
    """
    chat_id, message_id = message.chat.id, message.message_id
    method = DeleteMessage(chat_id=chat_id, message_id=message_id)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            await bot(method)
        except TelegramRetryAfter as exc:
            if attempt < MAX_ATTEMPTS:
                log.warning("Flood control on a pin notice; retrying in %s s", exc.retry_after)
                await sleep(exc.retry_after)
        except TelegramBadRequest as exc:
            if any(marker in exc.message.lower() for marker in _NOT_DELETABLE):
                log.info(
                    "Pin notice %s in chat %s not deleted: %s", message_id, chat_id, exc.message
                )
            else:
                _warn(message_id, chat_id, exc)
            return
        except (TelegramAPIError, ClientDecodeError) as exc:  # the latter: not JSON
            _warn(message_id, chat_id, exc)
            return
        else:
            log.info("Pin notice %s deleted in chat %s", message_id, chat_id)
            return
    log.warning("Flood control: pin notice %s in chat %s not deleted", message_id, chat_id)


def _warn(message_id: int, chat_id: int, exc: Exception) -> None:
    error = str(exc)[:MAX_ERROR_CHARS]
    log.warning("Pin notice %s in chat %s not deleted: %s", message_id, chat_id, error)


def make_router() -> Router:
    """The bot's own pin notices, in any FSM state (no StateFilter)."""
    router = Router(name="service")
    router.message.register(on_own_pin_notice, F.pinned_message, FromThisBot())
    return router
