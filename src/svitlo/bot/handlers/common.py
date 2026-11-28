"""Helpers shared by the handlers: inline-button messages, a filter for typed words and
one for the bot's own messages."""

from collections.abc import Iterable

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Filter
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

_NOT_MODIFIED = "message is not modified"


class Words(Filter):
    """A text message that is one of `words`, compared by letters only, ignoring case.

    Spaces, punctuation, digits and emojis are left out, so «Настройки!», «⚙️ настройки»
    and «НАСТРОЙКИ» all match «настройки», while a longer phrase does not.
    """

    def __init__(self, words: Iterable[str]) -> None:
        self.words = frozenset(_letters(word) for word in words)

    async def __call__(self, message: Message) -> bool:
        return message.text is not None and _letters(message.text) in self.words


def _letters(text: str) -> str:
    return "".join(char for char in text if char.isalpha()).casefold()


class FromThisBot(Filter):
    """A message the bot itself is the author of, such as the notice its pin leaves.

    Async on purpose: aiogram runs a sync filter in a worker thread.
    """

    async def __call__(self, message: Message, bot: Bot) -> bool:
        return message.from_user is not None and message.from_user.id == bot.id


def callback_chat_id(callback: CallbackQuery) -> int:
    """The chat of the tapped button's message, or the user's private chat."""
    return callback.message.chat.id if callback.message else callback.from_user.id


async def edit_callback_message(
    callback: CallbackQuery, markup: InlineKeyboardMarkup | None, text: str | None = None
) -> None:
    """Edit the message with the tapped button: its text and buttons, or only the buttons.

    Without `markup` the buttons are removed. Repeating the same edit (a double tap) is
    not an error.
    """
    message = callback.message
    if not isinstance(message, Message):
        return  # Telegram no longer gives the bot this message
    try:
        if text is None:
            await message.edit_reply_markup(reply_markup=markup)
        else:
            await message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except TelegramBadRequest as exc:
        if _NOT_MODIFIED not in exc.message.lower():
            raise
