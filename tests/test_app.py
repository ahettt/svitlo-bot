"""App wiring: the startup hook starts the jobs, the shutdown hook stops them (no network)."""

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest
from aiogram import Bot
from aiogram.methods import SendMessage, SetMyCommands, TelegramMethod
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pydantic import SecretStr

import svitlo.app as app_module
from svitlo.app import App, build_app, run
from svitlo.bot.services import YASNO_SOURCE
from svitlo.bot.texts import RU, UK
from svitlo.config import Settings
from svitlo.engine.jobs import TG_SOURCE
from svitlo.sources.http import make_client
from svitlo.storage.db import Database
from svitlo.storage.repo import Repo
from svitlo.timeutil import KYIV

FIXTURES = Path(__file__).parent / "fixtures"
JOBS = {
    "poll_yasno",
    "poll_tg",
    "poll_mirror",
    "stale_watch",
    "reresolve_groups",
    "send_reminders",
    "send_digests",
    "announce_update",  # once, 20 s after the start
}
COMMANDS = ["start", "settings", "address", "light", "language", "help"]


def sources(request: httpx.Request) -> httpx.Response:
    """YASNO, the GitHub mirror and the t.me preview, answered from the captured fixtures."""
    if request.url.path.endswith("/planned-outages"):
        body = (FIXTURES / "yasno_planned_outages.json").read_bytes()
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})
    if request.url.host == "raw.githubusercontent.com":
        body = (FIXTURES / "mirror_kyiv.json").read_bytes()
        return httpx.Response(200, content=body, headers={"content-type": "text/plain"})
    if request.url.host == "t.me" and request.url.path == "/s/dtek_ua":
        body = (FIXTURES / "tme_dtek_ua.html").read_bytes()
        return httpx.Response(200, content=body, headers={"content-type": "text/html"})
    raise AssertionError(f"unexpected request {request.url}")


@pytest.fixture
async def app(bot, tmp_path: Path) -> AsyncIterator[tuple[App, Repo]]:
    transport = httpx.MockTransport(sources)
    async with Database(tmp_path / "svitlo.db") as db, make_client(transport=transport) as http:
        yield build_app(bot, db, http, admin_chat_id=None), Repo(db)


async def test_startup_runs_the_polls_and_shutdown_stops_the_scheduler(
    app: tuple[App, Repo],
) -> None:
    application, repo = app

    await application.dispatcher.emit_startup()

    assert application.scheduler.running
    assert {job.id for job in application.scheduler.get_jobs()} == {*JOBS, "midnight_rollover"}
    for _ in range(200):  # the YASNO and t.me polls run right away
        yasno = await repo.get_source_state(YASNO_SOURCE)
        tg = await repo.get_source_state(TG_SOURCE)
        if yasno.last_ok_at and tg.last_ok_at:
            break
        await asyncio.sleep(0.01)
    assert yasno.last_ok_at is not None
    assert tg.last_ok_at is not None
    assert await repo.get_last_post_id("dtek_ua") is not None

    await application.dispatcher.emit_shutdown()

    assert not application.scheduler.running


async def test_startup_asks_no_alert_provider_and_no_ukrenergo_channel(bot, tmp_path: Path) -> None:
    """Their collection stopped on 2026-10-24: no job, no request, no row."""
    asked: list[str] = []

    def recording(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.url.host}{request.url.path}")
        return sources(request)

    transport = httpx.MockTransport(recording)
    async with Database(tmp_path / "svitlo.db") as db, make_client(transport=transport) as http:
        application = build_app(bot, db, http, None)
        repo = Repo(db)
        await application.dispatcher.emit_startup()
        jobs = {job.id for job in application.scheduler.get_jobs()}
        for _ in range(200):  # the YASNO and t.me polls run right away
            if (await repo.get_source_state(TG_SOURCE)).last_ok_at:
                break
            await asyncio.sleep(0.01)
        await application.dispatcher.emit_shutdown()

    assert jobs == {*JOBS, "midnight_rollover"}
    assert not hasattr(application.engine, "poll_alerts")
    assert not hasattr(application.engine, "poll_ukrenergo")
    assert "t.me/s/dtek_ua" in asked  # the other polls ran
    assert not [a for a in asked if "siren" in a or "alerts" in a or "Ukrenergo" in a]
    with closing(sqlite3.connect(tmp_path / "svitlo.db")) as conn:
        rows = conn.execute(
            "SELECT COUNT(*) FROM history_events WHERE kind LIKE 'air_%' OR source = 'ukrenergo'"
        )
        states = conn.execute(
            "SELECT COUNT(*) FROM source_state WHERE source IN ('alerts', 'ukrenergo')"
        )
        assert (rows.fetchone(), states.fetchone()) == ((0,), (0,))
    assert bot.requests_of(SendMessage) == []  # only the command menus went out


