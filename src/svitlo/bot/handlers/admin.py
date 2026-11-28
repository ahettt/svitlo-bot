"""/report [days]: the admin report, in the admin chat only (``ADMIN_CHAT_ID``).

Decisions: on command only, with no weekly digest (2026-10-20); about DTEK and the
sources' health only (2026-10-24). The report covers the last `DEFAULT_DAYS` Kyiv days by
default, at most `MAX_DAYS`, today included as a partial day (`svitlo.analytics.report`).
It is in neither the «/» menu nor /help.

Anywhere else, or with ``ADMIN_CHAT_ID`` unset, the filter lets the command through to
the address router, which answers it like any other text. The reply follows the chat's
language (`LanguageMiddleware`); in a group admin chat that is the sender's Telegram
language until the group has settings, while admin alerts use the admin chat's stored
language.
"""

import asyncio
import logging
from datetime import date, datetime, time, timedelta

from aiogram import Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, Filter
from aiogram.types import Message

from svitlo.analytics.report import build_report, render_report
from svitlo.bot import keyboards
from svitlo.bot.texts import Texts
from svitlo.storage.repo import Repo
from svitlo.timeutil import KYIV, now_kyiv

log = logging.getLogger(__name__)

DEFAULT_DAYS = 7
MAX_DAYS = 31


class AdminChat(Filter):
    """A message in the admin chat; a group's id works too.

    ``admin_chat_id`` comes from the Dispatcher's workflow data, the way `FromThisBot`
    gets ``bot``; without it no chat is the admin chat. Async on purpose: aiogram runs a
    sync filter in a worker thread.
    """

    async def __call__(self, message: Message, admin_chat_id: int | None = None) -> bool:
        return admin_chat_id is not None and message.chat.id == admin_chat_id


def report_days(args: str | None) -> int:
    """The number of days `/report` was given, from 1 to `MAX_DAYS`; `DEFAULT_DAYS`
    without a number."""
    try:
        days = int(args) if args else DEFAULT_DAYS
    except ValueError:
        return DEFAULT_DAYS
    return min(max(days, 1), MAX_DAYS)


async def on_report(message: Message, command: CommandObject, repo: Repo, t: Texts) -> None:
    """Send the report of the last days, split into messages; on a failure, say so.

    The report is built in a worker thread: a month is thousands of rows of pure work,
    and the event loop must not block. The reply keyboard comes with the last message only in
    a private chat: a group admin chat has no use for it.
    """
    now = now_kyiv()
    days = report_days(command.args)
    today = now.date()
    try:
        messages = await _report(repo, today - timedelta(days=days - 1), today, now, t)
    except Exception:
        log.exception("/report of %d days failed", days)
        await message.answer(t.REPORT_FAILED)
        return
    keyboard = keyboards.main_menu(t) if message.chat.type == "private" else None
    for n, text in enumerate(messages, start=1):
        markup = keyboard if n == len(messages) else None
        await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    log.info("/report: %d days, %d message(s)", days, len(messages))


async def _report(repo: Repo, first: date, last: date, now: datetime, t: Texts) -> list[str]:
    """The report's messages, from the events of the day before `first` up to `now` (an
    outage that began the day before keeps its start)."""
    events = await repo.history_events_between(_midnight(first - timedelta(days=1)), now)
    report = await asyncio.to_thread(build_report, events, first=first, last=last, now=now)
    return render_report(report, t)


def _midnight(day: date) -> datetime:
    """00:00 Kyiv of `day`; Kyiv midnight is never ambiguous."""
    return datetime.combine(day, time(), tzinfo=KYIV)


def make_router() -> Router:
    """/report in the admin chat, in any FSM state (like /settings).

    It goes before the address router, whose catch-all would take the command for text.
    """
    router = Router(name="admin")
    router.message.register(on_report, Command("report"), AdminChat())
    return router
