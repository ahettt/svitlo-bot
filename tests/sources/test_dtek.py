"""DTEK per-house status client (MockTransport, fake clock and jitter, no network).

Fixtures, cut from the research captures of 2026-10-20 (public DTEK building data, no
user data). No test reads the raw captures.
- ``dtek/streets.json``: the getStreets answer of 13:47 Kyiv (``probe2.json.streets.json``),
  cut from 2,508 to 15 labels in their original order, with the double-space pairs
  «вул.  Погребський шлях» / «вул. Погребський шлях» and «вул.  Аеродромна» / «вул. Аеродромна».
- ``dtek/home_num.json``: getHomeNum answers of 13:47 Kyiv (``probe2.json``), by street label:
  «вул.  Погребський шлях» verbatim (4 houses, every envelope key), and «вул. Котенка Сергія»
  cut from 32 to 4 houses (21, 3 and 7 list 2 groups each; 7/А one).
Stubs, the error answer, the captcha page and the CSRF cookie are synthetic inline strings:
a captured Imperva page carries the requester's IP.
"""

import asyncio
import base64
import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import FrozenInstanceError
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote

import httpx
import pytest

from svitlo.sources.dtek import (
    AJAX_URL,
    BLOCK_REASONS,
    BOOTSTRAP_TRIES,
    CSRF_COOKIE,
    JITTER_S,
    MIN_GAP_S,
    ORIGIN,
    REFERER,
    REQUEST_TIMEOUT_S,
    DtekBlocked,
    DtekHouseClient,
    StreetHouses,
    UnknownStreet,
)
from svitlo.sources.http import USER_AGENT, SourceBlocked, SourceError, make_client, post

FIXTURES = Path(__file__).parent.parent / "fixtures" / "dtek"
STREETS = json.loads((FIXTURES / "streets.json").read_text(encoding="utf-8"))
HOME_NUM = json.loads((FIXTURES / "home_num.json").read_text(encoding="utf-8"))
POGREBSKYI = "вул.  Погребський шлях"  # two spaces, byte-exact as DTEK lists it
KOTENKA = "вул. Котенка Сергія"
START = 1000.0  # the fake monotonic clock at the first request
JITTER = 1.5

RAW32 = "Zq7mK2pX9vB4nR8sT1wY6cE3hJ5fL0aD"  # the unmasked Yii2 token in the cookie
RAW32_NEXT = "Zq0nW8rT3yU5iO7pA2sD4fG6hJ9kL1zX"
HMAC = "9f" * 32


def cookie_value(raw32: str = RAW32) -> str:
    """A Yii2 CSRF cookie value: an HMAC and the serialized [name, token], URL-encoded."""
    return quote(f'{HMAC}a:2:{{i:0;s:14:"{CSRF_COOKIE}";i:1;s:32:"{raw32}";}}', safe="")


def set_cookie(raw32: str = RAW32) -> str:
    return f"{CSRF_COOKIE}={cookie_value(raw32)}; path=/; HttpOnly; SameSite=Lax"


INCAPSULA_SCRIPT_STUB = (
    '<html>\r\n<head>\r\n<META NAME="robots" CONTENT="noindex,nofollow">\r\n'
    '<script src="/_Incapsula_Resource?SWJIYLWA=5074a7zq0000000000000000000000,zq00">\r\n'
    "</script>\r\n<body>\r\n</body></html>\r\n"
)
INCAPSULA_IFRAME_STUB = (
    '<html style="height:100%"><head><META NAME="ROBOTS" CONTENT="NOINDEX, NOFOLLOW"></head>'
    '<body style="margin:0px;height:100%"><iframe id="main-iframe" '
    'src="/_Incapsula_Resource?CWUDNSAI=27&incident_id=0-0&edet=12&mth=POST" frameborder=0 '
    'width="100%" height="100%">Request unsuccessful. Incapsula incident ID: 0-0</iframe>'
    "</body></html>"
)
HCAPTCHA_PAGE = (
    '<html><head><script src="https://js.hcaptcha.com/1/api.js" async defer></script></head>'
    '<body><form><div class="h-captcha" data-sitekey="zq-site"></div></form></body></html>'
)
HTML_PAGE = "<!DOCTYPE html><html><head><title>DTEK</title></head><body>zq</body></html>"
FORBIDDEN_PAGE = "<html><body><h1>403 Forbidden</h1></body></html>"
UNKNOWN_STREET_BODY = {"result": False, "text": "Error"}

