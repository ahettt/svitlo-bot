"""Application wiring: bot and handlers, database, the shared HTTP client and the jobs.

`run` owns the resources: the database and the HTTP clients (the shared one, and DTEK's
own, whose cookie jar a DTEK block clears) stay open around polling, the scheduler starts
in the dispatcher's startup hook and stops in its shutdown hook, and aiogram handles
SIGINT/SIGTERM and closes the bot session.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import partial

import httpx
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import ClientDecodeError, TelegramAPIError
from aiogram.types import BotCommand
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pydantic import SecretStr

from svitlo.bot.handlers import make_router
from svitlo.bot.pinned import PinnedManager
from svitlo.bot.texts import RU, UK
from svitlo.config import Settings
from svitlo.emergency.feed import fetch_posts
from svitlo.engine.jobs import Engine
from svitlo.engine.notifier import Notifier
from svitlo.sources.dtek import DtekHouseClient
from svitlo.sources.http import make_client
from svitlo.sources.mirror import MirrorClient
from svitlo.sources.yasno import YasnoClient
from svitlo.storage.db import Database
from svitlo.storage.repo import Repo
from svitlo.timeutil import KYIV

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class App:
    dispatcher: Dispatcher
    scheduler: AsyncIOScheduler
    engine: Engine


def build_app(
    bot: Bot,
    db: Database,
    http: httpx.AsyncClient,
    admin_chat_id: int | None,
    *,
    dtek_http: httpx.AsyncClient | None = None,
    history_ref_key: SecretStr | None = None,
) -> App:
    """Wire the handlers and the jobs around one bot, database and HTTP client.

    DTEK's per-house status is polled through `dtek_http`, an HTTP client of its own: a
    DTEK block clears its cookie jar. Handlers get its on-demand check as ``dtek_check``.
    None turns it off: no client, no job, no request, no row, and ``dtek_check`` is None.
    `history_ref_key` names its houses in the history; without it the names change on
    every restart.
    """
    repo = Repo(db)
    yasno = YasnoClient(http)
    pinned = PinnedManager(bot, repo)  # one instance for handlers and jobs: it locks per chat
    notifier = Notifier(bot, repo, pinned, admin_chat_id)
    dtek_house = DtekHouseClient(dtek_http) if dtek_http is not None else None
    if dtek_house is None:
        log.info("DTEK house: off (DTEK_HOUSE_ENABLED=false)")
    else:
        log.info("DTEK house: on")
    engine = Engine(
        repo=repo,
        yasno=yasno,
        mirror=MirrorClient(http),
        fetch_posts=partial(fetch_posts, http),
        pinned=pinned,
        notifier=notifier,
        dtek_house=dtek_house,
        history_ref_key=history_ref_key,
    )
    # A run delayed by a busy loop or a suspended host still happens, late, once.
    scheduler = AsyncIOScheduler(timezone=KYIV, job_defaults={"misfire_grace_time": None})
    dispatcher = Dispatcher(
        repo=repo,
        yasno=yasno,
        pinned=pinned,
        on_schedule_change=notifier.schedule_changed,
        dtek_check=engine.dtek_check,  # None while DTEK_HOUSE_ENABLED is false
        admin_chat_id=admin_chat_id,  # the only chat where /report answers
    )
    dispatcher.include_router(make_router())

    async def on_startup() -> None:
        await _set_commands(bot)
        await engine.load()
        engine.schedule(scheduler)
        scheduler.start()
        log.info("Scheduler started: %s", ", ".join(job.id for job in scheduler.get_jobs()))

    async def on_shutdown() -> None:
        await engine.shutdown(scheduler)
        log.info("Scheduler stopped")

    dispatcher.startup.register(on_startup)
    dispatcher.shutdown.register(on_shutdown)
    return App(dispatcher, scheduler, engine)


async def _set_commands(bot: Bot) -> None:
    """Fill the bot's command menu, which follows the Telegram app language: Ukrainian by
    default, Russian for Russian apps.

    Each list is set on its own, so a failure is logged and skips neither the other list
    nor the bot's start.
    """
    for t, language_code in ((UK, None), (RU, "ru")):
        commands = [BotCommand(command=c, description=d) for c, d in t.BOT_COMMANDS.items()]
        try:
            await bot.set_my_commands(commands, language_code=language_code)
        except (TelegramAPIError, ClientDecodeError):  # the latter: an answer that is not JSON
            log.warning("Could not set the bot commands (%s)", t.lang, exc_info=True)


async def run(settings: Settings) -> None:
    """Run the bot (long polling) until SIGINT or SIGTERM."""
    logging.getLogger("apscheduler").setLevel(logging.WARNING)  # it logs every run at INFO
    if settings.ADMIN_CHAT_ID is None:
        log.warning("ADMIN_CHAT_ID is not set: admin alerts go to the log only")
    bot = Bot(
        settings.BOT_TOKEN.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    async with (
        Database(settings.DB_PATH) as db,
        make_client() as http,
        make_client() as dtek_http,  # its own cookie jar, which a DTEK block clears
    ):
        app = build_app(
            bot,
            db,
            http,
            settings.ADMIN_CHAT_ID,
            dtek_http=dtek_http if settings.DTEK_HOUSE_ENABLED else None,
            history_ref_key=settings.HISTORY_REF_KEY,
        )
        await app.dispatcher.start_polling(bot)