async def test_startup_sets_the_bot_commands(bot, app: tuple[App, Repo]) -> None:
    """The «/» menu follows the Telegram app language: Ukrainian by default, Russian for ru."""
    application, _ = app

    await application.dispatcher.emit_startup()
    await application.dispatcher.emit_shutdown()

    default, russian = bot.requests_of(SetMyCommands)
    for request, t, language_code in ((default, UK, None), (russian, RU, "ru")):
        assert request.language_code == language_code
        assert request.scope is None
        assert [c.command for c in request.commands] == list(t.BOT_COMMANDS) == COMMANDS
        assert [c.description for c in request.commands] == list(t.BOT_COMMANDS.values())


async def test_one_failed_command_list_does_not_skip_the_other(
    bot, app: tuple[App, Repo], caplog: pytest.LogCaptureFixture
) -> None:
    application, _ = app
    bot.add_result_for(SetMyCommands, ok=False, error_code=400, description="Bad Request: oops")

    await application.dispatcher.emit_startup()
    await application.dispatcher.emit_shutdown()

    assert [r.language_code for r in bot.requests_of(SetMyCommands)] == [None, "ru"]
    assert caplog.text.count("Could not set the bot commands") == 1


async def test_a_non_json_answer_does_not_skip_the_other_command_list(
    bot, app: tuple[App, Repo], caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An HTML 502 page from Telegram's edge raises ClientDecodeError, not a TelegramAPIError."""
    application, _ = app
    make_request = bot.session.make_request

    async def bad_gateway_first(
        caller: Bot,
        method: TelegramMethod[Any],
        timeout: int | None = None,  # noqa: ASYNC109
    ) -> Any:
        if isinstance(method, SetMyCommands) and not bot.requests_of(SetMyCommands):
            bot.requests.append(method)
            page = "<html><body><h1>502 Bad Gateway</h1></body></html>"
            bot.session.check_response(bot=caller, method=method, status_code=502, content=page)
        return await make_request(caller, method, timeout)

    monkeypatch.setattr(bot.session, "make_request", bad_gateway_first)

    await application.dispatcher.emit_startup()  # the start goes on
    await application.dispatcher.emit_shutdown()

    assert [r.language_code for r in bot.requests_of(SetMyCommands)] == [None, "ru"]
    assert caplog.text.count("Could not set the bot commands") == 1


def refuse_dtek(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"DTEK asked at wiring: {request.method} {request.url}")


async def test_a_dtek_client_wires_the_poll_and_asks_nothing_at_wiring(bot, tmp_path: Path) -> None:
    async with (
        Database(tmp_path / "svitlo.db") as db,
        make_client() as http,
        make_client(transport=httpx.MockTransport(refuse_dtek)) as dtek_http,
    ):
        wired = build_app(bot, db, http, None, dtek_http=dtek_http)
        unwired = build_app(bot, db, http, None)
        schedulers = AsyncIOScheduler(timezone=KYIV), AsyncIOScheduler(timezone=KYIV)
        wired.engine.schedule(schedulers[0])
        unwired.engine.schedule(schedulers[1])

    assert schedulers[0].get_job("poll_dtek_house") is not None
    assert schedulers[0].get_job("deliver_dtek_changes") is not None  # the DTEK notices
    assert schedulers[1].get_job("poll_dtek_house") is None
    assert schedulers[1].get_job("deliver_dtek_changes") is None
    assert bot.requests == []


async def test_the_dtek_house_switch_is_logged_once_at_wiring(
    bot, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="svitlo.app")
    async with Database(tmp_path / "svitlo.db") as db, make_client() as http:
        build_app(bot, db, http, None, dtek_http=http)
        build_app(bot, db, http, None)

    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("DTEK house")]
    assert lines == ["DTEK house: on", "DTEK house: off (DTEK_HOUSE_ENABLED=false)"]