type Answer = Callable[[httpx.Request], httpx.Response]


class Clock:
    """A fake monotonic clock; `sleep` advances it, records the delay and then yields, so
    a concurrent call could slip in at the new time if the client did not lock."""

    def __init__(self) -> None:
        self.now = START
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay
        await asyncio.sleep(0)


class Dtek:
    """DTEK behind MockTransport: `answers` in order, recording each request and its time."""

    def __init__(self, clock: Clock, answers: Iterable[Answer]) -> None:
        self.clock = clock
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []
        self.times: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.times.append(self.clock.now)
        return self.answers.pop(0)(request)

    @property
    def tokens(self) -> list[str]:
        """The CSRF tokens sent, in order (requests without one are left out)."""
        return [r.headers["x-csrf-token"] for r in self.requests if "x-csrf-token" in r.headers]

    def gaps(self) -> list[float]:
        return [later - earlier for earlier, later in pairwise(self.times)]


def make_dtek(
    *answers: Answer, jitter: Callable[[], float] | None = lambda: JITTER
) -> tuple[DtekHouseClient, Dtek]:
    """A client over a fake DTEK that answers with `answers` in order (bootstraps included).

    `jitter=None` keeps the client's default jitter.
    """
    clock = Clock()
    dtek = Dtek(clock, answers)
    http = make_client(transport=httpx.MockTransport(dtek))
    timing: dict[str, Any] = {"sleep": clock.sleep, "monotonic": clock.monotonic}
    if jitter is not None:
        timing["jitter"] = jitter
    return DtekHouseClient(http, **timing), dtek


def bootstrap(raw32: str | None = RAW32, status: int = 400) -> Answer:
    """DTEK's answer to a request without a token: 400, the CSRF cookie (none for None) and
    Imperva's cookies."""
    headers = [
        ("content-type", "text/html; charset=UTF-8"),
        ("set-cookie", "visid_incap_2398=zqvisid; path=/; HttpOnly"),
        ("set-cookie", "incap_ses_1234_2398=zqses; path=/"),
    ]
    if raw32 is not None:
        headers.append(("set-cookie", set_cookie(raw32)))
    return lambda request: httpx.Response(status, headers=headers, text="Bad Request (#400)")


def json_answer(
    body: Any, status: int = 200, *, content_type: str = "application/json; charset=UTF-8"
) -> Answer:
    content = json.dumps(body, ensure_ascii=False).encode()
    headers = {"content-type": content_type}
    return lambda request: httpx.Response(status, content=content, headers=headers)


def html_answer(text: str, status: int = 200, **headers: str) -> Answer:
    all_headers = {"content-type": "text/html; charset=UTF-8", **headers}
    return lambda request: httpx.Response(status, text=text, headers=all_headers)


def houses(street: str) -> Answer:
    """The captured getHomeNum answer for `street`."""
    return json_answer(HOME_NUM[street])


def with_houses(data: Any, **envelope: Any) -> Answer:
    """A getHomeNum answer with `data` and the envelope keys (result true by default)."""
    return json_answer({"result": True, "data": data, **envelope})


def connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def form(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.content.decode(), keep_blank_values=True)


def unmask(token: str) -> bytes:
    """The Yii2 token behind a masked one: base64url(mask + (mask XOR raw))."""
    raw = base64.urlsafe_b64decode(token)
    mask, masked = raw[:32], raw[32:]
    return bytes(m ^ x for m, x in zip(mask, masked, strict=True))


# --- module contract -----------------------------------------------------------------


