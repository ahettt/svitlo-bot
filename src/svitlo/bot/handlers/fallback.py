"""The last router: answers every button no other handler took.

Telegram shows a spinner on a tapped button until the bot answers, so an outdated or
unknown button gets an alert instead of nothing.
"""

from aiogram import Router
from aiogram.types import CallbackQuery

from svitlo.bot.texts import Texts


async def on_unknown_button(callback: CallbackQuery, t: Texts) -> None:
    await callback.answer(t.BUTTON_OUTDATED, show_alert=True)


def make_router() -> Router:
    router = Router(name="fallback")
    router.callback_query.register(on_unknown_button)
    return router
