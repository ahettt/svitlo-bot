"""Primary source: the public YASNO API (schedule and the address → group chain).

House ids are short-lived: YASNO renumbers them, so callers persist street and house
labels and go through `resolve_group`, which re-searches the house on every lookup.
"""

import re
from dataclasses import dataclass
from typing import Any

import httpx

from svitlo.sources.http import SourceError, ensure_json, get, make_client, raise_for_status

BASE_URL = "https://app.yasno.ua/api/blackout-service/public/shutdowns"
REGION_ID = 25
DSO_ID = 902
PLANNED_OUTAGES_URL = f"{BASE_URL}/regions/{REGION_ID}/dsos/{DSO_ID}/planned-outages"
ADDRESSES_URL = f"{BASE_URL}/addresses/v2"
MAX_STREETS = 20
MIN_WORD_LEN = 3

_STREET_PREFIX_RE = re.compile(
    r"\b(?:вулиця|вул|проспект|просп|провулок|пров|бульвар|бульв|бул|площа|пл|"
    r"набережна|наб|узвіз|шосе|"
    # Russian spellings that users type; YASNO would treat them as search words.
    r"улица|ул|переулок|пер|пр-кт|пр-т|б-р|площадь|набережная|шоссе|спуск|узвоз)\b\.?"
)
_WORD_RE = re.compile(r"[\w'’ʼ-]+")


@dataclass(frozen=True, slots=True)
class Street:
    id: int
    label: str


@dataclass(frozen=True, slots=True)
class House:
    id: int
    label: str


def street_query_words(text: str) -> list[str]:
    """Search words for a street: lowercased, type prefixes stripped, 3+ characters, unique.

    YASNO stores names surname-first and matches one substring, so each word is
    queried separately.
    """
    cleaned = _STREET_PREFIX_RE.sub(" ", text.lower())
    words = [w.strip("'’ʼ-") for w in _WORD_RE.findall(cleaned)]
    return list(dict.fromkeys(w for w in words if len(w) >= MIN_WORD_LEN))


def _norm_label(label: str) -> str:
    return " ".join(label.split()).casefold()


def _parse_items(payload: Any) -> list[tuple[int, str]]:
    if not isinstance(payload, list):
        raise SourceError(f"expected a list, got {type(payload).__name__}")
    try:
        return [(int(item["id"]), str(item["value"])) for item in payload]
    except (KeyError, TypeError, ValueError) as exc:
        raise SourceError("malformed address item") from exc


class YasnoClient:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def planned_outages(self, etag: str | None) -> tuple[dict[str, Any] | None, str | None]:
        """Today's and tomorrow's schedule for all Kyiv groups.

        Returns `(payload, etag)`, or `(None, etag)` when the server answers 304.
        """
        headers = {"If-None-Match": etag} if etag else {}
        resp = await get(self._client, PLANNED_OUTAGES_URL, headers=headers)
        if resp.status_code == httpx.codes.NOT_MODIFIED:
            return None, resp.headers.get("etag", etag)
        payload = ensure_json(resp)
        raise_for_status(resp)
        if not isinstance(payload, dict):
            raise SourceError("planned-outages payload is not an object")
        return payload, resp.headers.get("etag")

    async def _address_get(self, endpoint: str, **params: str | int) -> httpx.Response:
        query = {"regionId": REGION_ID, "dsoId": DSO_ID, **params}
        return await get(self._client, f"{ADDRESSES_URL}/{endpoint}", params=query)

    async def _address_items(self, endpoint: str, **params: str | int) -> list[tuple[int, str]]:
        resp = await self._address_get(endpoint, **params)
        payload = ensure_json(resp)
        raise_for_status(resp)
        return _parse_items(payload)

    async def find_streets(self, text: str) -> list[Street]:
        """Streets matching any word of `text`, merged by id, at most 20."""
        found: dict[int, Street] = {}
        for word in street_query_words(text):
            for street_id, label in await self._address_items("streets", query=word):
                found.setdefault(street_id, Street(street_id, label))
        return list(found.values())[:MAX_STREETS]

    async def find_houses(self, street_id: int, text: str) -> list[House]:
        """Houses on the street whose label contains `text` (YASNO substring match)."""
        items = await self._address_items("houses", streetId=street_id, query=text.strip())
        return [House(house_id, label) for house_id, label in items]

    async def get_group(self, street_id: int, house_id: int) -> str | None:
        """Group key such as `"57.1"`, or None when YASNO does not know the house (404)."""
        resp = await self._address_get("group", streetId=street_id, houseId=house_id)
        if resp.status_code == httpx.codes.NOT_FOUND:
            return None
        payload = ensure_json(resp)
        raise_for_status(resp)
        try:
            group = payload["group"]
            subgroup = payload.get("subgroup")
        except (KeyError, TypeError, AttributeError) as exc:
            raise SourceError(f"malformed group payload: {payload!r}") from exc
        return str(group) if subgroup is None else f"{group}.{subgroup}"

    async def _find_street(self, street_label: str, street_id_hint: int | None) -> Street | None:
        streets = await self.find_streets(street_label)
        if street_id_hint is not None:
            for street in streets:
                if street.id == street_id_hint:
                    return street
        wanted = _norm_label(street_label)
        return next((s for s in streets if _norm_label(s.label) == wanted), None)

    async def _find_house_exact(self, street_id: int, house_label: str) -> House | None:
        wanted = _norm_label(house_label)
        houses = await self.find_houses(street_id, house_label)
        return next((h for h in houses if _norm_label(h.label) == wanted), None)

    async def resolve_group(
        self, street_label: str, house_label: str, street_id_hint: int | None
    ) -> str | None:
        """Group key for a stored address (labels plus a street id hint), or None.

        The house is matched by its exact label and its id is never reused: on a 404
        from the group endpoint the house is searched again once.
        """
        street = await self._find_street(street_label, street_id_hint)
        if street is None:
            return None
        for _ in range(2):
            house = await self._find_house_exact(street.id, house_label)
            if house is None:
                return None
            group = await self.get_group(street.id, house.id)
            if group is not None:
                return group
        return None


async def _probe(street_text: str, house_label: str) -> str | None:
    async with make_client() as client:
        yasno = YasnoClient(client)
        for street in await yasno.find_streets(street_text):
            group = await yasno.resolve_group(street.label, house_label, street.id)
            if group is not None:
                return group
    return None


if __name__ == "__main__":
    import asyncio
    import sys

    if len(sys.argv) < 3:
        sys.exit("usage: python -m svitlo.sources.yasno <street words...> <house>")
    result = asyncio.run(_probe(" ".join(sys.argv[1:-1]), sys.argv[-1]))
    if result is None:
        sys.exit("group not found")
    print(result)