def test_the_endpoint_and_the_limits() -> None:
    assert AJAX_URL == "https://www.dtek-kem.com.ua/ua/ajax"
    assert ORIGIN == "https://www.dtek-kem.com.ua"
    assert REFERER == "https://www.dtek-kem.com.ua/ua/shutdowns"
    assert CSRF_COOKIE == "_csrf-dtek-kem"
    assert (MIN_GAP_S, JITTER_S, BOOTSTRAP_TRIES, REQUEST_TIMEOUT_S) == (5.0, 2.0, 1, 10.0)
    # The worst run (a bootstrap, the gap, the request) ends inside the poll job's 30 s tick.
    assert REQUEST_TIMEOUT_S + MIN_GAP_S + JITTER_S + REQUEST_TIMEOUT_S < 30


def test_block_reasons_and_the_exception_types() -> None:
    assert BLOCK_REASONS == (
        "stub",
        "not_json",
        "csrf",
        "forbidden",
        "captcha",
        "redirect",
        "bootstrap",
    )
    for reason in BLOCK_REASONS:
        blocked = DtekBlocked(reason)
        assert blocked.reason == reason
        assert isinstance(blocked, SourceBlocked)
    with pytest.raises(ValueError):
        DtekBlocked("zq")
    assert issubclass(UnknownStreet, SourceError)
    assert not issubclass(UnknownStreet, SourceBlocked)


def test_a_street_answer_is_frozen() -> None:
    answer = StreetHouses({}, None)
    with pytest.raises(FrozenInstanceError):
        answer.stamp = "13:47 20.10.2026"  # type: ignore[misc]


# --- session: bootstrap and token ----------------------------------------------------


async def test_the_first_call_bootstraps_then_sends_a_masked_token() -> None:
    client, dtek = make_dtek(bootstrap(), houses(POGREBSKYI))

    await client.get_houses(POGREBSKYI)

    first, second = dtek.requests
    assert "x-csrf-token" not in first.headers
    assert form(first) == {"method": ["getStreets"]}
    assert f"{CSRF_COOKIE}=" in second.headers["cookie"]
    (token,) = dtek.tokens
    assert len(token) == 88 and token.endswith("==")  # base64url of 64 bytes, padding kept
    assert unmask(token) == RAW32.encode()


async def test_every_call_sends_a_fresh_token_with_the_same_secret() -> None:
    client, dtek = make_dtek(bootstrap(), houses(POGREBSKYI), houses(KOTENKA))

    await client.get_houses(POGREBSKYI)
    await client.get_houses(KOTENKA)

    first, second = dtek.tokens
    assert first != second
    assert unmask(first) == unmask(second) == RAW32.encode()
    assert len(dtek.requests) == 3  # one bootstrap for both


async def test_the_token_is_read_from_the_cookie_jar_on_every_request() -> None:
    renewed = houses(POGREBSKYI)

    def rotate(request: httpx.Request) -> httpx.Response:
        response = renewed(request)
        response.headers["set-cookie"] = set_cookie(RAW32_NEXT)
        return response

    client, dtek = make_dtek(bootstrap(), rotate, houses(KOTENKA))

    await client.get_houses(POGREBSKYI)
    await client.get_houses(KOTENKA)

    assert [unmask(t) for t in dtek.tokens] == [RAW32.encode(), RAW32_NEXT.encode()]


# --- requests ------------------------------------------------------------------------


async def test_the_home_num_body_has_exactly_the_five_fields() -> None:
    client, dtek = make_dtek(bootstrap(), houses(POGREBSKYI))

    await client.get_houses(POGREBSKYI)

    request = dtek.requests[1]
    assert request.headers["content-type"].startswith("application/x-www-form-urlencoded")
    assert form(request) == {
        "method": ["getHomeNum"],
        "data[0][name]": ["street"],
        "data[0][value]": [POGREBSKYI],  # double space kept, never a house number
        "data[1][name]": ["updateFact"],
        "data[1][value]": [""],
    }


async def test_get_streets_sends_only_the_method() -> None:
    client, dtek = make_dtek(bootstrap(), json_answer(STREETS))

    await client.get_streets()

    assert form(dtek.requests[1]) == {"method": ["getStreets"]}


