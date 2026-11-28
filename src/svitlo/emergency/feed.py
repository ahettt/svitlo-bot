"""Fetch and parse the public web preview of the DTEK Telegram channel.

Only the fields dedupe and classification need are kept; posts are never archived.
"""

from dataclasses import dataclass
from datetime import datetime

import httpx
from bs4 import BeautifulSoup

from svitlo.timeutil import KYIV

CHANNEL = "dtek_ua"
FEED_URLS = (f"https://t.me/s/{CHANNEL}", f"https://telegram.me/s/{CHANNEL}")


class FeedUnavailable(Exception):
    """The channel preview could not be fetched or contained no posts."""


@dataclass(frozen=True, slots=True)
class Post:
    id: int
    posted_at: datetime
    text: str


def parse_posts(html: str) -> list[Post]:
    """Parse channel preview HTML into posts sorted by id (oldest first)."""
    soup = BeautifulSoup(html, "html.parser")
    nodes = soup.select("div.tgme_widget_message[data-post]")
    if not nodes:
        raise FeedUnavailable("no message nodes on the page")
    posts: dict[int, Post] = {}
    for node in nodes:
        _, _, raw_id = str(node["data-post"]).rpartition("/")
        time_el = node.select_one("time[datetime]")
        if not raw_id.isdigit() or time_el is None:
            continue
        posted_at = datetime.fromisoformat(str(time_el["datetime"])).astimezone(KYIV)
        text_el = node.select_one(".tgme_widget_message_text")
        text = ""
        if text_el is not None:
            for br in text_el.find_all("br"):
                br.replace_with("\n")
            text = text_el.get_text()
        posts[int(raw_id)] = Post(id=int(raw_id), posted_at=posted_at, text=text)
    return [posts[k] for k in sorted(posts)]


async def fetch_posts(client: httpx.AsyncClient, before: int | None) -> list[Post]:
    """Fetch the newest posts (or those older than `before`) from the channel preview.

    Tries t.me first and falls back to telegram.me on network errors.
    """
    params = {"before": str(before)} if before is not None else None
    last_error: Exception | None = None
    for url in FEED_URLS:
        try:
            resp = await client.get(url, params=params)
        except httpx.TransportError as exc:
            last_error = exc
            continue
        if resp.status_code != httpx.codes.OK:
            raise FeedUnavailable(f"{url} answered HTTP {resp.status_code}")
        return parse_posts(resp.text)
    raise FeedUnavailable(f"all feed hosts failed: {last_error!r}") from last_error
