"""Shared test fixtures: a `Bot` whose session records requests (aiogram's MockedBot
pattern), and `add_address`, which registers a chat and adds an address to it.

Tests cannot import this module (``--import-mode=importlib``, no ``__init__.py``), so
shared helpers are fixtures.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import EditMessageReplyMarkup, EditMessageText, SendMessage, TelegramMethod
from aiogram.methods.base import Response
from aiogram.types import Chat, Message, ResponseParameters

from svitlo.lang import Lang
from svitlo.storage.repo import Address, Bank, Location, Repo
from svitlo.timeutil import KYIV

RESOLVED_AT = datetime(2026, 10, 13, 12, 30, tzinfo=KYIV)


class MockedSession(BaseSession):
    """Records every request and answers it from a per-method queue, else a default result.

    Queued responses are matched by method type (FIFO) and pass through
    `check_response`, so error responses raise the same exceptions as the real API.
    Defaults: `SendMessage` gets a Message with a fresh id, `EditMessageText` and
    `EditMessageReplyMarkup` the edited Message, and methods returning ``bool`` get True.
    """

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[TelegramMethod[Any]] = []
        self._queued: defaultdict[type, deque[Response[Any]]] = defaultdict(deque)
        self._last_message_id = 100

    def add_result_for(
        self,
        method: type[TelegramMethod[Any]],
        *,
        ok: bool = True,
        result: Any = None,
        description: str | None = None,
        error_code: int = 200,
        retry_after: int | None = None,
    ) -> None:
        parameters = ResponseParameters(retry_after=retry_after) if retry_after else None
        self._queued[method].append(
            Response[method.__returning__](
                ok=ok,
                result=result,
                description=description,
                error_code=error_code,
                parameters=parameters,
            )
        )

    # `timeout` parameter names are fixed by aiogram's BaseSession interface.
    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[Any],
        timeout: int | None = None,  # noqa: ASYNC109
    ) -> Any:
        self.requests.append(method)
        queue = self._queued[type(method)]
        response = queue.popleft() if queue else self._default(method)
        checked = self.check_response(
            bot=bot,
            method=method,
            status_code=response.error_code or 200,
            content=response.model_dump_json(),
        )
        return checked.result

    def _default(self, method: TelegramMethod[Any]) -> Response[Any]:
        result: Any
        if isinstance(method, SendMessage):
            self._last_message_id += 1
            result = _message(self._last_message_id, method.chat_id, method.text)
        elif isinstance(method, EditMessageText):
            result = _message(method.message_id, method.chat_id, method.text)
        elif isinstance(method, EditMessageReplyMarkup):
            result = _message(method.message_id, method.chat_id, None)
        elif method.__returning__ is bool:
            result = True
        else:
            raise AssertionError(f"MockedSession: queue a result for {type(method).__name__}")
        return Response[method.__returning__](ok=True, result=result, error_code=200)

    async def close(self) -> None:
        pass

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,  # noqa: ASYNC109
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:  # pragma: no cover
        yield b""


def _message(message_id: int, chat_id: Any, text: str | None) -> Message:
    return Message(
        message_id=message_id,
        date=datetime.now(UTC),
        chat=Chat(id=chat_id, type="private"),
        text=text,
    )


class MockedBot(Bot):
    if TYPE_CHECKING:
        session: MockedSession

    def __init__(self) -> None:
        super().__init__("42:TEST", session=MockedSession())

    def add_result_for(self, method: type[TelegramMethod[Any]], **kwargs: Any) -> None:
        self.session.add_result_for(method, **kwargs)

    @property
    def requests(self) -> list[TelegramMethod[Any]]:
        return self.session.requests

    @property
    def calls(self) -> list[type]:
        """Method types of the recorded requests, in order."""
        return [type(r) for r in self.session.requests]

    def requests_of[M](self, method: type[M]) -> list[M]:
        return [r for r in self.session.requests if isinstance(r, method)]


@pytest.fixture
def bot() -> MockedBot:
    return MockedBot()


type AddAddress = Callable[..., Awaitable[Address]]


@pytest.fixture
def add_address() -> AddAddress:
    """``await add_address(repo, chat_id, **location)``: register the chat (if new) and
    add an address after its others; returns the stored address."""

    async def add(
        repo: Repo,
        chat_id: int,
        *,
        street_label: str = "вул. Пчілки Олени",
        house_label: str = "1",
        yasno_street_id_hint: int | None = 450,
        group_key: str = "57.1",
        bank: Bank | None = None,
        resolved_at: datetime = RESOLVED_AT,
        name: str | None = None,
        notify: bool = True,
        pin: bool = True,
        language: Lang | None = "ru",
    ) -> Address:
        await repo.add_user(chat_id, resolved_at, language=language)
        location = Location(
            street_label, house_label, yasno_street_id_hint, group_key, bank, resolved_at
        )
        address = await repo.add_address(chat_id, location, name=name, notify=notify, pin=pin)
        assert address is not None
        return address

    return add