async def test_every_request_is_an_honest_ajax_post() -> None:
    client, dtek = make_dtek(bootstrap(), json_answer(STREETS), houses(KOTENKA))

    await client.get_streets()
    await client.get_houses(KOTENKA)

    assert len(dtek.requests) == 3
    for request in dtek.requests:
        assert request.method == "POST"
        assert str(request.url) == AJAX_URL
        assert request.headers["user-agent"] == USER_AGENT
        assert "Mozilla" not in request.headers["user-agent"]
        assert request.headers["x-requested-with"] == "XMLHttpRequest"
        assert request.headers["referer"] == REFERER
        assert request.headers["origin"] == ORIGIN
        assert request.headers["accept"] == "application/json, text/javascript, */*; q=0.01"
        assert request.extensions["timeout"] == dict.fromkeys(
            ("connect", "read", "write", "pool"), REQUEST_TIMEOUT_S
        )


# --- rate limit ----------------------------------------------------------------------


async def test_requests_keep_the_gap_bootstrap_included() -> None:
    jitters = iter([0.4, 1.9, 0.7])
    client, dtek = make_dtek(
        bootstrap(), houses(POGREBSKYI), houses(KOTENKA), jitter=jitters.__next__
    )

    await client.get_houses(POGREBSKYI)
    await client.get_houses(KOTENKA)

    assert dtek.times[0] == START  # the first request goes at once
    assert dtek.gaps() == pytest.approx([MIN_GAP_S + 0.4, MIN_GAP_S + 1.9])


async def test_concurrent_calls_share_one_session_and_keep_the_gap() -> None:
    client, dtek = make_dtek(bootstrap(), houses(POGREBSKYI), houses(KOTENKA))

    first, second = await asyncio.gather(client.get_houses(POGREBSKYI), client.get_houses(KOTENKA))

    assert len(first.houses) == len(second.houses) == 4
    assert (client.requests, client.bootstraps) == (3, 1)
    assert dtek.gaps() == pytest.approx([MIN_GAP_S + JITTER] * 2)


async def test_the_default_jitter_stays_within_its_bound() -> None:
    client, dtek = make_dtek(
        bootstrap(), houses(POGREBSKYI), houses(KOTENKA), houses(POGREBSKYI), jitter=None
    )

    for street in (POGREBSKYI, KOTENKA, POGREBSKYI):
        await client.get_houses(street)

    assert all(MIN_GAP_S <= gap <= MIN_GAP_S + JITTER_S for gap in dtek.gaps())


async def test_a_failed_request_still_holds_back_the_next_one() -> None:
    client, dtek = make_dtek(bootstrap(), connect_error, houses(POGREBSKYI))

    with pytest.raises(SourceError):
        await client.get_houses(POGREBSKYI)
    await client.get_houses(POGREBSKYI)

    assert dtek.gaps() == pytest.approx([MIN_GAP_S + JITTER] * 2)


# --- counters ------------------------------------------------------------------------


async def test_the_counters_count_every_post_and_every_bootstrap() -> None:
    client, _ = make_dtek(
        bootstrap(),
        houses(POGREBSKYI),
        houses(KOTENKA),
        html_answer(INCAPSULA_SCRIPT_STUB),
        bootstrap(),
        houses(POGREBSKYI),
    )
    assert (client.requests, client.bootstraps) == (0, 0)

    await client.get_houses(POGREBSKYI)
    assert (client.requests, client.bootstraps) == (2, 1)

    await client.get_houses(KOTENKA)
    assert (client.requests, client.bootstraps) == (3, 1)

    with pytest.raises(DtekBlocked):
        await client.get_houses(POGREBSKYI)
    assert (client.requests, client.bootstraps) == (4, 1)

    await client.get_houses(POGREBSKYI)  # the stub reset the session
    assert (client.requests, client.bootstraps) == (6, 2)


# --- answers -------------------------------------------------------------------------


async def test_get_streets_returns_the_labels_byte_exact_and_in_order() -> None:
    client, _ = make_dtek(bootstrap(), json_answer(STREETS))

    labels = await client.get_streets()

    assert labels == tuple(STREETS["streets"])
    assert "вул.  Погребський шлях" in labels
    assert "вул. Погребський шлях" in labels


async def test_get_streets_drops_labels_that_are_not_strings() -> None:
    body = {"result": True, "streets": ["вул. Хрещатик", 5, None, ["x"], "вул.Садова 49"]}
    client, _ = make_dtek(bootstrap(), json_answer(body))

    assert await client.get_streets() == ("вул. Хрещатик", "вул.Садова 49")


