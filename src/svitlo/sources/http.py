"""Shared HTTP client factory and source error types.

Blocks are detected from the body and content-type, never from the HTTP status:
Imperva answers with a small JS-challenge stub and status 200.
"""

import json
from typing import Any

import httpx

USER_AGENT = "svitlo-bot/0.1 (Kyiv outage schedule Telegram bot)"
TIMEOUT_S = 25.0
INCAPSULA_MARKER = b"_Incapsula_Resource"


class SourceError(Exception):
    """A source failed: network error, unexpected status or malformed payload."""


class SourceBlocked(SourceError):
    """The source answered with an anti-bot stub or a non-JSON body."""


class StaleSource(SourceError):
    """The source answered, but its data is too old or marked as failed."""


def make_client(**kwargs: Any) -> httpx.AsyncClient:
    """An `httpx.AsyncClient` with the bot's User-Agent, a 25 s timeout and redirects on.

    Extra keyword arguments (e.g. `transport` in tests) are passed through.
    """
    kwargs.setdefault("timeout", TIMEOUT_S)
    kwargs.setdefault("follow_redirects", True)
    headers = {"User-Agent": USER_AGENT, **kwargs.pop("headers", {})}
    return httpx.AsyncClient(headers=headers, **kwargs)


def is_json_content_type(resp: httpx.Response) -> bool:
    media_type = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


def ensure_json(resp: httpx.Response, *, strict_type: bool = True) -> Any:
    """Parse a JSON body, raising `SourceBlocked` on anti-bot stubs or non-JSON bodies.

    With `strict_type=False` the content-type is not checked (raw.githubusercontent.com
    serves `.json` files as `text/plain`); the body must still parse as JSON.
    """
    if INCAPSULA_MARKER in resp.content:
        raise SourceBlocked(f"Incapsula challenge from {resp.url.host}")
    if strict_type and not is_json_content_type(resp):
        content_type = resp.headers.get("content-type", "")
        raise SourceBlocked(f"non-JSON content-type {content_type!r} from {resp.url.host}")
    try:
        return json.loads(resp.content)
    except ValueError as exc:
        raise SourceBlocked(f"malformed JSON body from {resp.url.host}") from exc


async def get(client: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
    """GET that turns transport errors (timeouts, DNS, resets) into `SourceError`."""
    try:
        return await client.get(url, **kwargs)
    except httpx.HTTPError as exc:
        raise SourceError(f"request to {url} failed: {exc!r}") from exc


async def post(client: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
    """POST that turns transport errors (timeouts, DNS, resets) into `SourceError`.

    The error text names the URL and the error type only: never the form body or the
    headers (a protocol error can quote a header value).
    """
    try:
        return await client.post(url, **kwargs)
    except httpx.HTTPError as exc:
        raise SourceError(f"POST to {url} failed: {type(exc).__name__}") from exc


def raise_for_status(resp: httpx.Response) -> None:
    """Raise `SourceError` for any 4xx/5xx status."""
    if resp.is_error:
        raise SourceError(f"HTTP {resp.status_code} from {resp.url}")
