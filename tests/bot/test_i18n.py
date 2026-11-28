"""LanguageMiddleware called directly, with a real Repo on a temporary database."""

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from aiogram.types import Chat, Message, TelegramObject, User

from svitlo.bot.handlers import make_router
from svitlo.bot.i18n import LanguageMiddleware
from svitlo.bot.texts import RU, UK, tx
from svitlo.lang import DEFAULT_LANG
from svitlo.storage.db import Database
from svitlo.storage.repo import Repo
from svitlo.timeutil import KYIV

CHAT = 1001
NOW = datetime(2026, 10, 13, 8, 0, tzinfo=KYIV)


@pytest.fixture
async def repo(tmp_path: Path) -> AsyncIterator[Repo]:
    async with Database(tmp_path / "svitlo.db") as db:
        yield Repo(db)


class Spy:
    """Counts the calls of one Repo method on an instance and passes them through."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, repo: Repo, name: str) -> None:
        self.calls: list[tuple[Any, ...]] = []
        original = getattr(repo, name)

        async def spy(*args: Any) -> Any:
            self.calls.append(args)
            return await original(*args)

        monkeypatch.setattr(repo, name, spy)


class Recorder:
    """A handler that records what it was given and what is stored while it runs."""

    def __init__(
        self, repo: Repo, chat_id: int = CHAT, then: Callable[[], Awaitable[Any]] | None = None
    ) -> None:
        self.repo, self.chat_id, self.then = repo, chat_id, then
        self.seen: list[tuple[Any, Any, dict[str, Any] | None]] = []

    async def __call__(self, event: TelegramObject, data: dict[str, Any]) -> str:
        self.seen.append((data["lang"], data["t"], await self.repo.get_settings(self.chat_id)))
        if self.then is not None:
            await self.then()
        return "handled"


def user(language_code: str | None, user_id: int = CHAT, *, is_bot: bool = False) -> User:
    return User(id=user_id, is_bot=is_bot, first_name="Антон", language_code=language_code)


async def run(bot, repo: Repo, handler: Recorder, author: User, chat_id: int | None = CHAT) -> Any:
    """Pass one message event through a new middleware; `chat_id` None: no event chat."""
    chat = Chat(id=chat_id or author.id, type="private")
    event = Message(message_id=1, date=datetime.now(UTC), chat=chat)
    data: dict[str, Any] = {"bot": bot, "repo": repo, "event_from_user": author}
    if chat_id is not None:
        data["event_chat"] = chat
    return await LanguageMiddleware()(handler, event, data)


async def test_a_chat_without_a_row_gets_its_client_language_and_no_row(bot, repo: Repo) -> None:
    handler = Recorder(repo)

    assert await run(bot, repo, handler, user("ru")) == "handled"

    assert handler.seen == [("ru", RU, None)]
    assert await repo.get_settings(CHAT) is None
    assert await repo.all_users() == []


@pytest.mark.parametrize(("code", "lang"), [("en", "uk"), (None, "uk"), ("uk-UA", "uk")])
async def test_any_other_client_language_gives_ukrainian(
    bot, repo: Repo, code: str | None, lang: str
) -> None:
    handler = Recorder(repo)

    await run(bot, repo, handler, user(code))

    assert handler.seen == [(lang, UK, None)]


@pytest.mark.parametrize(("code", "stored"), [("ru", "ru"), ("en", "uk")])
async def test_a_row_the_handler_creates_gets_the_language_after_it(
    bot, repo: Repo, code: str, stored: str
) -> None:
    handler = Recorder(repo, then=lambda: repo.add_user(CHAT, NOW))

    await run(bot, repo, handler, user(code))

    assert handler.seen == [(stored, tx(stored), None)]
    assert await repo.get_settings(CHAT) == {"language": stored}


async def test_a_row_created_by_a_failing_handler_still_gets_the_language(bot, repo: Repo) -> None:
    async def register_then_fail() -> None:
        await repo.add_user(CHAT, NOW)
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await run(bot, repo, Recorder(repo, then=register_then_fail), user("ru"))

    assert await repo.get_settings(CHAT) == {"language": "ru"}


@pytest.mark.parametrize(
    "stored",
    [{}, {"remind_off": 5}],  # {} is falsy, yet the row exists
    ids=["default-settings", "changed-settings"],
)
async def test_a_legacy_row_gets_the_language_before_the_handler(
    bot, repo: Repo, monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any]
) -> None:
    await repo.add_user(CHAT, NOW)  # from before v5: no language stored
    await repo.set_settings(CHAT, stored)
    writes = Spy(monkeypatch, repo, "set_language_if_unset")
    handler = Recorder(repo)

    await run(bot, repo, handler, user("ru"))

    assert handler.seen == [("ru", RU, {**stored, "language": "ru"})]
    assert writes.calls == [(CHAT, "ru")]  # once, before the handler; none after it


async def test_a_stored_language_wins_over_the_client_and_nothing_is_written(
    bot, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repo.add_user(CHAT, NOW, language="ru")
    writes = Spy(monkeypatch, repo, "set_language_if_unset")
    handler = Recorder(repo)

    await run(bot, repo, handler, user("uk"))

    assert handler.seen == [("ru", RU, {"language": "ru"})]
    assert writes.calls == []


async def test_an_invalid_stored_language_counts_as_unset(bot, repo: Repo) -> None:
    await repo.add_user(CHAT, NOW)
    await repo.set_settings(CHAT, {"language": "de"})
    handler = Recorder(repo)

    await run(bot, repo, handler, user("ru"))

    assert handler.seen == [("ru", RU, {"language": "ru"})]


async def test_without_a_chat_the_users_own_chat_is_used(bot, repo: Repo) -> None:
    await repo.add_user(555, NOW)
    handler = Recorder(repo, chat_id=555)

    await run(bot, repo, handler, user("ru", 555), chat_id=None)

    assert handler.seen == [("ru", RU, {"language": "ru"})]
    assert await repo.get_settings(CHAT) is None


@pytest.mark.parametrize(
    ("author_id", "is_bot"),
    [(42, True), (777, True), (42, False)],
    ids=["this-bot", "another-bot", "this-bot-id-alone"],
)
async def test_bot_authored_updates_get_the_default_and_touch_no_settings(
    bot, repo: Repo, monkeypatch: pytest.MonkeyPatch, author_id: int, is_bot: bool
) -> None:
    assert bot.id == 42
    await repo.add_user(CHAT, NOW)  # a legacy row: a naive middleware would store 'uk' here
    reads = Spy(monkeypatch, repo, "get_settings")
    writes = Spy(monkeypatch, repo, "set_language_if_unset")
    seen: list[tuple[Any, Any]] = []

    async def handler(event: TelegramObject, data: dict[str, Any]) -> str:
        seen.append((data["lang"], data["t"]))
        return "handled"

    event = Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=CHAT, type="private"))
    data = {
        "bot": bot,
        "repo": repo,
        "event_from_user": user(None, author_id, is_bot=is_bot),
        "event_chat": Chat(id=CHAT, type="private"),
    }

    assert await LanguageMiddleware()(handler, event, data) == "handled"

    assert seen == [(DEFAULT_LANG, tx(DEFAULT_LANG))]
    assert (reads.calls, writes.calls) == ([], [])
    monkeypatch.undo()
    assert await repo.get_settings(CHAT) == {}


async def test_an_update_without_a_user_gets_the_default_and_touches_no_settings(
    bot, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = Spy(monkeypatch, repo, "get_settings")
    seen: list[Any] = []

    async def handler(event: TelegramObject, data: dict[str, Any]) -> None:
        seen.append(data["t"])

    event = Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=CHAT, type="private"))
    await LanguageMiddleware()(handler, event, {"bot": bot, "repo": repo})

    assert seen == [tx(DEFAULT_LANG)]
    assert reads.calls == []


def test_the_router_runs_the_middleware_for_messages_and_buttons() -> None:
    router = make_router()

    assert any(isinstance(m, LanguageMiddleware) for m in router.message.middleware)
    assert any(isinstance(m, LanguageMiddleware) for m in router.callback_query.middleware)