@pytest.mark.parametrize(
    "body",
    [
        {"result": True, "streets": []},
        {"result": True, "streets": [5, None]},
        {"result": True, "streets": "вул. Хрещатик"},
        {"result": True, "streets": {"0": "вул. Хрещатик"}},
        {"result": True},
        {"result": False, "text": "Error"},
        {"streets": ["вул. Хрещатик"]},
        ["вул. Хрещатик"],
    ],
)
async def test_a_bad_street_catalogue_raises_a_source_error(body: Any) -> None:
    client, _ = make_dtek(bootstrap(), json_answer(body))

    with pytest.raises(SourceError) as raised:
        await client.get_streets()

    assert not isinstance(raised.value, (SourceBlocked, UnknownStreet))


async def test_the_captured_answer_passes_through_untouched() -> None:
    client, _ = make_dtek(bootstrap(), houses(POGREBSKYI))

    answer = await client.get_houses(POGREBSKYI)

    assert answer == StreetHouses(HOME_NUM[POGREBSKYI]["data"], "13:47 20.10.2026")
    assert list(answer.houses) == ["62", "70", "72", "72А"]


async def test_house_values_are_never_interpreted() -> None:
    client, _ = make_dtek(bootstrap(), houses(KOTENKA))

    answer = await client.get_houses(KOTENKA)

    assert answer.houses == HOME_NUM[KOTENKA]["data"]
    assert answer.houses["21"]["sub_type_reason"] == ["GPV11.1", "GPV44.1"]  # type: ignore[index]
    assert answer.houses["3"]["sub_type_reason"] == ["GPV44.1", "GPV11.1"]  # type: ignore[index]
    assert answer.stamp == "13:47 20.10.2026"


@pytest.mark.parametrize("data", [[], {}])
async def test_an_empty_data_means_no_houses(data: Any) -> None:
    client, _ = make_dtek(bootstrap(), with_houses(data, updateTimestamp="13:47 20.10.2026"))

    answer = await client.get_houses(POGREBSKYI)

    assert dict(answer.houses) == {}
    assert answer.stamp == "13:47 20.10.2026"


async def test_list_and_scalar_house_values_pass_through() -> None:
    data = {
        "1": [{"type": "2", "start_date": "10:46 20.10.2026"}, {"type": "1"}],
        "2": "<html>",
        "3": 5,
        "4": None,
        "5": {"type": 2, "cek": True},
    }
    client, _ = make_dtek(bootstrap(), with_houses(data, updateTimestamp="14:02 20.10.2026"))

    answer = await client.get_houses(POGREBSKYI)

    assert answer.houses == data
    assert answer.stamp == "14:02 20.10.2026"


@pytest.mark.parametrize("envelope", [{"updateTimestamp": 1347}, {"updateTimestamp": None}, {}])
async def test_a_stamp_that_is_not_a_string_is_none(envelope: dict[str, Any]) -> None:
    client, _ = make_dtek(bootstrap(), with_houses({}, **envelope))

    assert (await client.get_houses(POGREBSKYI)).stamp is None


@pytest.mark.parametrize(
    "body",
    [
        {"result": True, "updateTimestamp": "13:47 20.10.2026"},
        {"result": True, "data": "62"},
        {"result": True, "data": None},
        {"result": True, "data": [{"type": "2"}]},
        {"data": {}},
        {"result": "true", "data": {}},
        {"result": False, "text": "Server error"},
        {"result": False},
        [{"result": True}],
        "Error",
    ],
)
async def test_a_malformed_house_answer_raises_a_source_error(body: Any) -> None:
    client, _ = make_dtek(bootstrap(), json_answer(body))

    with pytest.raises(SourceError) as raised:
        await client.get_houses(POGREBSKYI)

    assert not isinstance(raised.value, (SourceBlocked, UnknownStreet))


# --- failures ------------------------------------------------------------------------


