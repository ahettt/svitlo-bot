import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from svitlo.sources.http import USER_AGENT, SourceBlocked, SourceError, make_client
from svitlo.sources.yasno import House, Street, YasnoClient, street_query_words

FIXTURES = Path(__file__).parent.parent / "fixtures"
PLANNED = (FIXTURES / "yasno_planned_outages.json").read_bytes()
INCAPSULA_STUB = (
    b'<html><head><META NAME="robots" CONTENT="noindex,nofollow">'
    b'<script src="/_Incapsula_Resource?SWJIYLWA=5074a744e2e3d891814e9a2dace20bd4">'
    b"</script><body></body></html>"
)
PCHILKY = "вул. Пчілки Олени"


def json_response(data: object, status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(status, json=data, headers=headers)


def not_found() -> httpx.Response:
    return httpx.Response(
        404,
        content=json.dumps({"title": "Not Found", "status": 404}).encode(),
        headers={"content-type": "application/problem+json"},
    )


def make_yasno(handler: Callable[[httpx.Request], httpx.Response]) -> YasnoClient:
    return YasnoClient(make_client(transport=httpx.MockTransport(handler)))


class AddressApi:
    """Fake YASNO address endpoints with mutable house ids, recording every request."""

    def __init__(self, streets: dict[str, list[dict]], houses: list[dict], groups: dict) -> None:
        self.streets = streets
        self.houses = houses
        self.groups = groups
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        params = request.url.params
        assert params["regionId"] == "25"
        assert params["dsoId"] == "902"
        path = request.url.path
        if path.endswith("/addresses/v2/streets"):
            return json_response(self.streets.get(params["query"], []))
        if path.endswith("/addresses/v2/houses"):
            query = params["query"]
            return json_response([h for h in self.houses if query in h["value"]][:20])
        if path.endswith("/addresses/v2/group"):
            key = (int(params["streetId"]), int(params["houseId"]))
            if key not in self.groups:
                return not_found()
            group = self.groups[key]
            if callable(group):
                group = group()
            return json_response(group)
        raise AssertionError(f"unexpected request {request.url}")

    def paths(self, suffix: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith(suffix)]


# --- planned outages ---------------------------------------------------------


async def test_planned_outages_200_returns_payload_and_etag() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            content=PLANNED,
            headers={"content-type": "application/json; charset=utf-8", "etag": '"abc"'},
        )

    payload, etag = await make_yasno(handler).planned_outages(None)

    assert payload is not None
    assert "57.1" in payload
    assert etag == '"abc"'
    assert "if-none-match" not in seen[0].headers
    assert seen[0].headers["user-agent"] == USER_AGENT
    assert seen[0].url.path.endswith("/regions/25/dsos/902/planned-outages")


async def test_planned_outages_304_returns_none_and_keeps_etag() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(304, headers={"etag": '"abc"'})

    payload, etag = await make_yasno(handler).planned_outages('"abc"')

    assert payload is None
    assert etag == '"abc"'
    assert seen[0].headers["if-none-match"] == '"abc"'


async def test_planned_outages_incapsula_stub_with_200_is_blocked() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=INCAPSULA_STUB, headers={"content-type": "text/html"})

    with pytest.raises(SourceBlocked):
        await make_yasno(handler).planned_outages(None)


async def test_planned_outages_incapsula_marker_in_json_typed_body_is_blocked() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=INCAPSULA_STUB, headers={"content-type": "application/json"}
        )

    with pytest.raises(SourceBlocked):
        await make_yasno(handler).planned_outages(None)


async def test_planned_outages_server_error_raises_source_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response({"error": "boom"}, status=503)

    with pytest.raises(SourceError):
        await make_yasno(handler).planned_outages(None)


async def test_network_error_raises_source_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    with pytest.raises(SourceError):
        await make_yasno(handler).planned_outages(None)


