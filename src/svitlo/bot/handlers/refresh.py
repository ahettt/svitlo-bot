"""«🔄 Обновить»: re-check the groups, fetch fresh data, reply with each address's schedule
and pin each reply.

Decided 2026-10-17: one reply per address, muted ones included, the highest
position first, so the primary address's reply comes last and its pin ends up on top.
With 2 or more addresses each reply starts with its address's name.

A reply that is pinned carries no reply keyboard, unlike the bot's plain messages:
Telegram edits only messages without one (Bot API, «Updating messages»), and the pinned
message is kept current by edits. An address with its pin off gets a reply that is never
edited, so it brings the keyboard like any plain reply.

While DTEK has an open accident at an address, its reply shows DTEK's line above the
schedule, as its pinned message does (v9): the reply is rendered from the address's
own days (`ShownDays.dtek`), and its pin is adopted with them. Likewise, while emergency
shutdowns the DTEK channel announced cover the address, the reply shows today suspended
(`pinned.under_emergency`).
"""

import html
import logging
from asyncio import sleep
from dataclasses import replace
from datetime import datetime

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, ReplyKeyboardMarkup

from svitlo.bot import keyboards, services
from svitlo.bot.handlers.address import ask_address
from svitlo.bot.pinned import MAX_ATTEMPTS, PinKind, PinnedManager, address_tag, under_emergency
from svitlo.bot.render import RenderStyle, format_address, style_for
from svitlo.bot.services import NEW, ChangeHandler, GroupStatus, Refreshed
from svitlo.bot.texts import Texts
from svitlo.sources.yasno import YasnoClient
from svitlo.storage.repo import Repo
from svitlo.timeutil import now_kyiv

log = logging.getLogger(__name__)


async def on_refresh(
    message: Message,
    state: FSMContext,
    bot: Bot,
    repo: Repo,
    yasno: YasnoClient,
    pinned: PinnedManager,
    t: Texts,
    on_schedule_change: ChangeHandler | None = None,
) -> None:
    """Reply with the schedule of each address and pin each reply; without an address,
    ask for one.

    An address with its pin off gets the reply keyboard instead, and its reply is never
    offered for pinning, even if the pin is switched on meanwhile: Telegram could not edit
    it. A reply that flood control keeps refusing is skipped, so the others still come;
    the final lift puts the primary's pin back on top if its reply was the one skipped.
    """
    now = now_kyiv()
    chat_id = message.chat.id
    addresses = await repo.addresses_of(chat_id)
    if not addresses:
        await ask_address(message, state, t, t.ADDRESS_NEEDED, target=NEW)
        return
    if len(addresses) > 1:  # several lookups and replies: show that something happens
        await bot.send_chat_action(chat_id, ChatAction.TYPING)
    results = await services.refresh_addresses(yasno, repo, chat_id, now, on_schedule_change)
    settings = await repo.get_user_settings(chat_id)
    style = style_for(settings)
    siblings = len(addresses)
    emergencies = await repo.all_emergency_states()
    for found in results:
        address = found.check.address
        # The group's days with this address's DTEK row, for its line (`ShownDays.dtek`),
        # suspended while the DTEK channel's emergency covers it: as its pin shows them.
        days = found.days.with_dtek(await repo.dtek_status(address.id))
        result = replace(found, days=under_emergency(days, address.bank, emergencies))
        tag = address_tag(address, siblings, style.lang)
        text = _refresh_text(result, now, style, t, tag)
        if not address.pin:
            await _answer(message, text, keyboards.main_menu(t))
            continue
        reply = await _answer(message, text)
        if reply is not None:
            await pinned.adopt(
                chat_id,
                reply.message_id,
                None,
                PinKind.REFRESH,
                now,
                shown=result.days,
                lang=style.lang,
                address_id=address.id,
            )
    try:
        await pinned.lift(chat_id, now)  # a no-op unless the primary's reply was skipped
    except TelegramAPIError as exc:
        log.warning("Primary pin of chat %s not lifted after a refresh: %s", chat_id, exc)


async def _answer(
    message: Message, text: str, markup: ReplyKeyboardMarkup | None = None
) -> Message | None:
    """Reply with `text`, waiting out flood control up to `MAX_ATTEMPTS` attempts; None
    when Telegram still refuses, so the caller goes on with the next address."""
    attempt = 1
    while True:
        try:
            return await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except TelegramRetryAfter as exc:
            if attempt >= MAX_ATTEMPTS:
                log.warning("Reply in chat %s skipped: flood control: %s", message.chat.id, exc)
                return None
            attempt += 1
            await sleep(exc.retry_after)


def _refresh_text(
    result: Refreshed, now: datetime, style: RenderStyle, t: Texts, tag: str | None = None
) -> str:
    """The schedule message with no heading; notes on the group and freshness go first,
    under the address's name `tag` (HTML, `pinned.address_tag`) and DTEK's line of
    `result.days` (`ShownDays.dtek`) when there are these.

    The notes are not the pinned message's heading: later edits leave them out. The
    footer time is when the shown data was fetched.
    """
    address = result.check.address
    notes: list[str] = []
    if result.check.status is GroupStatus.CHANGED:
        notes.append(
            t.GROUP_CHANGED.format(
                old=html.escape(result.check.old_group), new=html.escape(address.group_key)
            )
        )
    elif result.check.status is GroupStatus.NOT_FOUND:
        notes.append(
            t.GROUP_NOT_CONFIRMED.format(
                address=html.escape(format_address(address)), group=html.escape(address.group_key)
            )
        )
    if not result.fresh:
        notes.append(t.REFRESH_FAILED)
    fetched_at = result.days.fetched_at
    return result.days.message(
        "\n".join(notes) or None,
        format_address(address),
        now,
        style=style,
        updated_at=now if result.fresh or fetched_at is None else fetched_at,
        tag=tag,
    )


def make_router() -> Router:
    """The reply button in either language: old keyboards stay on clients after a switch."""
    router = Router(name="refresh")
    router.message.register(on_refresh, F.text.in_(Texts.BTN_REFRESH.variants))
    return router