async def test_handlers_get_the_dtek_check_only_while_dtek_is_on(bot, tmp_path: Path) -> None:
    async with (
        Database(tmp_path / "svitlo.db") as db,
        make_client() as http,
        make_client(transport=httpx.MockTransport(refuse_dtek)) as dtek_http,
    ):
        wired = build_app(bot, db, http, None, dtek_http=dtek_http)
        unwired = build_app(bot, db, http, None)
        check = wired.dispatcher.workflow_data["dtek_check"]

        assert callable(check)
        assert unwired.dispatcher.workflow_data["dtek_check"] is None  # the kill switch
        await check([])  # no address, no catalogue yet: nothing to ask

    assert bot.requests == []


@pytest.mark.parametrize("enabled", [True, False])
async def test_run_gives_dtek_its_own_client_only_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    wired: list[dict[str, Any]] = []

    class Polling:
        async def start_polling(self, bot: Bot) -> None:
            pass

    class Started:
        dispatcher = Polling()

    def fake_build_app(
        bot: Bot, db: Database, http: httpx.AsyncClient, *args: Any, **kwargs: Any
    ) -> Started:
        wired.append({"http": http, **kwargs})
        return Started()

    monkeypatch.setattr(app_module, "build_app", fake_build_app)
    settings = Settings(
        BOT_TOKEN=SecretStr("123:abc"),
        DB_PATH=tmp_path / "svitlo.db",
        DTEK_HOUSE_ENABLED=enabled,
        _env_file=None,
    )

    await run(settings)

    (kwargs,) = wired
    assert not {"alerts_token", "alerts_enabled"} & kwargs.keys()  # collection stopped
    dtek_http = kwargs["dtek_http"]
    if enabled:
        assert isinstance(dtek_http, httpx.AsyncClient)
        assert dtek_http is not kwargs["http"]  # a block clears only DTEK's cookie jar
    else:
        assert dtek_http is None  # no client, no job, no request


def test_dispatcher_carries_the_handler_dependencies(app: tuple[App, Repo]) -> None:
    dispatcher = app[0].dispatcher

    assert {"repo", "yasno", "pinned", "on_schedule_change", "dtek_check", "admin_chat_id"} <= set(
        dispatcher.workflow_data
    )
    assert dispatcher.sub_routers  # the bot's handlers


def test_polling_asks_only_for_messages_and_button_taps(app: tuple[App, Repo]) -> None:
    dispatcher = app[0].dispatcher

    # Pin notices are 'message' updates, so the service router needs no other update type.
    assert dispatcher.resolve_used_update_types() == ["callback_query", "message"]


def test_the_service_router_comes_first(app: tuple[App, Repo]) -> None:
    (handlers,) = app[0].dispatcher.sub_routers

    assert handlers.name == "svitlo"
    assert handlers.sub_routers[0].name == "service"


async def test_the_dispatcher_knows_the_admin_chat(bot, tmp_path: Path) -> None:
    async with Database(tmp_path / "svitlo.db") as db, make_client() as http:
        application = build_app(bot, db, http, admin_chat_id=-1001234)

    assert application.dispatcher.workflow_data["admin_chat_id"] == -1001234


def test_the_admin_router_comes_before_the_address_router(app: tuple[App, Repo]) -> None:
    """/report from the admin chat must reach the admin router: the address router's
    catch-all would take it for a street."""
    (handlers,) = app[0].dispatcher.sub_routers
    names = [router.name for router in handlers.sub_routers]

    assert names == [
        "service",
        "start",
        "admin",
        "refresh",
        "light",
        "settings",
        "address",
        "settings-input",
        "fallback",
    ]


def test_the_light_router_comes_before_the_address_router(app: tuple[App, Repo]) -> None:
    """The address router's catch-all would take /light, «свет» or the legacy /stats and
    «статистика» for a street."""
    (handlers,) = app[0].dispatcher.sub_routers
    names = [router.name for router in handlers.sub_routers]

    assert names.index("refresh") < names.index("light") < names.index("address")
