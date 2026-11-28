import inspect
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from svitlo.emergency.feed import (
    CHANNEL,
    FEED_URLS,
    FeedUnavailable,
    Post,
    fetch_posts,
    parse_posts,
)
from svitlo.timeutil import KYIV

FIXTURES = Path(__file__).parent.parent / "fixtures"
LATEST = (FIXTURES / "tme_dtek_ua.html").read_text(encoding="utf-8")
BEFORE_4602 = (FIXTURES / "tme_dtek_ua_before_4602.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("page", [LATEST, BEFORE_4602])
def test_parse_posts_from_fixture(page: str) -> None:
    posts = parse_posts(page)
    assert len(posts) >= 10
    ids = [p.id for p in posts]
    assert ids == sorted(set(ids))
    for post in posts:
        assert isinstance(post.id, int)
        assert post.posted_at.tzinfo is KYIV


def test_parse_posts_keeps_real_emergency_texts() -> None:
    posts = {p.id: p for p in parse_posts(BEFORE_4602)}
    assert posts[4600].text.startswith("‼️Київ та Київська область: за командою Укренерго")
    assert "екстрені відключення скасовано" in posts[4601].text
    assert posts[4600].posted_at < posts[4601].posted_at
    assert "\n" in posts[4600].text


def test_parse_posts_without_messages_raises() -> None:
    with pytest.raises(FeedUnavailable):
        parse_posts("<html><body>Post not found</body></html>")


async def test_fetch_posts_passes_before_and_parses() -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, text=BEFORE_4602, headers={"content-type": "text/html"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        posts = await fetch_posts(client, before=4602)

    assert seen[0].host == "t.me"
    assert seen[0].params["before"] == "4602"
    assert all(isinstance(p, Post) for p in posts)
    assert 4600 in {p.id for p in posts}


async def test_fetch_posts_falls_back_to_telegram_me_on_network_error() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "t.me":
            raise httpx.ConnectError("t.me suspended", request=request)
        return httpx.Response(200, text=LATEST)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        posts = await fetch_posts(client, before=None)

    assert hosts == ["t.me", "telegram.me"]
    assert len(posts) >= 10


async def test_fetch_posts_reads_the_dtek_channel_by_default() -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, text=LATEST)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await fetch_posts(client, None)

    assert CHANNEL == "dtek_ua"
    assert [str(url) for url in seen] == ["https://t.me/s/dtek_ua"]


def test_the_feed_reads_only_the_dtek_channel() -> None:
    """Ukrenergo's channel is no longer read (2026-10-24): one channel, two hosts."""
    assert FEED_URLS == ("https://t.me/s/dtek_ua", "https://telegram.me/s/dtek_ua")
    assert "channel" not in inspect.signature(fetch_posts).parameters


async def test_fetch_posts_raises_when_all_hosts_fail() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeedUnavailable):
            await fetch_posts(client, before=None)


async def test_fetch_posts_raises_on_error_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeedUnavailable):
            await fetch_posts(client, before=None)


def test_post_is_plain_value() -> None:
    post = Post(id=1, posted_at=datetime(2026, 10, 13, 12, tzinfo=KYIV), text="x")
    assert post == Post(id=1, posted_at=datetime(2026, 10, 13, 12, tzinfo=KYIV), text="x")