async def test_an_unknown_street_keeps_the_session() -> None:
    client, dtek = make_dtek(bootstrap(), json_answer(UNKNOWN_STREET_BODY), houses(KOTENKA))

    with pytest.raises(UnknownStreet):
        await client.get_houses("вул.   Київська")
    await client.get_houses(KOTENKA)

    assert len(dtek.requests) == 3
    assert client.bootstraps == 1


@pytest.mark.parametrize(
    "stub",
    [
        html_answer(INCAPSULA_SCRIPT_STUB),
        html_answer(INCAPSULA_IFRAME_STUB),
        json_answer(INCAPSULA_SCRIPT_STUB),  # a stub served as JSON (a JSON string)
        lambda request: httpx.Response(
            200, text=INCAPSULA_SCRIPT_STUB, headers={"content-type": "application/json"}
        ),
    ],
    ids=["script", "iframe", "json-string", "json-type"],
)
async def test_an_imperva_stub_with_200_is_blocked_and_resets_the_session(stub: Answer) -> None:
    client, dtek = make_dtek(bootstrap(), stub, bootstrap(), houses(POGREBSKYI))

    with pytest.raises(DtekBlocked) as raised:
        await client.get_houses(POGREBSKYI)
    await client.get_houses(POGREBSKYI)

    assert raised.value.reason == "stub"
    rebootstrap = dtek.requests[2]
    assert "x-csrf-token" not in rebootstrap.headers
    assert "cookie" not in rebootstrap.headers  # every cookie went, Imperva's too
    assert client.bootstraps == 2


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (html_answer(HTML_PAGE), "not_json"),
        (
            lambda request: httpx.Response(200, headers={"content-type": "application/json"}),
            "not_json",
        ),
        (json_answer("zq", content_type="text/plain"), "not_json"),
        (html_answer("Bad Request (#400)", 400), "csrf"),
        (json_answer({"name": "Bad Request", "status": 400}, 400), "csrf"),
        (html_answer(FORBIDDEN_PAGE, 403), "forbidden"),
        (json_answer({"result": False}, 403), "forbidden"),
        (html_answer(HCAPTCHA_PAGE), "captcha"),
        (html_answer(HCAPTCHA_PAGE.replace("hcaptcha", "hCaptcha"), 403), "captcha"),
        (html_answer("", 302, location=REFERER), "redirect"),
        (html_answer("", 301, location=f"{ORIGIN}/ua/ajax/"), "redirect"),
    ],
)
async def test_blocks_are_told_apart_and_reset_the_session(answer: Answer, reason: str) -> None:
    client, dtek = make_dtek(bootstrap(), answer, bootstrap(), houses(POGREBSKYI))

    with pytest.raises(DtekBlocked) as raised:
        await client.get_houses(POGREBSKYI)
    assert raised.value.reason == reason
    assert len(dtek.requests) == 2  # a redirect is not followed

    await client.get_houses(POGREBSKYI)
    assert client.bootstraps == 2


async def test_a_redirect_adds_exactly_one_request() -> None:
    client, dtek = make_dtek(
        bootstrap(), houses(POGREBSKYI), html_answer("", 302, location=REFERER)
    )
    await client.get_houses(POGREBSKYI)

    with pytest.raises(DtekBlocked) as raised:
        await client.get_houses(POGREBSKYI)

    assert raised.value.reason == "redirect"
    assert len(dtek.requests) == 3


@pytest.mark.parametrize(
    "answer",
    [
        html_answer(INCAPSULA_SCRIPT_STUB),
        html_answer(INCAPSULA_IFRAME_STUB),
        bootstrap(raw32=None),
        bootstrap(raw32=None, status=200),
        lambda request: httpx.Response(
            400, headers={"set-cookie": f"{CSRF_COOKIE}=zq-not-yii2; path=/"}
        ),
    ],
    ids=["script-stub", "iframe-stub", "400-no-cookie", "200-no-cookie", "unparsable-cookie"],
)
async def test_a_bootstrap_without_a_cookie_is_blocked_after_one_try(answer: Answer) -> None:
    client, dtek = make_dtek(answer, bootstrap(), houses(POGREBSKYI))

    with pytest.raises(DtekBlocked) as raised:
        await client.get_houses(POGREBSKYI)

    assert raised.value.reason == "bootstrap"
    assert len(dtek.requests) == BOOTSTRAP_TRIES == 1
    assert (client.requests, client.bootstraps) == (1, 1)

    await client.get_houses(POGREBSKYI)  # the next call bootstraps again
    assert "cookie" not in dtek.requests[1].headers
    assert client.bootstraps == 2


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (html_answer(HCAPTCHA_PAGE), "captcha"),
        (html_answer(FORBIDDEN_PAGE, 403), "forbidden"),
        (html_answer("", 302, location=REFERER), "redirect"),
    ],
)
async def test_a_block_during_the_bootstrap_raises_its_own_reason(
    answer: Answer, reason: str
) -> None:
    client, dtek = make_dtek(answer)

    with pytest.raises(DtekBlocked) as raised:
        await client.get_houses(POGREBSKYI)

    assert raised.value.reason == reason
    assert len(dtek.requests) == 1


