"""Fallback source: the community GitHub mirror of DTEK KEM data for Kyiv.

Only the raw.githubusercontent.com URL is used; jsDelivr has served copies hours old.
"""

from datetime import datetime, timedelta
from typing import Any

import httpx

from svitlo.sources.http import StaleSource, ensure_json, get, raise_for_status

MIRROR_URL = "https://raw.githubusercontent.com/Baskerville42/outage-data-ua/main/data/kyiv.json"
MAX_AGE = timedelta(minutes=20)


class MirrorClient:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def fetch(self, now: datetime) -> dict[str, Any]:
        """Fetch the mirror payload; raise `StaleSource` unless it is ok and fresh.

        `now` must be an aware datetime. Fresh means `lastUpdateStatus.ok` is true and
        `lastUpdated` is less than 20 minutes before `now`.
        """
        resp = await get(self._client, MIRROR_URL)
        raise_for_status(resp)
        payload = ensure_json(resp, strict_type=False)
        if not isinstance(payload, dict):
            raise StaleSource("mirror payload is not an object")
        status = payload.get("lastUpdateStatus")
        if not isinstance(status, dict) or status.get("ok") is not True:
            raise StaleSource(f"mirror last update failed: {status!r}")
        try:
            last_updated = datetime.fromisoformat(payload["lastUpdated"])
        except (KeyError, TypeError, ValueError) as exc:
            raise StaleSource("mirror has no valid lastUpdated") from exc
        if last_updated.tzinfo is None:
            raise StaleSource(f"mirror lastUpdated is naive: {payload['lastUpdated']!r}")
        age = now - last_updated
        if age >= MAX_AGE:
            raise StaleSource(f"mirror data is {age} old")
        return payload