# --- streets -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("Олени Пчілки", ["олени", "пчілки"]),
        ("вул. Пчілки", ["пчілки"]),
        ("вулиця Пчілки", ["пчілки"]),
        ("просп. Берестейський", ["берестейський"]),
        ("пл.Льва Толстого", ["льва", "толстого"]),
        ("бульвар Лесі Українки", ["лесі", "українки"]),
        ("бул. Приймаченко", ["приймаченко"]),  # the DTEK/YASNO boulevard prefix
        ("бул.Українки Лесі", ["українки", "лесі"]),
        ("вул. Булгакова", ["булгакова"]),
        ("Ан", []),
    ],
)
def test_street_query_words(text: str, words: list[str]) -> None:
    assert street_query_words(text) == words


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("пер. Садовый", ["садовый"]),
        ("переулок Садовый", ["садовый"]),
        ("улица Пчилки", ["пчилки"]),
        ("ул.Пчилки", ["пчилки"]),
        ("пр-т Победы", ["победы"]),
        ("площадь Победы", ["победы"]),
        ("набережная Днепровская", ["днепровская"]),
        ("шоссе Житомирское", ["житомирское"]),
        ("б-р Шевченко", ["шевченко"]),
        ("вул. Перова", ["перова"]),  # 'пер' is stripped only as a whole word
    ],
)
def test_street_query_words_strips_russian_type_prefixes(text: str, words: list[str]) -> None:
    assert street_query_words(text) == words


async def test_find_streets_does_not_query_the_boulevard_prefix() -> None:
    label = "бул. Приймаченко"
    api = AddressApi(
        streets={
            "бул": [{"id": i, "value": f"бул. Б{i}"} for i in range(20)],
            "приймаченко": [{"id": 950, "value": label}],
        },
        houses=[],
        groups={},
    )

    streets = await make_yasno(api).find_streets(label)

    assert [r.url.params["query"] for r in api.paths("/streets")] == ["приймаченко"]
    assert streets == [Street(950, label)]


async def test_find_streets_queries_each_word_and_merges_by_id() -> None:
    api = AddressApi(
        streets={
            "олени": [{"id": 450, "value": PCHILKY}],
            "пчілки": [
                {"id": 450, "value": PCHILKY},
                {"id": 451, "value": "пров. Пчілки"},
            ],
        },
        houses=[],
        groups={},
    )

    streets = await make_yasno(api).find_streets("Олени Пчілки")

    queries = [r.url.params["query"] for r in api.paths("/streets")]
    assert queries == ["олени", "пчілки"]
    assert streets == [Street(450, PCHILKY), Street(451, "пров. Пчілки")]


async def test_find_streets_caps_at_20() -> None:
    api = AddressApi(
        streets={
            "абвгд": [{"id": i, "value": f"вул. А{i}"} for i in range(15)],
            "дежзи": [{"id": i, "value": f"вул. А{i}"} for i in range(10, 30)],
        },
        houses=[],
        groups={},
    )

    streets = await make_yasno(api).find_streets("абвгд дежзи")

    assert [s.id for s in streets] == list(range(20))


async def test_find_houses_parses_results() -> None:
    api = AddressApi(
        streets={},
        houses=[{"id": 20596, "value": "1"}, {"id": 20597, "value": "10"}],
        groups={},
    )

    houses = await make_yasno(api).find_houses(450, "1")

    assert houses == [House(20596, "1"), House(20597, "10")]
    assert api.requests[0].url.params["streetId"] == "450"


# --- group -------------------------------------------------------------------


async def test_get_group_returns_key() -> None:
    api = AddressApi(streets={}, houses=[], groups={(450, 20596): {"group": 57, "subgroup": 1}})

    assert await make_yasno(api).get_group(450, 20596) == "57.1"


async def test_get_group_404_returns_none() -> None:
    api = AddressApi(streets={}, houses=[], groups={})

    assert await make_yasno(api).get_group(450, 20065) is None


# --- resolve_group -----------------------------------------------------------