async def test_a_connect_error_is_a_source_error_and_keeps_the_session() -> None:
    client, dtek = make_dtek(bootstrap(), connect_error, houses(POGREBSKYI))

    with pytest.raises(SourceError) as raised:
        await client.get_houses(POGREBSKYI)
    await client.get_houses(POGREBSKYI)

    assert not isinstance(raised.value, SourceBlocked)
    assert AJAX_URL in str(raised.value)
    assert len(dtek.requests) == 3
    assert client.bootstraps == 1


async def test_a_5xx_json_answer_is_a_source_error_and_keeps_the_session() -> None:
    client, dtek = make_dtek(bootstrap(), json_answer({"result": False}, 503), houses(POGREBSKYI))

    with pytest.raises(SourceError) as raised:
        await client.get_houses(POGREBSKYI)
    await client.get_houses(POGREBSKYI)

    assert not isinstance(raised.value, SourceBlocked)
    assert len(dtek.requests) == 3
    assert client.bootstraps == 1


async def test_post_turns_a_transport_error_into_a_source_error_without_the_body() -> None:
    http = make_client(transport=httpx.MockTransport(connect_error))

    with pytest.raises(SourceError) as raised:
        await post(http, AJAX_URL, data={"data[0][value]": "zq-body-marker"})

    assert AJAX_URL in str(raised.value)
    assert "zq-body-marker" not in str(raised.value)
    assert not isinstance(raised.value, SourceBlocked)


async def test_post_returns_the_answer() -> None:
    http = make_client(transport=httpx.MockTransport(json_answer({"result": True})))

    response = await post(http, AJAX_URL, data={"method": "getStreets"})

    assert response.json() == {"result": True}


# --- privacy -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answers",
    [
        [bootstrap(), json_answer(UNKNOWN_STREET_BODY)],
        [bootstrap(), html_answer(INCAPSULA_SCRIPT_STUB)],
        [bootstrap(), html_answer(HTML_PAGE)],
        [bootstrap(), html_answer("Bad Request (#400)", 400)],
        [bootstrap(), html_answer(FORBIDDEN_PAGE, 403)],
        [bootstrap(), html_answer(HCAPTCHA_PAGE)],
        [bootstrap(), html_answer("", 302, location=REFERER)],
        [bootstrap(), connect_error],
        [bootstrap(), json_answer({"result": False}, 503)],
        [bootstrap(), json_answer({"result": True, "data": POGREBSKYI})],
        [bootstrap(), json_answer({"result": False, "text": POGREBSKYI})],
        [bootstrap(raw32=None)],
    ],
    ids=[
        "unknown",
        "stub",
        "not-json",
        "csrf",
        "forbidden",
        "captcha",
        "redirect",
        "connect",
        "5xx",
        "malformed",
        "result-false",
        "bootstrap",
    ],
)
async def test_failures_never_carry_the_street_the_cookie_or_the_token(
    answers: list[Answer], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    client, dtek = make_dtek(*answers)

    with pytest.raises(SourceError) as raised:
        await client.get_houses(POGREBSKYI)

    hidden = [POGREBSKYI, "Погребськ", RAW32, cookie_value(), *dtek.tokens]
    for text in (str(raised.value), repr(raised.value), caplog.text):
        for secret in hidden:
            assert secret not in text
