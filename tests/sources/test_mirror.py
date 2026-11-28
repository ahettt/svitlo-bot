import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from svitlo.sources.http import SourceBlocked, StaleSource, make_client
from svitlo.sources.mirror import MIRROR_URL, MirrorClient

FIXTURES = Path(__file__).parent.parent / "fixtures"
MIRROR = json.loads((FIXTURES / "mirror_kyiv.json").read_text(encoding="utf-8"))
LAST_UPDATED = datetime.fromisoformat(MIRROR["lastUpdated"])


def make_mirror(payload: object, seen: list[httpx.Request] | None = None) -> MirrorClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        # raw.githubusercontent.com serves .json files as text/plain.
        return httpx.Response(
            200,
            content=json.dumps(payload).encode(),
            headers={"content-type": "text/plain; charset=utf-8"},
        )

    return MirrorClient(make_client(transport=httpx.MockTransport(handler)))


def test_mirror_url_is_raw_github() -> None:
    assert MIRROR_URL.startswith("https://raw.githubusercontent.com/")
    assert "jsdelivr" not in MIRROR_URL


async def test_fresh_ok_mirror_passes() -> None:
    seen: list[httpx.Request] = []
    now = LAST_UPDATED + timedelta(minutes=5)

    payload = await make_mirror(MIRROR, seen).fetch(now)

    assert payload["fact"]["data"]
    assert str(seen[0].url) == MIRROR_URL


async def test_stale_mirror_raises() -> None:
    now = LAST_UPDATED + timedelta(minutes=25)

    with pytest.raises(StaleSource):
        await make_mirror(MIRROR).fetch(now)


async def test_mirror_with_failed_update_raises() -> None:
    payload = {**MIRROR, "lastUpdateStatus": {**MIRROR["lastUpdateStatus"], "ok": False}}

    with pytest.raises(StaleSource):
        await make_mirror(payload).fetch(LAST_UPDATED + timedelta(minutes=1))


async def test_mirror_without_last_updated_raises() -> None:
    payload = {k: v for k, v in MIRROR.items() if k != "lastUpdated"}

    with pytest.raises(StaleSource):
        await make_mirror(payload).fetch(datetime.now(UTC))


async def test_mirror_html_body_is_blocked() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text="<html>rate limited</html>", headers={"content-type": "text/plain"}
        )

    client = MirrorClient(make_client(transport=httpx.MockTransport(handler)))
    with pytest.raises(SourceBlocked):
        await client.fetch(LAST_UPDATED)