async def test_resolve_group_by_hint() -> None:
    api = AddressApi(
        streets={"пчілки": [{"id": 451, "value": "пров. Пчілки"}, {"id": 450, "value": PCHILKY}]},
        houses=[{"id": 20596, "value": "1"}],
        groups={(450, 20596): {"group": 57, "subgroup": 1}},
    )

    assert await make_yasno(api).resolve_group(PCHILKY, "1", 450) == "57.1"
    assert api.paths("/houses")[0].url.params["streetId"] == "450"


async def test_resolve_group_falls_back_to_label_when_hint_missing() -> None:
    api = AddressApi(
        streets={
            "пчілки": [{"id": 451, "value": "пров. Пчілки"}, {"id": 999, "value": PCHILKY}],
            "олени": [{"id": 999, "value": PCHILKY}],
        },
        houses=[{"id": 30000, "value": "1"}],
        groups={(999, 30000): {"group": 57, "subgroup": 1}},
    )

    assert await make_yasno(api).resolve_group(PCHILKY, "1", 450) == "57.1"


async def test_resolve_group_recovers_when_house_id_changes() -> None:
    houses = [{"id": 20065, "value": "1"}]
    api = AddressApi(
        streets={"пчілки": [{"id": 450, "value": PCHILKY}]},
        houses=houses,
        groups={(450, 20596): {"group": 57, "subgroup": 1}},
    )
    original_call = api.__call__

    def handler(request: httpx.Request) -> httpx.Response:
        response = original_call(request)
        if request.url.path.endswith("/group"):
            # YASNO renumbers the house between the search and the group call.
            houses[0] = {"id": 20596, "value": "1"}
        return response

    group = await make_yasno(handler).resolve_group(PCHILKY, "1", 450)

    assert group == "57.1"
    group_calls = [r.url.params["houseId"] for r in api.paths("/group")]
    assert group_calls == ["20065", "20596"]
    assert len(api.paths("/houses")) == 2


async def test_resolve_group_gives_up_after_one_retry() -> None:
    api = AddressApi(
        streets={"пчілки": [{"id": 450, "value": PCHILKY}]},
        houses=[{"id": 20065, "value": "1"}],
        groups={},
    )

    assert await make_yasno(api).resolve_group(PCHILKY, "1", 450) is None
    assert len(api.paths("/group")) == 2


@pytest.mark.parametrize("house_label", ["1", "1А"])
async def test_resolve_group_matches_house_label_exactly(house_label: str) -> None:
    api = AddressApi(
        streets={"пчілки": [{"id": 450, "value": PCHILKY}]},
        houses=[
            {"id": 1, "value": "10"},
            {"id": 2, "value": "1А"},
            {"id": 3, "value": "11"},
            {"id": 4, "value": "1"},
        ],
        groups={
            (450, 1): {"group": 10, "subgroup": 1},
            (450, 2): {"group": 2, "subgroup": 2},
            (450, 3): {"group": 11, "subgroup": 1},
            (450, 4): {"group": 57, "subgroup": 1},
        },
    )

    group = await make_yasno(api).resolve_group(PCHILKY, house_label, 450)

    assert group == {"1": "57.1", "1А": "2.2"}[house_label]


async def test_resolve_group_does_not_match_1_to_10_or_1a() -> None:
    api = AddressApi(
        streets={"пчілки": [{"id": 450, "value": PCHILKY}]},
        houses=[{"id": 1, "value": "10"}, {"id": 2, "value": "1А"}],
        groups={(450, 1): {"group": 10, "subgroup": 1}, (450, 2): {"group": 2, "subgroup": 2}},
    )

    assert await make_yasno(api).resolve_group(PCHILKY, "1", 450) is None
    assert api.paths("/group") == []


async def test_resolve_group_unknown_street_returns_none() -> None:
    api = AddressApi(streets={}, houses=[], groups={})

    assert await make_yasno(api).resolve_group("вул. Неіснуюча", "1", None) is None
