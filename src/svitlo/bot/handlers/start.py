"""/start and /help."""

import html
import logging

from aiogram import Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from svitlo.bot import keyboards, menu
from svitlo.bot.handlers.address import ask_address
from svitlo.bot.render import format_address
from svitlo.bot.services import NEW
from svitlo.bot.texts import Texts
from svitlo.lang import Lang
from svitlo.storage.repo import Repo
from svitlo.timeutil import now_kyiv

log = logging.getLogger(__name__)


async def on_start(message: Message, state: FSMContext, repo: Repo, lang: Lang, t: Texts) -> None:
    """Register the user and ask for a first address, or show the ones already saved.

    A new user is stored with the chat's language. A first address gets the default name
    without asking. One address is shown with its group, as before v6; several are
    listed by name, the primary first. The chat id is logged: the admin needs it for
    ``ADMIN_CHAT_ID``.
    """
    chat_id = message.chat.id
    created = await repo.add_user(chat_id, now_kyiv(), language=lang)
    log.info("/start from chat_id=%s (%s user)", chat_id, "new" if created else "known")
    addresses = await repo.addresses_of(chat_id)
    if not addresses:
        await ask_address(message, state, t, t.START, target=NEW)
        return
    await state.clear()
    if len(addresses) == 1:
        (address,) = addresses
        current = t.CURRENT_ADDRESS.format(
            address=html.escape(format_address(address)), group=html.escape(address.group_key)
        )
    else:
        current = t.CURRENT_ADDRESSES.format(
            items="\n".join(menu.address_line(address, t) for address in addresses)
        )
    await message.answer(
        f"{t.START}\n\n{current}", parse_mode=ParseMode.HTML, reply_markup=keyboards.main_menu(t)
    )


async def on_help(message: Message, t: Texts) -> None:
    await message.answer(t.HELP, parse_mode=ParseMode.HTML, reply_markup=keyboards.main_menu(t))


def make_router() -> Router:
    router = Router(name="start")
    router.message.register(on_start, CommandStart())
    router.message.register(on_help, Command("help"))
    return router
