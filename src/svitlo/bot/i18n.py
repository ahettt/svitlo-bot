"""The interface language of each Telegram update, for the handlers.

`LanguageMiddleware` is an inner middleware on the root router (`svitlo.bot.handlers`), so
it runs only for an update some handler takes, after that handler's filters. The handler
gets ``lang`` (a `svitlo.lang.Lang`) and ``t`` (the `svitlo.bot.texts.Texts` catalog of
that language) when it declares them.

The language is the chat's stored one. A chat with none yet gets its user's Telegram app
language (`svitlo.lang.language_from_code`), and that is stored at once, so it sticks:
only an explicit switch changes it later. Messages to other users (broadcasts, the
notifier) never use this language; they use each recipient's stored settings.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, Bot
from aiogram.types import Chat, TelegramObject, User

from svitlo.bot.texts import tx
from svitlo.lang import DEFAULT_LANG, language_from_code
from svitlo.storage.repo import Repo, UserSettings

Handler = Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]]


class LanguageMiddleware(BaseMiddleware):
    """Injects ``lang`` and ``t``, and stores the detected language of a new chat.

    It never inserts a users row: only /start and a saved address register a user, and
    the new/known log of /start and the update announcement's ``created_at`` filter rely
    on that. A row without a language (from before languages) gets one before the
    handler runs, so the settings the handler reads carry it. A row the handler itself
    creates gets it right after the handler (`Repo.set_language_if_unset` is UPDATE-only).

    Updates the bot wrote itself, such as the notice its own pin leaves in the chat, carry
    no user language: they get the default and touch no settings at all.
    """

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        user: User | None = data.get("event_from_user")
        bot: Bot = data["bot"]
        if user is None or user.is_bot or user.id == bot.id:
            data["lang"], data["t"] = DEFAULT_LANG, tx(DEFAULT_LANG)
            return await handler(event, data)
        chat: Chat | None = data.get("event_chat")
        chat_id = chat.id if chat is not None else user.id
        repo: Repo = data["repo"]
        raw = await repo.get_settings(chat_id)
        # A default user stores {}: an existing row even though it is falsy.
        stored = UserSettings.from_json(raw).language if raw is not None else None
        lang = stored or language_from_code(user.language_code)
        if raw is not None and stored is None:
            await repo.set_language_if_unset(chat_id, lang)
        data["lang"], data["t"] = lang, tx(lang)
        try:
            return await handler(event, data)
        finally:
            if raw is None:  # stored only if the handler created the row
                await repo.set_language_if_unset(chat_id, lang)
