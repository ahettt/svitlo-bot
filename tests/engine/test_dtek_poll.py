"""The DTEK per-house poll (`DtekHousePoller`): a fake DTEK, or the real client over
MockTransport (no network), and a tmp DB.

Times are computed in UTC (`at`), so windows across the DST change of 2026-10-25 stay real
time. House values follow the captures of 2026-10-20 (the lifecycle fixture); the
getHomeNum answers of ``dtek/home_num.json`` (the client fixture) come through the real
client. The CSRF cookie, the stubs and the captcha page are synthetic.
"""

import asyncio
import json
import logging
import math
import re
import sqlite3
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote

import httpx
import pytest

from svitlo.emergency.dtek_house import (
    Change,
    DtekRecord,
    HouseState,
    OutageClass,
    Phase,
    parse_dtek_time,
    read_house,
)
from svitlo.engine.dtek_history import (
    COVERAGE_KEYS,
    OUTAGE_KEYS,
    POLL_KEYS,
    SOURCE,
    house_ref,
)
from svitlo.engine.dtek_poll import (
    BLOCK_OUTCOMES,
    DTEK_CHECK_STREETS,
    DTEK_FRESH_FOR,
    DTEK_HOT_EVERY,
    DtekHousePoller,
    DtekPollStats,
    Outcome,
    dtek_house_backoff,
    sentinel_cap,
)
from svitlo.geo.dtek_address import TrackedHouse
from svitlo.geo.normalize import house_key
from svitlo.schedule.model import DayStatus, ScheduleDay, SlotState
from svitlo.sources.dtek import (
    BLOCK_REASONS,
    CSRF_COOKIE,
    MIN_GAP_S,
    DtekBlocked,
    DtekHouseClient,
    StreetHouses,
    UnknownStreet,
)
from svitlo.sources.http import SourceError, make_client
from svitlo.storage.db import Database
from svitlo.storage.repo import (
    Address,
    DtekMatch,
    DtekStatus,
    HistoryEvent,
    HistoryKind,
    Location,
    Repo,
    SourceState,
)
from svitlo.timeutil import KYIV, SLOTS_PER_DAY

FIXTURES = Path(__file__).parent.parent / "fixtures" / "dtek"
LISTED = json.loads((FIXTURES / "streets.json").read_text("utf-8"))["streets"]
HOME_NUM = json.loads((FIXTURES / "home_num.json").read_text("utf-8"))
# A plausible catalogue: the cut getStreets answer plus 1,000 synthetic labels.
CATALOGUE = (*LISTED, *(f"zq street {i}" for i in range(1000)))
IMPLAUSIBLE = tuple(f"zq {i}" for i in range(10))
STREETS = "<getStreets>"  # how FakeDtek records a catalogue call
KOTENKA = "вул. Котенка Сергія"
PIKHOTNA = "вул. Піхотна"
KHRESHCHATYK = "вул. Хрещатик"
POGREBSKYI = "вул.  Погребський шлях"  # two spaces, byte-exact as DTEK lists it
EMBANKMENT = "наб. Дніпровська"
LOGGER = "svitlo.engine.dtek_poll"
T0 = datetime(2026, 10, 20, 14, 0, tzinfo=KYIV)
FRESH = "14:00 20.10.2026"  # DTEK's stamp at T0: the sentinel waits 10 min
OLD = "13:30 20.10.2026"  # 30 min old at T0: the sentinel never asks
MARKER = "Екстренні відключення (Аварійне без застосування графіку погодинних відключень)"
KEY = b"zq-history-ref-key"  # the HISTORY_REF_KEY of most tests
NO_KEY_WARNING = "HISTORY_REF_KEY is not set: DTEK house refs change on every restart"

type AddAddress = Callable[..., Any]  # the conftest fixture
type Answer = Callable[[httpx.Request], httpx.Response]


def at(seconds: float, start: datetime = T0) -> datetime:
    """`seconds` of real time after `start`, in Kyiv time (safe across a DST change)."""
    return (start.astimezone(UTC) + timedelta(seconds=seconds)).astimezone(KYIV)


def minutes(n: float) -> int:
    """`n` minutes in seconds, for the tick helpers."""
    return int(n * 60)


def house(
    *groups: str, start: str = "", end: str = "", type_: str = "", sub_type: str = ""
) -> dict[str, Any]:
    """A raw getHomeNum house value; empty dates and type mean no record."""
    return {
        "sub_type": sub_type,
        "start_date": start,
        "end_date": end,
        "type": type_,
        "sub_type_reason": [f"GPV{group}" for group in groups],
        "voluntarily": None,
        "cek": None,
    }


def accident(
    *groups: str, start: str = "10:46 20.10.2026", end: str = "18:35 20.10.2026"
) -> dict[str, Any]:
    """An accident record like Піхотна 4's of 2026-10-20."""
    return house(*groups, start=start, end=end, type_="2", sub_type="Аварійні ремонтні роботи")


class FakeDtek:
    """DTEK as the poll job sees it (`DtekHouseApi`): the catalogue, raw houses per street
    and the stamp, or an error; records every call and counts it as one request."""

    def __init__(self) -> None:
        self.catalogue: tuple[str, ...] | SourceError = CATALOGUE
        self.houses: dict[str, dict[str, object]] = {}  # raw values, as DTEK sends them
        self.errors: dict[str, SourceError] = {}
        self.stamp: str | None = OLD
        self.calls: list[str] = []
        self.requests = 0
        self.bootstraps = 0

    async def get_streets(self) -> tuple[str, ...]:
        self.calls.append(STREETS)
        self.requests += 1
        if isinstance(self.catalogue, SourceError):
            raise self.catalogue
        return self.catalogue

    async def get_houses(self, street: str) -> StreetHouses:
        self.calls.append(street)
        self.requests += 1
        if (error := self.errors.get(street)) is not None:
            raise error
        return StreetHouses(dict(self.houses.get(street, {})), self.stamp)


@pytest.fixture
async def repo(tmp_path: Path) -> AsyncIterator[Repo]:
    async with Database(tmp_path / "svitlo.db") as db:
        yield Repo(db)


@pytest.fixture
def dtek() -> FakeDtek:
    return FakeDtek()


@pytest.fixture
def poller(repo: Repo, dtek: FakeDtek) -> DtekHousePoller:
    return DtekHousePoller(repo, dtek, T0, ref_key=KEY)


async def track(
    add_address: AddAddress,
    repo: Repo,
    chat_id: int,
    street: str,
    house_label: str = "1",
    group: str = "37.1",
) -> Address:
    """Save an address whose YASNO street label is `street` (DTEK's own label)."""
    return await add_address(
        repo, chat_id, street_label=street, house_label=house_label, group_key=group
    )


async def tick(poller: DtekHousePoller, first: int, last: int, origin: datetime = T0) -> None:
    """Run the job every 30 s from `first` to `last` seconds after `origin`, both included."""
    for second in range(first, last + 1, 30):
        await poller.poll(at(second, origin))


async def timeline(
    poller: DtekHousePoller, dtek: FakeDtek, first: int, last: int, origin: datetime = T0
) -> list[tuple[float, str]]:
    """Run the job like `tick`; returns each call as (minutes after `origin`, street or
    STREETS) and checks that no run makes more than one call."""
    calls: list[tuple[float, str]] = []
    for second in range(first, last + 1, 30):
        before = len(dtek.calls)
        await poller.poll(at(second, origin))
        assert len(dtek.calls) - before <= 1, f"two calls in the run at {second} s"
        calls.extend((second / 60, call) for call in dtek.calls[before:])
    return calls


async def poll_rows(repo: Repo) -> list[HistoryEvent]:
    return [stored.event for stored in await repo.history_events(HistoryKind.DTEK_POLL)]


async def downs(repo: Repo) -> list[HistoryEvent]:
    return [
        stored.event
        for stored in await repo.history_events(HistoryKind.SOURCE_DOWN)
        if stored.event.source == SOURCE
    ]


def messages(caplog: pytest.LogCaptureFixture, level: int = logging.DEBUG) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno >= level]


def changes(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The record transitions logged, in order."""
    return re.findall(r"DTEK house record (\w+):", "\n".join(messages(caplog)))


# --- DTEK behind MockTransport, for the real client ------------------------------------

RAW32 = "Zq7mK2pX9vB4nR8sT1wY6cE3hJ5fL0aD"  # the unmasked Yii2 token in the cookie
INCAPSULA_STUB = (
    '<html><head><META NAME="robots" CONTENT="noindex,nofollow">'
    '<script src="/_Incapsula_Resource?SWJIYLWA=5074a7zq0000000000000000000000,zq00">'
    "</script></head><body></body></html>"
)
HCAPTCHA_PAGE = (
    '<html><head><script src="https://js.hcaptcha.com/1/api.js" async defer></script></head>'
    '<body><form><div class="h-captcha" data-sitekey="zq-site"></div></form></body></html>'
)
FORBIDDEN_PAGE = "<html><body><h1>403 Forbidden</h1></body></html>"


def csrf_cookie() -> str:
    """A Yii2 CSRF cookie: an HMAC and the serialized [name, token], URL-encoded."""
    value = quote(f'{"9f" * 32}a:2:{{i:0;s:14:"{CSRF_COOKIE}";i:1;s:32:"{RAW32}";}}', safe="")
    return f"{CSRF_COOKIE}={value}; path=/; HttpOnly"


def json_answer(body: Any) -> Answer:
    content = json.dumps(body, ensure_ascii=False).encode()
    headers = {"content-type": "application/json; charset=UTF-8"}
    return lambda request: httpx.Response(200, content=content, headers=headers)


def html_answer(text: str, status: int = 200) -> Answer:
    headers = {"content-type": "text/html; charset=UTF-8"}
    return lambda request: httpx.Response(status, text=text, headers=headers)


def connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def form(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.content.decode(), keep_blank_values=True)


class Site:
    """DTEK's AJAX endpoint: a request without a token gets 400 and the CSRF cookie,
    getStreets the catalogue, getHomeNum the next `script` answer, else `homes[street]`."""

    def __init__(self, homes: dict[str, Any] | None = None, script: Iterable[Answer] = ()) -> None:
        self.homes = HOME_NUM if homes is None else homes
        self.script = list(script)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if "x-csrf-token" not in request.headers:
            headers = [("content-type", "text/html"), ("set-cookie", csrf_cookie())]
            return httpx.Response(400, headers=headers, text="Bad Request (#400)")
        sent = form(request)
        if sent["method"] == ["getStreets"]:
            return json_answer({"result": True, "streets": list(CATALOGUE)})(request)
        if self.script:
            return self.script.pop(0)(request)
        return json_answer(self.homes[sent["data[0][value]"][0]])(request)

    @property
    def tokens(self) -> list[str]:
        return [r.headers["x-csrf-token"] for r in self.requests if "x-csrf-token" in r.headers]


@pytest.fixture
async def connect() -> AsyncIterator[Callable[[Site], DtekHouseClient]]:
    """``connect(site)``: a real client over `site`, with a fake clock and no jitter."""
    clients: list[httpx.AsyncClient] = []

    async def no_sleep(delay: float) -> None:
        pass

    def make(site: Site) -> DtekHouseClient:
        http = make_client(transport=httpx.MockTransport(site))
        clients.append(http)
        return DtekHouseClient(http, sleep=no_sleep, monotonic=lambda: 0.0, jitter=lambda: 0.0)

    yield make
    for http in clients:
        await http.aclose()


# --- the module's contract -------------------------------------------------------------


@pytest.mark.parametrize(
    ("failures", "wait"),
    [(0, 0), (1, 1), (2, 2), (3, 4), (4, 8), (5, 16), (6, 32), (7, 60), (12, 60)],
)
def test_the_backoff_doubles_from_1_to_60_minutes(failures: int, wait: int) -> None:
    assert dtek_house_backoff(failures) == timedelta(minutes=wait)


@pytest.mark.parametrize(
    ("streets", "cap"), [(1, 1), (3, 1), (7, 1), (8, 2), (12, 3), (16, 4), (100, 4)]
)
def test_the_sentinel_asks_at_most_a_quarter_of_the_streets_and_4_per_cycle(
    streets: int, cap: int
) -> None:
    assert sentinel_cap(streets) == cap


def test_every_block_reason_and_outcome_has_its_counter() -> None:
    assert set(BLOCK_OUTCOMES) == set(BLOCK_REASONS)
    assert {outcome.value for outcome in Outcome} == {
        "ok",
        "stub",
        "bad_request",
        "forbidden",
        "unknown_street",
        "failed",
    }
    assert {outcome.value for outcome in Outcome} <= set(POLL_KEYS)
    assert BLOCK_OUTCOMES["captcha"] is BLOCK_OUTCOMES["forbidden"] is Outcome.FORBIDDEN
    assert BLOCK_OUTCOMES["csrf"] is Outcome.BAD_REQUEST


def test_a_window_ends_with_its_utc_hour() -> None:
    first = datetime(2026, 10, 25, 3, 10, tzinfo=KYIV)  # 00:10 UTC, summer time
    repeated = datetime(2026, 10, 25, 3, 10, fold=1, tzinfo=KYIV)  # 01:10 UTC, winter time
    stats = DtekPollStats(first)

    assert not stats.due(datetime(2026, 10, 25, 3, 59, tzinfo=KYIV))
    assert stats.due(repeated)  # the same wall-clock hour, the next hour in real time

    stats.reset(repeated)

    assert stats.start.astimezone(UTC) == datetime(2026, 10, 25, 1, 0, tzinfo=UTC)
    assert not stats.due(datetime(2026, 10, 25, 1, 59, tzinfo=UTC))


# --- what DTEK is asked -----------------------------------------------------------------


async def test_without_an_address_nothing_is_asked_and_an_hourly_row_still_comes(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo
) -> None:
    await tick(poller, 0, minutes(61))

    assert dtek.calls == []  # not even the catalogue
    assert await repo.get_source_state(SOURCE) == SourceState(SOURCE)
    (row,) = await poll_rows(repo)
    assert (row.at, row.source, row.scope, row.ref) == (T0, SOURCE, None, None)
    assert row.key == "dtekpoll:2026-10-20T11:00:00+00:00"
    assert row.payload == {**dict.fromkeys(POLL_KEYS, 0), "window_end": at(3600).isoformat()}


async def test_only_the_dtek_streets_of_saved_addresses_are_asked(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA, "21", "11.1")
    await track(add_address, repo, 2, KHRESHCHATYK, "1", "57.1")
    await track(add_address, repo, 3, "вул. Зqмаркерна", "5")  # DTEK lists no such street

    calls = await timeline(poller, dtek, 0, minutes(14))

    assert calls == [(0, STREETS), (0.5, KOTENKA), (1, KHRESHCHATYK)]
    await poller.flush(at(minutes(14)))
    (row,) = await poll_rows(repo)
    assert {k: row.payload[k] for k in ("streets", "houses", "unmatched")} == {
        "streets": 2,
        "houses": 2,
        "unmatched": 1,
    }


async def test_the_round_follows_the_saved_addresses(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    kotenka = await track(add_address, repo, 1, KOTENKA)
    await track(add_address, repo, 2, KHRESHCHATYK)
    await tick(poller, 0, 60)
    assert await repo.delete_address(1, kotenka.id)
    await track(add_address, repo, 3, PIKHOTNA)

    calls = await timeline(poller, dtek, 90, minutes(16))

    assert calls == [(15.5, PIKHOTNA), (16, KHRESHCHATYK)]  # within 15 min, with no hook


async def test_two_chats_in_one_building_share_one_tracked_house(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA, "21А")
    await track(add_address, repo, 2, KOTENKA, "21/А")

    await tick(poller, 0, 30)

    assert dtek.calls == [STREETS, KOTENKA]  # one request for the street
    await poller.flush(at(60))
    (row,) = await poll_rows(repo)
    assert (row.payload["houses"], row.payload["streets"]) == (1, 1)


async def test_the_catalogue_is_fetched_once_a_day(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA)
    await tick(poller, 0, minutes(30))
    assert dtek.calls.count(STREETS) == 1

    day = minutes(24 * 60)
    calls = await timeline(poller, dtek, day, day + 60)

    assert [call for _, call in calls] == [STREETS, KOTENKA]


@pytest.mark.parametrize(
    "refresh",
    [SourceError("HTTP 503 from https://www.dtek-kem.com.ua/ua/ajax"), IMPLAUSIBLE],
    ids=["failed", "implausible"],
)
async def test_a_failed_or_implausible_refresh_keeps_the_previous_catalogue(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    refresh: tuple[str, ...] | SourceError,
) -> None:
    await track(add_address, repo, 1, KOTENKA)
    await tick(poller, 0, 30)
    dtek.catalogue = refresh

    day = minutes(24 * 60)
    calls = await timeline(poller, dtek, day, day + minutes(2))

    assert [call for _, call in calls] == [STREETS, KOTENKA]  # mapped with the old one


async def test_an_implausible_first_catalogue_is_a_failure_and_backs_off(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA)
    dtek.catalogue = IMPLAUSIBLE

    await tick(poller, 0, 30)

    assert dtek.calls == [STREETS]
    state = await repo.get_source_state(SOURCE)
    assert (state.consecutive_failures, state.last_error) == (1, "implausible street catalogue")
    (down,) = await downs(repo)
    assert down.payload["error"] == "implausible street catalogue"
    dtek.catalogue = CATALOGUE

    calls = await timeline(poller, dtek, 60, 90)

    assert calls == [(1, STREETS), (1.5, KOTENKA)]  # after the 1-min backoff


async def test_without_a_new_stamp_a_full_round_runs_every_15_minutes(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA)
    await track(add_address, repo, 2, PIKHOTNA)

    calls = await timeline(poller, dtek, 0, minutes(31))

    assert calls == [
        (0, STREETS),
        (0.5, KOTENKA),
        (1, PIKHOTNA),
        (15.5, KOTENKA),
        (16, PIKHOTNA),
        (30.5, KOTENKA),
        (31, PIKHOTNA),
    ]


async def test_the_sentinel_waits_10_minutes_after_dteks_stamp(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA)
    dtek.stamp = FRESH

    calls = await timeline(poller, dtek, 0, minutes(14))

    assert calls == [(0, STREETS), (0.5, KOTENKA), (10, KOTENKA)]  # the sentinel at 14:10


async def test_the_sentinel_asks_nothing_once_the_stamp_is_over_20_minutes_old(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA)
    dtek.stamp = "13:39 20.10.2026"  # 21 min old at the first answer

    calls = await timeline(poller, dtek, 0, minutes(15))

    assert calls == [(0, STREETS), (0.5, KOTENKA)]


async def test_a_new_stamp_the_sentinel_sees_queues_the_other_streets(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    for chat_id, street in enumerate((KOTENKA, PIKHOTNA, KHRESHCHATYK), 1):
        await track(add_address, repo, chat_id, street)
    dtek.stamp = FRESH
    first = await timeline(poller, dtek, 0, minutes(9.5))
    assert first == [(0, STREETS), (0.5, KOTENKA), (1, PIKHOTNA), (1.5, KHRESHCHATYK)]
    dtek.stamp = "14:09 20.10.2026"

    later = await timeline(poller, dtek, minutes(10), minutes(25.5))

    assert later == [
        (10, KOTENKA),  # the sentinel sees 14:09
        (10.5, PIKHOTNA),
        (11, KHRESHCHATYK),
        (19, PIKHOTNA),  # the next sentinel, 10 min after 14:09, rotates
        (25, KOTENKA),  # the fallback round, 15 min after the sentinel queued one
        (25.5, PIKHOTNA),
    ]
    assert "DTEK house update: dtek_updated_at=2026-10-20T14:09:00+03:00" in messages(caplog)


async def test_the_sentinel_cap_holds_while_dtek_sends_no_stamp(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    streets = [label for label in LISTED if label != EMBANKMENT][:8]  # cap 2
    for chat_id, street in enumerate(streets, 1):
        await track(add_address, repo, chat_id, street)
    dtek.stamp = None  # an unknown stamp: due every 150 s, but for the cap

    calls = await timeline(poller, dtek, 0, minutes(15))

    round_calls = [(n / 2 + 0.5, street) for n, street in enumerate(sorted(streets))]
    assert calls == [(0, STREETS), *round_calls, (4.5, sorted(streets)[0]), (7, sorted(streets)[1])]


@pytest.mark.parametrize("offset", [0, 7, 13])
async def test_an_hour_of_polling_stays_within_the_budget(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
    offset: int,
) -> None:
    """3 streets, DTEK refreshing every 15 min from T0 + `offset` minutes: at most one round
    per new stamp or 15 min, one sentinel call per cycle (min(4, max(1, 3 // 4)) = 1) and
    the catalogue once, so 5·3 + 5·1 + 1 = 21 calls in 61 min."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    streets = (KOTENKA, PIKHOTNA, KHRESHCHATYK)
    for chat_id, street in enumerate(streets, 1):
        await track(add_address, repo, chat_id, street)
    calls: list[str] = []
    for second in range(0, minutes(61) + 1, 30):
        mark = offset + 15 * math.floor((second / 60 - offset) / 15)
        dtek.stamp = (T0 + timedelta(minutes=mark)).strftime("%H:%M %d.%m.%Y")
        before = len(dtek.calls)
        await poller.poll(at(second))
        assert len(dtek.calls) - before <= 1  # one call per tick
        calls.extend(dtek.calls[before:])

    assert len(calls) <= 5 * 3 + 5 * 1 + 1
    assert calls.count(STREETS) == 1
    assert all(4 <= calls.count(street) <= 7 for street in streets)
    cycles: list[int] = [0]  # sentinel calls per cycle; a cycle ends at a round build
    for message in messages(caplog):
        if message.startswith("DTEK house map:"):
            cycles.append(0)
        elif message.startswith(("DTEK house sentinel:", "DTEK house update:")):
            cycles[-1] += 1
            if message.startswith("DTEK house update:"):  # it queued a round
                cycles.append(0)
    assert sum(cycles) >= 3  # the sentinel did run
    assert max(cycles) <= sentinel_cap(len(streets))


# --- what the tracker is given -----------------------------------------------------------


async def test_an_answer_with_empty_data_gives_the_tracker_nothing(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", end="14:20 20.10.2026"), "6": house("37.1")}
    await tick(poller, 0, 30)
    dtek.houses[PIKHOTNA] = {}  # PHP's empty array: no houses at all

    await tick(poller, 60, minutes(60))  # four more rounds, the ETA long past

    assert changes(caplog) == ["open"]
    (row,) = await poll_rows(repo)
    assert row.payload["records"] == 1


async def test_a_house_missing_from_the_answer_has_no_record(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1"), "6": house("37.1")}  # ETA 18:35
    await tick(poller, 0, 30)
    dtek.houses[PIKHOTNA] = {"6": house("37.1")}

    await tick(poller, 60, minutes(15.5))

    assert changes(caplog) == ["open", "closed"]  # gone hours before its ETA


async def test_an_ambiguous_house_is_never_observed(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, EMBANKMENT, "26/Ж", "37.1")
    record = accident("37.1", end="14:20 20.10.2026")
    dtek.houses[EMBANKMENT] = {"26 Ж": record, "26Ж": house("45.1")}  # by group: «26 Ж»
    await tick(poller, 0, 30)
    dtek.houses[EMBANKMENT] = {"26 Ж": house("37.1"), "26-Ж": house("37.1"), "26Ж": house("45.1")}

    await tick(poller, 60, minutes(60))  # the ETA long past

    assert changes(caplog) == ["open"]  # neither expired nor closed
    (row,) = await poll_rows(repo)
    assert (row.payload["ambiguous_houses"], row.payload["records"]) == (1, 1)


async def test_the_captured_answers_open_nothing(
    repo: Repo,
    add_address: AddAddress,
    connect: Callable[[Site], DtekHouseClient],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, POGREBSKYI, "62", "1.1")
    await track(add_address, repo, 2, KOTENKA, "21", "11.1")
    await track(add_address, repo, 3, KOTENKA, "3", "44.1")
    await track(add_address, repo, 4, KOTENKA, "7/А", "11.1")  # DTEK lists 44.1 only
    site = Site()
    poller = DtekHousePoller(repo, connect(site), T0, ref_key=KEY)

    await tick(poller, 0, 60)

    bodies = [form(r) for r in site.requests if form(r).get("method") == ["getHomeNum"]]
    assert [body["data[0][value]"] for body in bodies] == [[POGREBSKYI], [KOTENKA]]
    for body in bodies:  # the street only: never a house number
        assert set(body) == {
            "method",
            "data[0][name]",
            "data[0][value]",
            "data[1][name]",
            "data[1][value]",
        }
        assert body["data[1][value]"] == [""]
    assert changes(caplog) == []
    assert any(
        m.startswith("DTEK house round: streets=2 requests=2 stub=0 forbidden=0 houses=4 records=0")
        for m in messages(caplog)
    )
    await poller.flush(at(90))
    (row,) = await poll_rows(repo)
    gauges = ("houses", "records", "never_seen", "group_mismatch", "ambiguous_houses")
    assert {k: row.payload[k] for k in gauges} == {
        "houses": 4,
        "records": 0,
        "never_seen": 0,
        "group_mismatch": 1,  # 7/А
        "ambiguous_houses": 0,
    }
    assert (row.payload["requests"], row.payload["bootstraps"], row.payload["ok"]) == (4, 1, 3)


async def test_the_captured_two_group_houses_list_both_groups(
    connect: Callable[[Site], DtekHouseClient],
) -> None:
    answer = await connect(Site()).get_houses(KOTENKA)

    reads = {label: read_house(value, T0) for label, value in answer.houses.items()}

    assert reads["21"].groups == ("11.1", "44.1")
    assert reads["3"].groups == ("44.1", "11.1")
    assert all(read.record is None and read.skip is None for read in reads.values())


# --- failures ------------------------------------------------------------------------------


async def test_a_stub_mid_round_backs_off_and_resumes_with_the_same_street(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    for chat_id, street in enumerate((KOTENKA, PIKHOTNA, KHRESHCHATYK), 1):
        await track(add_address, repo, chat_id, street)
    dtek.houses[KHRESHCHATYK] = {"1": accident("37.1", end="14:20 20.10.2026")}
    await tick(poller, 0, 90)  # round 1: Хрещатик's record opens
    dtek.errors[PIKHOTNA] = DtekBlocked("stub")

    calls = await timeline(poller, dtek, minutes(15.5), minutes(46.5))

    assert calls == [
        (15.5, KOTENKA),
        (16, KHRESHCHATYK),  # its record makes it hot: ahead of its turn, as the round's call
        (16.5, PIKHOTNA),  # a stub: 1 min of backoff
        (17.5, PIKHOTNA),  # 2 min
        (19.5, PIKHOTNA),  # 4 min
        (23.5, PIKHOTNA),  # 8 min
        (31.5, PIKHOTNA),  # 16 min; it outranks the hot street and the round due at 30:30
    ]
    state = await repo.get_source_state(SOURCE)
    assert state.consecutive_failures == 5
    (down,) = await downs(repo)
    assert down.payload["error"] == "DTEK house request blocked (stub)"
    assert "DTEK house blocked (stub; 5 in a row; next try in 0:16:00)" in messages(caplog)
    del dtek.errors[PIKHOTNA]

    resumed = await timeline(poller, dtek, minutes(47.5), minutes(48.5))

    assert resumed == [
        (47.5, PIKHOTNA),
        (48, KHRESHCHATYK),  # the ask at its ETA (14:22), held back by the failures
        (48.5, KOTENKA),  # the next round
    ]
    assert changes(caplog) == ["open"]  # the record stayed open, its ETA long past
    assert (await repo.get_source_state(SOURCE)).consecutive_failures == 0


async def test_an_unknown_street_is_no_failure_and_waits_for_the_next_catalogue(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, KOTENKA, "1")
    await track(add_address, repo, 2, KOTENKA, "2")
    await track(add_address, repo, 3, KHRESHCHATYK)
    dtek.errors[KOTENKA] = UnknownStreet()

    first = await timeline(poller, dtek, 0, minutes(16))

    assert first == [(0, STREETS), (0.5, KOTENKA), (1, KHRESHCHATYK), (15.5, KHRESHCHATYK)]
    assert (await repo.get_source_state(SOURCE)).consecutive_failures == 0
    assert await downs(repo) == []
    assert "DTEK house: unknown street skipped until the next catalogue (addresses=2)" in messages(
        caplog
    )
    del dtek.errors[KOTENKA]
    day = minutes(24 * 60)

    later = await timeline(poller, dtek, day, day + 60)

    assert [call for _, call in later] == [STREETS, KOTENKA, KHRESHCHATYK]


async def test_a_round_of_unknown_streets_is_one_failure_and_they_are_asked_again(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA)
    await track(add_address, repo, 2, KHRESHCHATYK)
    dtek.errors = {KOTENKA: UnknownStreet(), KHRESHCHATYK: UnknownStreet()}  # a new form

    await tick(poller, 0, 60)

    assert dtek.calls == [STREETS, KOTENKA, KHRESHCHATYK]
    state = await repo.get_source_state(SOURCE)
    assert (state.consecutive_failures, state.last_error) == (1, "all streets unknown")
    (down,) = await downs(repo)
    assert down.at == at(60)
    dtek.errors.clear()

    calls = await timeline(poller, dtek, 90, minutes(18))

    assert calls[0][0] >= 2  # after the 1-min backoff
    assert [call for _, call in calls] == [KOTENKA, KHRESHCHATYK, STREETS, KOTENKA, KHRESHCHATYK]


@pytest.mark.parametrize(
    ("answer", "reason"),
    [(html_answer(FORBIDDEN_PAGE, 403), "forbidden"), (html_answer(HCAPTCHA_PAGE), "captcha")],
    ids=["403", "hcaptcha"],
)
async def test_a_403_or_a_captcha_stops_polling_until_a_restart(
    repo: Repo,
    add_address: AddAddress,
    connect: Callable[[Site], DtekHouseClient],
    caplog: pytest.LogCaptureFixture,
    answer: Answer,
    reason: str,
) -> None:
    await track(add_address, repo, 1, KOTENKA)
    site = Site(script=[answer])
    poller = DtekHousePoller(repo, connect(site), T0, ref_key=KEY)
    await tick(poller, 0, 30)
    sent = len(site.requests)

    await tick(poller, 60, minutes(120))  # 2 h of ticks

    assert len(site.requests) == sent == 3  # bootstrap, catalogue, the blocked street
    assert poller.stopped
    aborts = [r for r in caplog.records if "abort criterion" in r.getMessage()]
    assert [r.levelno for r in aborts] == [logging.WARNING]
    assert aborts[0].getMessage() == (
        f"DTEK house blocked (forbidden{'' if reason == 'forbidden' else ': captcha'}; "
        "1 in a row; abort criterion: 403/hCaptcha; polling stopped until restart)"
    )
    rows = await poll_rows(repo)
    assert [(row.payload["forbidden"], row.payload["requests"]) for row in rows] == [
        (1, 3),
        (0, 0),
    ]
    restarted = Site()

    await DtekHousePoller(repo, connect(restarted), at(minutes(121)), ref_key=KEY).poll(
        at(minutes(121))
    )

    assert restarted.requests  # a new process asks again


async def test_failures_never_put_a_label_into_the_source_state_or_the_history(
    repo: Repo,
    add_address: AddAddress,
    connect: Callable[[Site], DtekHouseClient],
    tmp_path: Path,
) -> None:
    await track(add_address, repo, 1, KOTENKA, "7/А")
    await track(add_address, repo, 2, KHRESHCHATYK, "77/Zq")
    script = [
        html_answer(INCAPSULA_STUB),
        connect_error,
        json_answer({"result": False, "text": "Error"}),
        json_answer({"result": False, "text": "Error"}),
    ]
    poller = DtekHousePoller(repo, connect(Site(script=script)), T0, ref_key=KEY)
    labels = (KOTENKA, KHRESHCHATYK, "Котенка", "Хрещатик", "7/А", "77/Zq", "77ZQ")

    await tick(poller, 0, minutes(1.5))  # the catalogue, a stub, then a transport error

    error = (await repo.get_source_state(SOURCE)).last_error
    assert error == "POST to https://www.dtek-kem.com.ua/ua/ajax failed: ConnectError"

    await tick(poller, minutes(2), minutes(5))  # then every street unknown

    errors = [down.payload["error"] for down in await downs(repo)]
    assert errors == ["DTEK house request blocked (stub)", "all streets unknown"]
    with closing(sqlite3.connect(tmp_path / "svitlo.db")) as conn:
        stored = repr(
            [
                *conn.execute("SELECT * FROM history_events").fetchall(),
                *conn.execute("SELECT * FROM source_state").fetchall(),
            ]
        )
    assert "dtek_house" in stored  # the dump holds the DTEK rows
    for label in labels:
        assert label not in stored


async def test_a_round_logs_counts_only(
    tmp_path: Path,
    add_address: AddAddress,
    connect: Callable[[Site], DtekHouseClient],
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with Database(tmp_path / "svitlo.db") as db:
        # Address ids no number in a log line could match by chance.
        await db.conn.execute(
            "UPDATE sqlite_sequence SET seq = ? WHERE name = 'addresses'", (731000500,)
        )
        await db.conn.commit()
        repo = Repo(db)
        tracked = [
            await track(add_address, repo, 731000001, POGREBSKYI, "72А", "1.1"),
            await track(add_address, repo, 731000002, KOTENKA, "7/А", "44.1"),
            await track(add_address, repo, 731000003, KHRESHCHATYK, "77/Zq", "57.1"),
        ]
        homes = json.loads(json.dumps(HOME_NUM))  # a copy with a record and an unknown street
        homes[POGREBSKYI]["data"]["72А"] = accident("1.1", start="13:40 20.10.2026")
        homes[KHRESHCHATYK] = {"result": False, "text": "Error"}
        site = Site(homes)
        poller = DtekHousePoller(repo, connect(site), T0, ref_key=KEY)
        caplog.set_level(logging.DEBUG)  # every logger, the client's and the DB's included

        await tick(poller, 0, 90)
        await poller.flush(at(120))

    text = caplog.text
    assert "DTEK house round:" in text
    assert "DTEK house record open:" in text
    assert "DTEK house: unknown street skipped" in text
    cookie = csrf_cookie().split(";")[0].partition("=")[2]
    secrets = [RAW32, cookie, *site.tokens, KEY.decode()]
    labels = [POGREBSKYI, KOTENKA, KHRESHCHATYK, "Погребський", "Котенка", "Хрещатик"]
    houses = ["72А", "7/А", "77/Zq", "77ZQ"]
    ids = [str(a.id) for a in tracked] + [str(a.chat_id) for a in tracked]
    assert all(a.id > 731000500 for a in tracked)
    for value in (*secrets, *labels, *houses):
        assert value not in text
    for value in ids:
        assert value not in without_sql_echo(caplog)


def without_sql_echo(caplog: pytest.LogCaptureFixture) -> str:
    """Every record but aiosqlite's DEBUG echo of each statement with its parameters,
    which carries the address ids of ``dtek_status`` writes and reads (production logs at
    INFO for that reason: findings, 2026-10-21); no record at INFO or above has one."""
    echo = [r for r in caplog.records if r.name == "aiosqlite"]
    assert all(r.levelno == logging.DEBUG for r in echo)
    return "\n".join(r.getMessage() for r in caplog.records if r.name != "aiosqlite")


# --- the hourly counters --------------------------------------------------------------------


async def test_each_outcome_of_the_real_client_is_counted_in_the_hourly_row(
    repo: Repo, add_address: AddAddress, connect: Callable[[Site], DtekHouseClient]
) -> None:
    await track(add_address, repo, 1, KOTENKA, "21", "11.1")
    await track(add_address, repo, 2, KHRESHCHATYK, "1", "57.1")
    answers = [
        json_answer(
            {"result": True, "data": {"21": house("11.1", "44.1")}, "updateTimestamp": OLD}
        ),
        html_answer(INCAPSULA_STUB),  # Хрещатик: a stub, the session is reset
        html_answer("Bad Request (#400)", 400),  # with a token: CSRF, reset again
        json_answer({"result": False, "text": "Error"}),  # an unknown street
        connect_error,  # Котенка in round 2
        html_answer(FORBIDDEN_PAGE, 403),
    ]
    poller = DtekHousePoller(repo, connect(Site(script=answers)), T0, ref_key=KEY)

    await tick(poller, 0, minutes(60))

    (row,) = await poll_rows(repo)
    assert row.at == T0
    assert row.key == "dtekpoll:2026-10-20T11:00:00+00:00"
    assert set(row.payload) == set(POLL_KEYS)
    assert "start" not in row.payload
    assert row.payload == {
        "window_end": "2026-10-20T15:00:00+03:00",
        "requests": 10,  # 3 bootstraps among them, each answered 400 as expected
        "bootstraps": 3,
        "ok": 2,  # the catalogue and Котенка
        "stub": 1,
        "forbidden": 1,
        "bad_request": 1,
        "unknown_street": 1,
        "failed": 1,
        "sentinel": 0,
        "expiry": 0,
        "hot": 0,
        "on_demand": 0,
        "updates": 1,
        "rounds": 1,
        "streets": 2,
        "houses": 2,
        "unmatched": 0,
        "records": 0,
        "discarded": 0,
        "unreadable": 0,
        "ambiguous_houses": 0,
        "never_seen": 0,
        "group_mismatch": 0,
        "streets_skipped": 1,
        "backoff_max_s": 120,
    }


async def test_discarded_and_unreadable_reads_are_counted(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    for chat_id, label in enumerate(("1", "2", "3", "4"), 1):
        await track(add_address, repo, chat_id, KOTENKA, label)
    dtek.houses[KOTENKA] = {
        "1": {**accident("37.1"), "cek": "1"},
        "2": accident("37.1", start="10:00 02.07.2025"),  # stale
        "3": "<html>",  # unreadable
        "4": accident("37.1", start="2026-10-20 10:10"),  # unparsed
    }

    await tick(poller, 0, 30)
    await poller.flush(at(60))

    (row,) = await poll_rows(repo)
    assert (row.payload["discarded"], row.payload["unreadable"]) == (2, 2)
    assert row.payload["records"] == 0


async def test_a_restart_in_the_same_hour_writes_its_own_row(repo: Repo, dtek: FakeDtek) -> None:
    first = DtekHousePoller(repo, dtek, at(minutes(10)), ref_key=KEY)
    await first.poll(at(minutes(10)))
    await first.flush(at(minutes(20)))  # the shutdown
    second = DtekHousePoller(repo, dtek, at(minutes(21)), ref_key=KEY)

    await tick(second, minutes(21), minutes(60))

    rows = await poll_rows(repo)
    assert [row.key for row in rows] == [
        "dtekpoll:2026-10-20T11:10:00+00:00",
        "dtekpoll:2026-10-20T11:21:00+00:00",
    ]
    assert [row.payload["window_end"] for row in rows] == [
        at(minutes(20)).isoformat(),
        at(minutes(60)).isoformat(),
    ]


async def test_the_repeated_hour_of_2026_10_25_gets_its_own_row(repo: Repo, dtek: FakeDtek) -> None:
    start = datetime(2026, 10, 24, 23, 30, tzinfo=UTC).astimezone(KYIV)  # 02:30 summer time
    poller = DtekHousePoller(repo, dtek, start, ref_key=KEY)

    await tick(poller, 0, minutes(180), origin=start)

    rows = await poll_rows(repo)
    assert [row.key for row in rows] == [
        "dtekpoll:2026-10-24T23:30:00+00:00",
        "dtekpoll:2026-10-25T00:00:00+00:00",
        "dtekpoll:2026-10-25T01:00:00+00:00",
    ]
    assert [row.at.isoformat() for row in rows] == [
        "2026-10-25T02:30:00+03:00",
        "2026-10-25T03:00:00+03:00",
        "2026-10-25T03:00:00+02:00",  # the same wall-clock hour, an hour later
    ]


# --- the history rows: outages, coverage, refs ----------------------------------------------

NIGHT = datetime(2026, 10, 20, 23, 40, tzinfo=KYIV)
MARKER_YASNO = "вул. Зqмаркерна"  # a street no real address has, as YASNO spells it
MARKER_DTEK = "вул.  Зqмаркерна"  # DTEK's label of it, with two spaces


async def outage_rows(repo: Repo) -> list[HistoryEvent]:
    return [stored.event for stored in await repo.history_events(HistoryKind.DTEK_OUTAGE)]


async def coverage_rows(repo: Repo) -> list[HistoryEvent]:
    return [stored.event for stored in await repo.history_events(HistoryKind.DTEK_COVERAGE)]


def ref_of(street: str, house_label: str, group: str, key: bytes = KEY) -> str:
    return house_ref(key, TrackedHouse(street, house_key(house_label), group, house_label))


def yasno_day(group: str, *, off: tuple[int, ...] = (), source: str = "yasno") -> ScheduleDay:
    """A schedule of 2026-10-20 with power on but for the `off` slots."""
    slots = tuple(SlotState.OFF if i in off else SlotState.ON for i in range(SLOTS_PER_DAY))
    return ScheduleDay(group, date(2026, 10, 20), DayStatus.SCHEDULE_APPLIES, slots, source)


async def test_an_opened_record_records_one_row_and_the_same_answer_nothing_more(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, PIKHOTNA, "4", "57.1")
    dtek.houses[PIKHOTNA] = {"4": accident("57.1"), "6": house("57.1")}

    await tick(poller, 0, 30)

    (row,) = await outage_rows(repo)
    ref = ref_of(PIKHOTNA, "4", "57.1")
    assert (row.source, row.scope, row.ref, row.at) == (SOURCE, "57.1", ref, at(30))
    assert re.fullmatch(r"[0-9a-f]{16}", row.ref)
    assert row.key == f"dtek:{ref}:2026-10-20T10:46:00+03:00:open"
    assert row.payload == {
        "phase": "open",
        "class": "accident",
        "type": "2",
        "start": "2026-10-20T10:46:00+03:00",
        "end_est": "2026-10-20T18:35:00+03:00",
        "end_prev": None,
        "groups": ["57.1"],
        "plan_at_start": None,  # no YASNO version stored
        "street_houses": 2,
        "street_houses_with_record": 1,
        "dtek_updated_at": "2026-10-20T13:30:00+03:00",
        "sub_type_raw": None,
    }

    await tick(poller, 60, minutes(31))  # two more rounds, the same answer

    assert await outage_rows(repo) == [row]


async def test_the_plan_at_the_start_is_the_groups_yasno_version_seen_before_it(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, PIKHOTNA, "4", "57.1")
    dtek.houses[PIKHOTNA] = {"4": accident("57.1")}  # from 10:46, in slot 21
    morning = datetime(2026, 10, 20, 9, 0, tzinfo=KYIV)
    await repo.record_versions([yasno_day("57.1", off=(21,))], morning)
    await repo.record_versions([yasno_day("37.1")], morning.replace(hour=10))  # another group
    await repo.record_versions([yasno_day("57.1", source="mirror")], morning.replace(hour=10))
    await repo.record_versions([yasno_day("57.1")], morning.replace(hour=10, minute=50))  # later

    await tick(poller, 0, 30)

    (row,) = await outage_rows(repo)
    assert row.payload["plan_at_start"] == "off"


async def test_a_failed_plan_read_still_records_the_outage(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await track(add_address, repo, 1, PIKHOTNA, "4", "57.1")
    dtek.houses[PIKHOTNA] = {"4": accident("57.1")}

    async def broken(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(repo, "schedule_versions", broken)
    await tick(poller, 0, 30)
    monkeypatch.undo()

    (row,) = await outage_rows(repo)  # the tracker moved on, so the row must not be lost
    assert row.payload["plan_at_start"] is None


async def test_a_restart_records_no_second_open_whatever_its_key(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, PIKHOTNA, "4", "57.1")
    dtek.houses[PIKHOTNA] = {"4": accident("57.1")}
    await tick(poller, 0, 30)
    restarted = DtekHousePoller(repo, dtek, at(60), ref_key=KEY)

    await tick(restarted, 60, 90)  # its tracker restores the open record from dtek_status

    assert len(await outage_rows(repo)) == 1
    unkeyed = DtekHousePoller(repo, dtek, at(120), ref_key=b"zq-another-process-key")
    await tick(unkeyed, 120, 150)
    assert len(await outage_rows(repo)) == 1  # nothing opens again, so no row under a new ref


async def test_two_chats_in_one_building_give_one_row(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA, "21А", "11.1")
    await track(add_address, repo, 2, KOTENKA, "21/А", "11.1")
    dtek.houses[KOTENKA] = {"21-А": accident("11.1")}

    await tick(poller, 0, 30)

    (row,) = await outage_rows(repo)
    assert row.ref == ref_of(KOTENKA, "21А", "11.1") == ref_of(KOTENKA, "21/А", "11.1")


async def test_each_transition_of_a_record_records_one_row(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Піхотна 4 as on 2026-10-20 (the lifecycle fixture): the record vanishes at its
    ETA and comes back with a new end; then the end moves, and DTEK drops it hours early."""
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, PIKHOTNA, "4", "37.1")
    others = {"6": house("37.1")}
    answers = [  # Піхотна from each round on (rounds at 0.5, 15.5, 30.5 … min)
        (0, {"4": accident("37.1", end="14:46 20.10.2026"), **others}),
        (45.5, others),  # 14:45:30, 30 s before the ETA: expired
        (60.5, {"4": accident("37.1", end="18:35 20.10.2026"), **others}),  # reopened
        (75.5, {"4": accident("37.1", end="19:00 20.10.2026"), **others}),  # changed
        (90.5, others),  # 15:30:30, hours before the ETA: closed
    ]
    for (first, answer), (last, _) in zip(answers, [*answers[1:], (106, {})], strict=True):
        dtek.houses[PIKHOTNA] = answer
        await tick(poller, minutes(first), minutes(last) - 30)

    rows = await outage_rows(repo)
    ref = ref_of(PIKHOTNA, "4", "37.1")
    start = "2026-10-20T10:46:00+03:00"
    eta, later, latest = (f"2026-10-20T{t}:00+03:00" for t in ("14:46", "18:35", "19:00"))
    assert [
        (row.payload["phase"], row.at, row.payload["end_est"], row.payload["end_prev"])
        for row in rows
    ] == [
        ("open", at(30), eta, None),
        ("expired", at(minutes(45.5)), eta, None),
        ("reopened", at(minutes(60.5)), later, eta),
        ("changed", at(minutes(75.5)), latest, later),
        ("closed", at(minutes(90.5)), latest, None),
    ]
    assert [row.key for row in rows] == [
        f"dtek:{ref}:{start}:open",
        f"dtek:{ref}:{start}:expired:{eta}",
        f"dtek:{ref}:{start}:reopened:{later}",
        f"dtek:{ref}:{start}:changed:{latest}:accident",
        f"dtek:{ref}:{start}:closed",
    ]
    assert {(row.ref, row.scope) for row in rows} == {(ref, "37.1")}
    assert [(r.payload["street_houses"], r.payload["street_houses_with_record"]) for r in rows] == [
        (2, 1),
        (1, 0),
        (2, 1),
        (2, 1),
        (1, 0),
    ]
    assert changes(caplog) == ["open", "expired", "reopened", "changed", "closed"]
    assert all(f"href={ref} " in m for m in messages(caplog) if m.startswith("DTEK house record"))


async def test_one_coverage_row_per_kyiv_day_across_midnight_and_a_restart(
    dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, PIKHOTNA, "4", "37.1")
    await track(add_address, repo, 2, PIKHOTNA, "6", "57.1")
    await track(add_address, repo, 3, MARKER_YASNO)  # DTEK lists no such street
    poller = DtekHousePoller(repo, dtek, NIGHT, ref_key=KEY)

    await tick(poller, 0, minutes(31), origin=NIGHT)  # rounds at 23:40:30, 23:55:30, 00:10:30
    restarted = DtekHousePoller(repo, dtek, at(minutes(40), NIGHT), ref_key=KEY)
    await tick(restarted, minutes(40), minutes(41), origin=NIGHT)  # its first round: 00:20:30

    rows = await coverage_rows(repo)
    assert [(row.key, row.at) for row in rows] == [
        ("dtekcov:2026-10-20", at(30, NIGHT)),
        ("dtekcov:2026-10-21", at(minutes(30.5), NIGHT)),
    ]
    for row in rows:
        assert (row.source, row.scope, row.ref) == (SOURCE, None, None)
        assert row.payload == {
            "houses_by_group": {"37.1": 1, "57.1": 1},
            "houses": 2,
            "streets": 1,
            "unmatched": 1,
        }


async def test_a_round_with_a_failure_records_no_coverage(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA)
    await track(add_address, repo, 2, PIKHOTNA)
    dtek.errors[PIKHOTNA] = DtekBlocked("stub")
    await tick(poller, 0, 60)  # the catalogue, Котенка, then a stub: 1 min of backoff
    del dtek.errors[PIKHOTNA]

    await tick(poller, 90, 150)  # Піхотна, retried at 2 min, ends the round

    assert dtek.calls == [STREETS, KOTENKA, PIKHOTNA, PIKHOTNA]
    assert await coverage_rows(repo) == []

    await tick(poller, 180, minutes(16))  # the next round, from 15:30, has no failure

    (row,) = await coverage_rows(repo)
    assert row.at == at(minutes(16))


async def test_a_round_of_unknown_streets_records_no_coverage(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA)
    await track(add_address, repo, 2, KHRESHCHATYK)
    dtek.errors = {KOTENKA: UnknownStreet(), KHRESHCHATYK: UnknownStreet()}

    await tick(poller, 0, 60)

    assert dtek.calls == [STREETS, KOTENKA, KHRESHCHATYK]
    assert await coverage_rows(repo) == []


async def test_the_history_and_the_logs_hold_no_label_no_id_and_never_the_key(
    tmp_path: Path, add_address: AddAddress, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "zq-ref-key-value-5c1e"
    async with Database(tmp_path / "svitlo.db") as db:
        # Address ids no number in a row or a log line could match by chance.
        await db.conn.execute(
            "UPDATE sqlite_sequence SET seq = ? WHERE name = 'addresses'", (731000500,)
        )
        await db.conn.commit()
        repo = Repo(db)
        tracked = [
            await track(add_address, repo, 731000001, MARKER_YASNO, "77/Zq", "57.1"),
            await track(add_address, repo, 731000002, KOTENKA, "21", "11.1"),
        ]
        dtek = FakeDtek()
        dtek.catalogue = (*CATALOGUE, MARKER_DTEK)
        record = accident("57.1", end="14:20 20.10.2026")  # an ETA ask at 14:22
        dtek.houses[MARKER_DTEK] = {"77-Zq": record, "79": house("57.1")}
        dtek.houses[KOTENKA] = {"21": house("11.1")}
        dtek.errors[KOTENKA] = DtekBlocked("stub")  # the other street: stubs, then answers
        poller = DtekHousePoller(repo, dtek, T0, ref_key=secret.encode())
        caplog.set_level(logging.DEBUG)  # every logger, the DB's included

        await tick(poller, 0, minutes(4))
        del dtek.errors[KOTENKA]
        await tick(poller, minutes(4.5), minutes(61))  # a clean round and the hour's row

    with closing(sqlite3.connect(tmp_path / "svitlo.db")) as conn:
        events = conn.execute("SELECT kind, scope, ref, payload FROM history_events").fetchall()
        stored = repr(
            [
                *conn.execute("SELECT * FROM history_events").fetchall(),
                *conn.execute("SELECT * FROM source_state").fetchall(),
            ]
        )
        statuses = conn.execute("SELECT * FROM dtek_status").fetchall()
    assert {row[0] for row in statuses} == {a.id for a in tracked}  # an id and state only
    kinds = {kind for kind, *_ in events}
    assert {"dtek_outage", "dtek_coverage", "dtek_poll", "source_down", "source_up"} <= kinds
    assert "DTEK house expiry ask: href=" in caplog.text
    allowlists = {
        "dtek_outage": OUTAGE_KEYS,
        "dtek_coverage": COVERAGE_KEYS,
        "dtek_poll": POLL_KEYS,
    }
    for kind, scope, ref, payload in events:
        if kind in allowlists:
            assert set(json.loads(payload)) <= set(allowlists[kind])
        if kind == "dtek_outage":
            assert scope == "57.1"
            assert re.fullmatch(r"[0-9a-f]{16}", ref)
        else:
            assert ref is None
    labels = [MARKER_YASNO, MARKER_DTEK, "Зqмаркерна", KOTENKA, "Котенка", "77/Zq", "77-Zq"]
    labels.append(house_key("77/Zq"))
    ids = [str(a.id) for a in tracked] + [str(a.chat_id) for a in tracked]
    assert all(a.id > 731000500 for a in tracked)
    for value in (*labels, *ids, secret):
        assert value not in stored
        assert value not in without_sql_echo(caplog)
    for value in (*labels, secret):
        assert value not in repr(statuses)
        assert value not in caplog.text
    assert NO_KEY_WARNING not in caplog.text


async def test_without_a_key_one_warning_says_the_refs_change_with_the_process(
    dtek: FakeDtek, repo: Repo, add_address: AddAddress, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    await track(add_address, repo, 1, PIKHOTNA, "4", "57.1")
    dtek.houses[PIKHOTNA] = {"4": accident("57.1")}
    poller = DtekHousePoller(repo, dtek, T0)

    await tick(poller, 0, minutes(31))

    assert messages(caplog, logging.WARNING) == [NO_KEY_WARNING]
    (row,) = await outage_rows(repo)
    assert re.fullmatch(r"[0-9a-f]{16}", row.ref)
    assert row.ref != ref_of(PIKHOTNA, "4", "57.1")  # a random key of this process
    DtekHousePoller(repo, dtek, T0, ref_key=KEY)
    assert messages(caplog, logging.WARNING) == [NO_KEY_WARNING]  # a key: no warning


# --- the log contract ------------------------------------------------------------------------


async def test_the_log_lines(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, PIKHOTNA, "4")
    await track(add_address, repo, 2, PIKHOTNA, "6")
    await track(add_address, repo, 3, "вул. Зqмаркерна")
    marker = house("37.1", start="13:40 20.10.2026", end="17:40 20.10.2026", type_="2")
    unknown = house("37.1", start="13:45 20.10.2026", type_="2", sub_type="Зqнова  категорія")
    dtek.houses[PIKHOTNA] = {"4": {**marker, "sub_type": MARKER}, "6": unknown}

    await tick(poller, 0, minutes(60))  # four rounds, two hot asks after each, the hour

    lines = messages(caplog, logging.INFO)
    href4 = house_ref(KEY, TrackedHouse(PIKHOTNA, house_key("4"), "37.1", "4"))
    href6 = house_ref(KEY, TrackedHouse(PIKHOTNA, house_key("6"), "37.1", "6"))
    assert lines[0] == "DTEK house catalogue: labels=1015"
    assert [line for line in lines if line.startswith("DTEK house map:")] == [
        "DTEK house map: streets=1 houses=2 unmatched=1 ambiguous=0"  # INFO only when new
    ]
    assert (
        lines.count(
            f"DTEK house record open: href={href4} class=emergency_city type=2 "
            "start=2026-10-20T13:40:00+03:00 end_est=2026-10-20T17:40:00+03:00"
        )
        == 1
    )
    assert (
        lines.count(
            f"DTEK house record open: href={href6} class=other type=2 "
            "start=2026-10-20T13:45:00+03:00 end_est=None"
        )
        == 1
    )
    assert (
        lines.count(
            f"DTEK house: emergency marker seen (href={href4} start=2026-10-20T13:40:00+03:00)"
        )
        == 1
    )
    assert lines.count("DTEK house: unknown sub_type 'Зqнова категорія' recorded as other") == 1
    rounds = [line for line in lines if line.startswith("DTEK house round:")]
    assert rounds[0] == (
        "DTEK house round: streets=1 requests=1 stub=0 forbidden=0 houses=2 records=2 took=0s"
    )
    assert len(rounds) == 4
    assert lines[-1] == (
        "DTEK house hour: requests=13 ok=13 stub=0 forbidden=0 bad_request=0 unknown_street=0 "
        "failed=0 rounds=4 updates=1 expiry=0 hot=8 on_demand=0 streets=1 houses=2 unmatched=1 "
        "records=2 ambiguous=0 never_seen=0 group_mismatch=0"
    )
    warnings = [r for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING]
    assert [r.getMessage().startswith("DTEK house: emergency marker") for r in warnings] == [True]


# --- the ask at a record's ETA (owner, 2026-10-22) ------------------------------------------

ETA = "14:20 20.10.2026"  # the record's ETA in most of these tests: its ask is due at 14:22
EXPIRY_ASK = "DTEK house expiry ask:"


def expiry_asks(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [m for m in messages(caplog, logging.INFO) if m.startswith(EXPIRY_ASK)]


async def test_the_street_is_asked_once_at_a_records_eta_past_the_timer(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", end=ETA), "6": house("37.1")}

    calls = await timeline(poller, dtek, 0, minutes(30))

    assert calls == [
        (0, STREETS),
        (0.5, PIKHOTNA),  # the record opens
        (5.5, PIKHOTNA),  # hot: every 5 min while it is open
        (10.5, PIKHOTNA),
        (15.5, PIKHOTNA),  # the round
        (20.5, PIKHOTNA),
        (22, PIKHOTNA),  # ETA + 2 min, though the next round is due at 30:30; once
        (27, PIKHOTNA),
    ]
    ref = ref_of(PIKHOTNA, "4", "37.1")
    assert expiry_asks(caplog) == [
        f"DTEK house expiry ask: href={ref} end_est=2026-10-20T14:20:00+03:00"
    ]


@pytest.mark.parametrize(
    ("eta", "change", "asked"),
    [
        ("14:20 20.10.2026", "expired", (15.5, 20.5, 25.5, 30.5, 35.5, 40.5)),  # still hot
        ("14:40 20.10.2026", "closed", (15.5, 30.5)),  # the rounds only
    ],
)
async def test_a_record_seen_to_expire_or_close_before_its_eta_gets_no_extra_ask(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
    eta: str,
    change: str,
    asked: tuple[float, ...],
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", end=eta), "6": house("37.1")}
    await tick(poller, 0, minutes(11))  # opened at 0:30, hot asks at 5:30 and 10:30
    dtek.houses[PIKHOTNA] = {"6": house("37.1")}  # gone at the 14:15:30 round

    calls = await timeline(poller, dtek, minutes(11.5), minutes(44))

    assert calls == [(minute, PIKHOTNA) for minute in asked]  # nothing at 14:22 or 14:42
    assert changes(caplog) == ["open", change]
    assert expiry_asks(caplog) == []


async def test_a_moved_eta_gets_its_own_ask(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", end=ETA), "6": house("37.1")}
    await tick(poller, 0, minutes(21.5))
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", end="14:50 20.10.2026"), "6": house("37.1")}

    calls = await timeline(poller, dtek, minutes(22), minutes(59))

    assert calls == [
        (22, PIKHOTNA),  # the ask at 14:22 sees the ETA moved to 14:50
        (27, PIKHOTNA),  # hot
        (30.5, PIKHOTNA),  # the round
        (35.5, PIKHOTNA),
        (40.5, PIKHOTNA),
        (45.5, PIKHOTNA),  # the round
        (50.5, PIKHOTNA),
        (52, PIKHOTNA),  # the new ETA's own ask
        (57, PIKHOTNA),
    ]
    assert changes(caplog) == ["open", "changed"]
    assert len(expiry_asks(caplog)) == 2


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("14:25 20.10.2026", "14:20 20.10.2026"),  # an ETA before the start
        ("10:46 20.10.2026", "13:59 20.10.2026"),  # past when first seen, at 14:00:30
    ],
    ids=["not-after-start", "past-at-first-sight"],
)
async def test_a_strange_eta_keeps_to_the_timer(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
    start: str,
    end: str,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", start=start, end=end)}

    calls = await timeline(poller, dtek, 0, minutes(29))

    # The round and the hot asks of an open record; nothing at 14:22.
    asked = (0.5, 5.5, 10.5, 15.5, 20.5, 25.5)
    assert calls == [(0, STREETS), *((minute, PIKHOTNA) for minute in asked)]
    assert expiry_asks(caplog) == []


async def test_an_eta_more_than_72_hours_ahead_keeps_to_the_timer(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, PIKHOTNA, "4")
    record = accident("37.1", start="13:40 20.10.2026", end="14:00 24.10.2026")
    dtek.houses[PIKHOTNA] = {"4": record}
    await tick(poller, 0, 30)  # first seen at 14:00:30, 4 days before its ETA
    eta = minutes(4 * 24 * 60)  # 14:00 on 2026-10-24

    calls = await timeline(poller, dtek, eta + minutes(1), eta + minutes(4))

    assert [call for _, call in calls] == [STREETS, PIKHOTNA]  # a round; nothing at 14:02


@pytest.mark.parametrize(
    ("resume", "expected"),
    [(82, [PIKHOTNA, KOTENKA, PIKHOTNA]), (83, [KOTENKA, PIKHOTNA])],
    ids=["due-60-min-ago", "due-61-min-ago"],
)
async def test_an_ask_due_more_than_an_hour_ago_is_left_to_the_round(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    resume: int,
    expected: list[str],
) -> None:
    """The job does not run after 14:01 (a stuck loop, say); the ask was due at 14:22."""
    await track(add_address, repo, 1, KOTENKA)
    await track(add_address, repo, 2, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", end=ETA)}
    await tick(poller, 0, 60)  # the catalogue, Котенка, then Піхотна: the record opens

    calls = await timeline(poller, dtek, minutes(resume), minutes(resume) + 60)

    assert [call for _, call in calls] == expected


@pytest.mark.parametrize(
    ("start", "asked"),
    [
        ("10:46 20.10.2026", (21.5, 22, 27)),  # the round, the ask at 14:22, then hot
        ("14:25 20.10.2026", (21.5, 26.5)),  # an ETA before its start: strange, no ask
    ],
    ids=["eta-ask", "strange-eta"],
)
async def test_after_a_restart_a_restored_record_keeps_its_eta_ask_rule(
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
    start: str,
    asked: tuple[float, ...],
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", start=start, end=ETA)}
    await tick(DtekHousePoller(repo, dtek, T0, ref_key=KEY), 0, 30)  # first seen at 14:00:30
    restarted = DtekHousePoller(repo, dtek, at(minutes(21)), ref_key=KEY)

    calls = await timeline(restarted, dtek, minutes(21), minutes(30))

    assert calls == [(21, STREETS), *((minute, PIKHOTNA) for minute in asked)]
    assert changes(caplog) == ["open"]  # the restored record opens nothing


async def test_two_records_due_on_one_street_take_one_request(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, PIKHOTNA, "4")
    await track(add_address, repo, 2, PIKHOTNA, "6")
    dtek.houses[PIKHOTNA] = {
        "4": accident("37.1", end=ETA),
        "6": accident("37.1", start="11:00 20.10.2026", end=ETA),
    }

    calls = await timeline(poller, dtek, 0, minutes(29))

    asked = (0.5, 5.5, 10.5, 15.5, 20.5, 22, 27)  # one ask at 14:22 for both records
    assert calls == [(0, STREETS), *((minute, PIKHOTNA) for minute in asked)]
    eta = "2026-10-20T14:20:00+03:00"
    assert sorted(expiry_asks(caplog)) == sorted(
        f"DTEK house expiry ask: href={ref_of(PIKHOTNA, label, '37.1')} end_est={eta}"
        for label in ("4", "6")
    )


async def test_a_street_queued_in_the_round_is_asked_once_at_its_eta(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    for chat_id, street in enumerate((KOTENKA, PIKHOTNA, KHRESHCHATYK), 1):
        await track(add_address, repo, chat_id, street)
    dtek.houses[KHRESHCHATYK] = {"1": accident("37.1", end="14:14 20.10.2026")}

    calls = await timeline(poller, dtek, 0, minutes(20))

    assert calls == [
        (0, STREETS),
        (0.5, KOTENKA),
        (1, PIKHOTNA),
        (1.5, KHRESHCHATYK),  # the record opens
        (6.5, KHRESHCHATYK),  # hot
        (11.5, KHRESHCHATYK),
        (15.5, KOTENKA),
        (16, KHRESHCHATYK),  # due at 14:16 while queued: asked first, as the round's call
        (16.5, PIKHOTNA),  # and not again
    ]
    rounds = [m for m in messages(caplog, logging.INFO) if m.startswith("DTEK house round:")]
    assert [m.split(" took=")[0] for m in rounds] == [
        "DTEK house round: streets=3 requests=3 stub=0 forbidden=0 houses=3 records=1"
    ] * 2


async def test_no_extra_ask_while_dtek_is_failing(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failure streak retries only the failed call; the ask follows once it ends, while
    it was due at most 60 min ago."""
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, KOTENKA)
    await track(add_address, repo, 2, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", end=ETA)}
    await tick(poller, 0, 60)  # the record opens
    dtek.errors[KOTENKA] = DtekBlocked("stub")

    failing = await timeline(poller, dtek, minutes(15.5), minutes(25))

    assert failing == [
        (15.5, KOTENKA),  # a stub: 1 min of backoff
        (16.5, KOTENKA),  # 2 min
        (18.5, KOTENKA),  # 4 min: nothing at 14:22
        (22.5, KOTENKA),  # the retry is Котенка's, not an ETA ask
    ]
    assert expiry_asks(caplog) == []
    del dtek.errors[KOTENKA]

    resumed = await timeline(poller, dtek, minutes(25.5), minutes(31))

    assert resumed == [(30.5, KOTENKA), (31, PIKHOTNA)]  # then the ask, as the round's call
    assert len(expiry_asks(caplog)) == 1


async def test_no_extra_ask_once_polling_stopped(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA)
    await track(add_address, repo, 2, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", end=ETA)}
    await tick(poller, 0, 60)
    dtek.errors[KOTENKA] = DtekBlocked("forbidden")

    calls = await timeline(poller, dtek, minutes(15.5), minutes(40))

    assert calls == [(15.5, KOTENKA)]
    assert poller.stopped


async def test_the_hour_counts_the_eta_asks_among_the_requests(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", end=ETA)}

    await tick(poller, 0, minutes(60))

    (row,) = await poll_rows(repo)
    # The catalogue, rounds at 0:30, 15:30, 30:30 and 45:30, the ask at 22:00, and 8 hot
    # asks: 5:30, 10:30, 20:30, 27:00, 35:30, 40:30, 50:30 and 55:30.
    payload = row.payload
    assert (payload["expiry"], payload["hot"], payload["requests"], payload["rounds"]) == (
        1,
        8,
        14,
        4,
    )
    (hour,) = [m for m in messages(caplog, logging.INFO) if m.startswith("DTEK house hour:")]
    assert hour.startswith("DTEK house hour: requests=14 ok=14 ")
    assert " rounds=4 updates=1 expiry=1 hot=8 on_demand=0 streets=1 " in hour


async def test_the_eta_ask_counts_real_time_across_the_dst_change(
    dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    """ETA 03:59 summer time on 2026-10-25 (00:59 UTC): the ask is due at 01:01 UTC, which
    the wall clock reads as 03:01 winter time, 71 min after the start at 02:50."""
    start = datetime(2026, 10, 24, 23, 50, tzinfo=UTC).astimezone(KYIV)
    await track(add_address, repo, 1, PIKHOTNA, "4")
    record = accident("37.1", start="02:00 25.10.2026", end="03:59 25.10.2026")
    dtek.houses[PIKHOTNA] = {"4": record}
    poller = DtekHousePoller(repo, dtek, start, ref_key=KEY)

    calls = await timeline(poller, dtek, 0, minutes(74), origin=start)

    rounds = (0.5, 15.5, 30.5, 45.5, 60.5)
    hot = [minute + later for minute in rounds for later in (5, 10)]  # 5:30, 10:30 … 70:30
    asked = sorted((*rounds, *hot, 71))
    assert calls == [(0, STREETS), *((minute, PIKHOTNA) for minute in asked)]


# --- v9: the stored status of each address ------------------------------------------


def kyiv(text: str) -> datetime:
    """A DTEK wall-clock time ("HH:MM DD.MM.YYYY") as an aware Kyiv datetime."""
    parsed = parse_dtek_time(text)
    assert parsed is not None
    return parsed


async def stored(repo: Repo) -> dict[int, DtekStatus]:
    return await repo.all_dtek_statuses()


ACCIDENT_RECORD = DtekRecord(
    kyiv("10:46 20.10.2026"), kyiv("18:35 20.10.2026"), "2", OutageClass.ACCIDENT
)


async def test_each_answer_stores_the_status_of_every_address_on_its_street(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    shared = [
        await track(add_address, repo, 1, PIKHOTNA, "4"),
        await track(add_address, repo, 2, PIKHOTNA, "4"),  # the same building
    ]
    absent = await track(add_address, repo, 3, PIKHOTNA, "8")
    ambiguous = await track(add_address, repo, 4, EMBANKMENT, "26/Ж")
    cek = await track(add_address, repo, 5, KOTENKA, "1")
    unmatched = await track(add_address, repo, 6, MARKER_YASNO)  # DTEK lists no such street
    dtek.houses[PIKHOTNA] = {"4": accident("37.1"), "6": house("37.1")}
    dtek.houses[EMBANKMENT] = {"26 Ж": house("37.1"), "26-Ж": house("37.1"), "26Ж": house("45.1")}
    dtek.houses[KOTENKA] = {"1": {**house("37.1"), "cek": "1"}}

    await tick(poller, 0, 90)  # the catalogue, then Котенка, Піхотна and Дніпровська

    rows = await stored(repo)
    assert set(rows) == {a.id for a in (*shared, absent, ambiguous, cek, unmatched)}
    opened = HouseState(
        Phase.OPEN, ACCIDENT_RECORD, ("37.1",), first_seen=at(60), last_seen=at(60), stamp=OLD
    )
    for address in shared:
        assert rows[address.id] == DtekStatus(
            address.id, DtekMatch.OK, at(60), opened, at(60), kyiv(OLD)
        )
    assert rows[absent.id] == DtekStatus(
        absent.id, DtekMatch.NO_HOUSE, at(60), HouseState(), at(60), kyiv(OLD)
    )
    assert rows[ambiguous.id] == DtekStatus(
        ambiguous.id, DtekMatch.AMBIGUOUS, at(90), HouseState(), at(90), kyiv(OLD)
    )
    assert rows[cek.id] == DtekStatus(
        cek.id, DtekMatch.NOT_WATCHED, at(30), HouseState(), at(30), kyiv(OLD)
    )
    # Written when the map is built; never checked, so no time of a check.
    assert rows[unmatched.id] == DtekStatus(unmatched.id, DtekMatch.NO_STREET, at(30))


@pytest.mark.parametrize(
    "value",
    [
        pytest.param({**accident("37.1"), "start_date": "скоро"}, id="unparsed"),
        pytest.param(accident("37.1", start="10:46 01.10.2026"), id="stale"),
        pytest.param("<html>", id="unreadable"),
    ],
)
async def test_a_record_the_tracker_cannot_use_is_stored_without_a_fresh_check(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress, value: object
) -> None:
    address = await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": value, "6": house("37.1")}

    await tick(poller, 0, 30)

    # DTEK may hold a record there that the bot cannot read: never a fresh "no record".
    row = (await stored(repo))[address.id]
    assert row.match is DtekMatch.OK
    assert row.checked_at is None


async def test_an_answer_with_empty_data_stores_nothing(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1"), "6": house("37.1")}
    await tick(poller, 0, 30)
    before = await stored(repo)
    dtek.houses[PIKHOTNA] = {}  # PHP's empty array: it says nothing, so nothing is fresh

    await tick(poller, 60, minutes(16))

    assert await stored(repo) == before


async def test_a_restart_restores_an_open_record_and_opens_nothing_again(
    dtek: FakeDtek, repo: Repo, add_address: AddAddress, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1"), "6": house("37.1")}  # ETA 18:35
    first = DtekHousePoller(repo, dtek, T0, ref_key=KEY)
    await tick(first, 0, 30)
    assert [change.transition.change for change in first.drain_changes()] == [Change.OPEN]
    # Even another ref key opens nothing: the record is held, not first seen.
    restarted = DtekHousePoller(repo, dtek, at(minutes(10)), ref_key=b"zq-another-process-key")

    calls = await timeline(restarted, dtek, minutes(10), minutes(11))

    assert [call for _, call in calls] == [STREETS, PIKHOTNA]  # its first round
    assert restarted.drain_changes() == []
    assert changes(caplog) == ["open"]
    assert len(await outage_rows(repo)) == 1
    (row,) = (await stored(repo)).values()
    assert (row.state.phase, row.state.first_seen) == (Phase.OPEN, at(30))
    assert row.checked_at == at(minutes(10.5))
    assert "DTEK house restored: houses=1 records=1" in messages(caplog, logging.INFO)


@pytest.mark.parametrize(
    ("eta", "change", "phase"),
    [
        ("18:35 20.10.2026", Change.CLOSED, Phase.CLOSED),  # gone hours before its ETA
        ("14:20 20.10.2026", Change.EXPIRED, Phase.EXPIRED_UNCLEAR),  # gone near its ETA
    ],
)
async def test_a_record_gone_while_the_bot_was_down_ends_after_the_restart(
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    eta: str,
    change: Change,
    phase: Phase,
) -> None:
    address = await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", end=eta), "6": house("37.1")}
    await tick(DtekHousePoller(repo, dtek, T0, ref_key=KEY), 0, 30)
    dtek.houses[PIKHOTNA] = {"6": house("37.1")}
    restarted = DtekHousePoller(repo, dtek, at(minutes(15)), ref_key=KEY)

    await tick(restarted, minutes(15), minutes(15.5))  # its first round at 14:15:30

    (found,) = restarted.drain_changes()
    assert (found.transition.change, found.replaced) == (change, False)
    assert found.address_ids == (address.id,)
    assert (await stored(repo))[address.id].state.phase is phase
    assert [row.payload["phase"] for row in await outage_rows(repo)] == ["open", change.value]


async def test_only_a_matched_row_seeds_the_tracker_after_a_restart(
    dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    address = await track(add_address, repo, 1, PIKHOTNA, "4")
    held = HouseState(Phase.OPEN, ACCIDENT_RECORD, ("37.1",), first_seen=at(-60))
    await repo.save_dtek_statuses([DtekStatus(address.id, DtekMatch.AMBIGUOUS, T0, held, T0)])
    dtek.houses[PIKHOTNA] = {"4": accident("37.1")}
    poller = DtekHousePoller(repo, dtek, T0, ref_key=KEY)

    await tick(poller, 0, 30)

    assert [change.transition.change for change in poller.drain_changes()] == [Change.OPEN]


async def test_a_row_from_before_an_address_moved_never_seeds_its_new_house(
    dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    """Release gate S3: an address moved while the bot was down, its row still that of the
    house it left (written before its new location was resolved). The new house starts
    unknown, so an answer without a record there tells nothing."""
    mover = await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1")}  # ETA 18:35: a vanish would close it
    await tick(DtekHousePoller(repo, dtek, T0, ref_key=KEY), 0, 30)
    assert (await stored(repo))[mover.id].state.phase is Phase.OPEN
    location = Location(KHRESHCHATYK, "1", None, "37.1", None, at(minutes(5)))
    assert await repo.update_location(1, mover.id, location) is not None
    dtek.houses[KHRESHCHATYK] = {"1": house("37.1")}
    restarted = DtekHousePoller(repo, dtek, at(minutes(10)), ref_key=KEY)

    calls = await timeline(restarted, dtek, minutes(10), minutes(10.5))

    assert [call for _, call in calls] == [STREETS, KHRESHCHATYK]  # its first round
    assert restarted.drain_changes() == []
    row = (await stored(repo))[mover.id]
    assert (row.state, row.checked_at) == (HouseState(), at(minutes(10.5)))


# --- v9: every 5 min while a street has an open record ---------------------------


def test_hot_streets_are_asked_every_5_minutes() -> None:
    assert DTEK_HOT_EVERY == timedelta(minutes=5)


async def test_a_street_with_an_open_record_is_asked_every_5_minutes_until_it_closes(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA)
    await track(add_address, repo, 2, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1"), "6": house("37.1")}  # ETA 18:35

    open_calls = await timeline(poller, dtek, 0, minutes(31))

    assert open_calls == [
        (0, STREETS),
        (0.5, KOTENKA),
        (1, PIKHOTNA),  # the record opens
        (6, PIKHOTNA),
        (11, PIKHOTNA),
        (15.5, KOTENKA),  # the round
        (16, PIKHOTNA),  # due anyway, as the round's call
        (21, PIKHOTNA),
        (26, PIKHOTNA),
        (30.5, KOTENKA),
        (31, PIKHOTNA),
    ]
    dtek.houses[PIKHOTNA] = {"6": house("37.1")}  # DTEK drops it hours before its ETA

    closing_calls = await timeline(poller, dtek, minutes(31.5), minutes(46))

    assert closing_calls == [(36, PIKHOTNA), (45.5, KOTENKA), (46, PIKHOTNA)]  # cold again
    assert [c.transition.change for c in poller.drain_changes()] == [Change.OPEN, Change.CLOSED]
    await poller.flush(at(minutes(46)))
    (row,) = await poll_rows(repo)
    assert (row.payload["hot"], row.payload["requests"]) == (5, 14)


async def test_an_expired_record_keeps_its_street_hot(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", end="14:05 20.10.2026")}
    await tick(poller, 0, 30)
    dtek.houses[PIKHOTNA] = {"6": house("37.1")}  # gone at its ETA: expired, may come back

    calls = await timeline(poller, dtek, 60, minutes(15))

    # The hot ask at 14:05:30 sees it expire (so no ask at its ETA); it stays hot.
    assert calls == [(5.5, PIKHOTNA), (10.5, PIKHOTNA)]
    assert [c.transition.change for c in poller.drain_changes()] == [Change.OPEN, Change.EXPIRED]


async def test_hot_asks_keep_to_the_backoff_and_stop_with_the_poll(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1")}  # ETA 18:35
    await tick(poller, 0, 30)
    dtek.errors[PIKHOTNA] = DtekBlocked("stub")

    failing = await timeline(poller, dtek, 60, minutes(16))

    # A failure streak retries only the failed call; the hot ask had none, the round does.
    assert failing == [(5.5, PIKHOTNA), (15.5, PIKHOTNA)]
    dtek.errors[PIKHOTNA] = DtekBlocked("forbidden")

    stopped = await timeline(poller, dtek, minutes(16.5), minutes(40))

    assert stopped == [(17.5, PIKHOTNA)]  # after 2 min of backoff; then nothing at all
    assert poller.stopped


async def test_a_hot_street_dtek_calls_unknown_is_skipped(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1")}
    await tick(poller, 0, 30)
    dtek.errors[PIKHOTNA] = UnknownStreet()

    calls = await timeline(poller, dtek, 60, minutes(20))

    assert calls == [(5.5, PIKHOTNA)]  # then skipped until the next catalogue


# --- v9: on-demand checks -----------------------------------------------------------


def test_an_on_demand_check_asks_streets_answered_over_5_minutes_ago_3_at_most() -> None:
    assert (DTEK_FRESH_FOR, DTEK_CHECK_STREETS) == (timedelta(minutes=5), 3)


async def test_an_on_demand_check_asks_only_streets_not_answered_for_5_minutes(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    kotenka = await track(add_address, repo, 1, KOTENKA)
    pikhotna = await track(add_address, repo, 2, PIKHOTNA)
    khreshchatyk = await track(add_address, repo, 3, KHRESHCHATYK)
    for street in (KOTENKA, PIKHOTNA, KHRESHCHATYK):
        dtek.houses[street] = {"1": house("37.1")}
    await tick(poller, 0, 90)  # the round: Котенка 0:30, Піхотна 1:00, Хрещатик 1:30
    ids = [kotenka.id, pikhotna.id, khreshchatyk.id]
    before = len(dtek.calls)

    await poller.check_now(ids, at(minutes(4)))

    assert dtek.calls[before:] == []  # every street answered within 5 min

    await poller.check_now(ids, at(minutes(6)))

    assert dtek.calls[before:] == [KOTENKA, PIKHOTNA]  # 5:30 and 5:00 old; Хрещатик 4:30
    rows = await stored(repo)
    assert [rows[a.id].checked_at for a in (kotenka, pikhotna, khreshchatyk)] == [
        at(minutes(6)),
        at(minutes(6)),
        at(90),
    ]
    await poller.flush(at(minutes(7)))
    (row,) = await poll_rows(repo)
    assert (row.payload["on_demand"], row.payload["requests"], row.payload["hot"]) == (2, 6, 0)


async def test_an_on_demand_check_asks_at_most_3_streets_in_the_order_given(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    streets = (PIKHOTNA, KOTENKA, POGREBSKYI, KHRESHCHATYK)
    addresses = [await track(add_address, repo, n, s) for n, s in enumerate(streets, 1)]
    await tick(poller, 0, 0)  # the catalogue only: no map yet

    await poller.check_now([a.id for a in addresses], at(10))

    assert dtek.calls == [STREETS, PIKHOTNA, KOTENKA, POGREBSKYI]


async def test_an_on_demand_check_maps_an_address_added_since_the_last_round(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    await track(add_address, repo, 1, KOTENKA)
    await tick(poller, 0, 30)
    added = await track(add_address, repo, 2, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1")}

    await poller.check_now([added.id], at(minutes(2)))

    assert dtek.calls == [STREETS, KOTENKA, PIKHOTNA]
    row = (await stored(repo))[added.id]
    assert (row.match, row.state.phase, row.checked_at) == (
        DtekMatch.OK,
        Phase.OPEN,
        at(minutes(2)),
    )
    assert [c.transition.change for c in poller.drain_changes()] == [Change.OPEN]


async def test_an_on_demand_check_skips_unmatched_and_unknown_streets(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    unknown = await track(add_address, repo, 1, KOTENKA)
    unmatched = await track(add_address, repo, 2, MARKER_YASNO)
    dtek.errors[KOTENKA] = UnknownStreet()
    await tick(poller, 0, 30)

    await poller.check_now([unknown.id, unmatched.id], at(minutes(10)))

    assert dtek.calls == [STREETS, KOTENKA]


async def test_an_on_demand_check_keeps_to_the_backoff_and_the_stop(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    kotenka = await track(add_address, repo, 1, KOTENKA)
    dtek.errors[KOTENKA] = DtekBlocked("stub")
    await tick(poller, 0, 30)  # the catalogue, then a stub: 1 min of backoff
    del dtek.errors[KOTENKA]

    await poller.check_now([kotenka.id], at(60))  # 30 s into the backoff

    assert dtek.calls == [STREETS, KOTENKA]
    dtek.errors[KOTENKA] = DtekBlocked("forbidden")

    await poller.check_now([kotenka.id], at(90))  # the backoff is over

    assert dtek.calls == [STREETS, KOTENKA, KOTENKA]
    assert poller.stopped
    del dtek.errors[KOTENKA]

    await poller.check_now([kotenka.id], at(minutes(10)))

    assert dtek.calls == [STREETS, KOTENKA, KOTENKA]


async def test_an_on_demand_check_never_raises(
    poller: DtekHousePoller,
    dtek: FakeDtek,
    repo: Repo,
    add_address: AddAddress,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    kotenka = await track(add_address, repo, 1, KOTENKA)
    await tick(poller, 0, 30)

    async def broken(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(repo, "get_source_state", broken)

    await poller.check_now([kotenka.id], at(minutes(10)))

    assert "DTEK house check failed: OperationalError" in messages(caplog, logging.WARNING)
    monkeypatch.undo()
    dtek.errors[KOTENKA] = SourceError("HTTP 503 from https://www.dtek-kem.com.ua/ua/ajax")

    await poller.check_now([kotenka.id], at(minutes(11)))  # a failed ask, like any other

    state = await repo.get_source_state(SOURCE)
    assert (state.consecutive_failures, state.last_error) == (
        1,
        "HTTP 503 from https://www.dtek-kem.com.ua/ua/ajax",
    )
    await poller.flush(at(minutes(12)))
    (row,) = await poll_rows(repo)
    assert (row.payload["on_demand"], row.payload["failed"]) == (1, 1)


async def test_a_caller_that_stops_waiting_does_not_cancel_the_check(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    address = await track(add_address, repo, 1, PIKHOTNA, "4")
    await tick(poller, 0, 0)  # the catalogue
    dtek.houses[PIKHOTNA] = {"4": accident("37.1")}
    answered = asyncio.Event()
    get_houses = dtek.get_houses

    async def slow(street: str) -> StreetHouses:
        await answered.wait()
        return await get_houses(street)

    dtek.get_houses = slow  # type: ignore[method-assign]

    with pytest.raises(TimeoutError):  # the handler's timeout: it answers from stored rows
        await asyncio.wait_for(poller.check_now([address.id], at(30)), timeout=0.01)
    answered.set()
    await poller.poll(at(60))  # waits for the check, which holds the lock until it ends

    row = (await stored(repo))[address.id]
    assert (row.state.phase, row.state.first_seen) == (Phase.OPEN, at(30))  # seen by the check
    (change,) = poller.drain_changes()
    assert (change.transition.change, change.transition.at) == (Change.OPEN, at(30))


class FakeClock:
    """A fake monotonic clock for the real client; `sleep` advances it and yields."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.now += delay
        await asyncio.sleep(0)


async def test_an_on_demand_check_and_the_poll_take_turns_and_keep_dteks_gap(
    repo: Repo, add_address: AddAddress
) -> None:
    pogrebskyi = await track(add_address, repo, 1, POGREBSKYI, "62", "1.1")
    kotenka = await track(add_address, repo, 2, KOTENKA, "21", "11.1")
    clock, site, times = FakeClock(), Site(), []

    def timed(request: httpx.Request) -> httpx.Response:
        times.append(clock.now)
        return site(request)

    async with make_client(transport=httpx.MockTransport(timed)) as http:
        client = DtekHouseClient(
            http, sleep=clock.sleep, monotonic=clock.monotonic, jitter=lambda: 0.0
        )
        poller = DtekHousePoller(repo, client, T0, ref_key=KEY)
        await poller.poll(T0)  # a bootstrap and the catalogue

        await asyncio.gather(
            poller.check_now([pogrebskyi.id, kotenka.id], at(30)), poller.poll(at(30))
        )
        await poller.flush(at(60))

    streets = [form(r)["data[0][value]"][0] for r in site.requests if "data[0][value]" in form(r)]
    # The run took the lock first and asked the round's first street; the check waited,
    # found that street fresh and asked the other as the round's call: nothing twice.
    assert streets == [POGREBSKYI, KOTENKA]
    assert len(times) == 4  # a bootstrap, the catalogue and the two streets
    assert all(gap >= MIN_GAP_S for gap in (b - a for a, b in pairwise(times)))
    (row,) = await poll_rows(repo)
    payload = row.payload
    assert (payload["requests"], payload["ok"], payload["on_demand"], payload["rounds"]) == (
        4,
        3,
        1,
        1,
    )


# --- v9: the change queue -------------------------------------------------------------


async def test_each_change_is_queued_once_with_the_addresses_of_its_house(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    first = await track(add_address, repo, 1, PIKHOTNA, "4А")
    second = await track(add_address, repo, 2, PIKHOTNA, "4/А")  # the same building
    dtek.houses[PIKHOTNA] = {"4-А": accident("37.1")}

    await tick(poller, 0, minutes(10))  # opened at 0:30; the hot asks see the same record

    (change,) = poller.drain_changes()
    assert change.address_ids == (first.id, second.id)
    assert (change.transition.change, change.transition.at) == (Change.OPEN, at(30))
    assert change.transition.record == ACCIDENT_RECORD
    assert not change.replaced
    assert poller.drain_changes() == []


T23 = datetime(2026, 10, 23, 10, 50, tzinfo=KYIV)
ETA_1451 = "14:51 23.10.2026"


def emergency(end: str) -> dict[str, Any]:
    """The emergency record that replaced the accident at a real house on 2026-10-23."""
    return house("37.1", start="11:36 23.10.2026", end=end, type_="2", sub_type=MARKER)


async def test_a_record_replaced_in_one_answer_queues_a_closed_and_open_pair(
    dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    """2026-10-23 at a real house: the 10:47 accident was gone and an emergency record
    stood in its place in one answer at 11:36; that record's ETA then moved 15:47 → 19:35."""
    address = await track(add_address, repo, 1, PIKHOTNA, "4")
    poller = DtekHousePoller(repo, dtek, T23, ref_key=KEY)
    dtek.houses[PIKHOTNA] = {"4": accident("37.1", start="10:47 23.10.2026", end=ETA_1451)}
    await tick(poller, 0, minutes(46), origin=T23)  # opened at 10:50:30, hot until 11:36

    (first,) = poller.drain_changes()
    assert (first.transition.change, first.replaced) == (Change.OPEN, False)
    assert first.before == HouseState()  # the house held nothing before
    dtek.houses[PIKHOTNA] = {"4": emergency("15:47 23.10.2026")}

    await tick(poller, minutes(46.5), minutes(52), origin=T23)  # the hot ask at 11:40:30

    closed, opened = poller.drain_changes()
    assert (closed.transition.change, closed.replaced) == (Change.CLOSED, True)
    assert (opened.transition.change, opened.replaced) == (Change.OPEN, True)
    assert closed.transition.record.outage_class is OutageClass.ACCIDENT
    assert opened.transition.record.outage_class is OutageClass.EMERGENCY_CITY
    assert closed.address_ids == opened.address_ids == (address.id,)
    assert closed.transition.at == opened.transition.at == at(minutes(50.5), T23)
    # Both halves carry what the house held before the answer: the open accident.
    assert closed.before == opened.before
    assert closed.before.phase is Phase.OPEN
    assert closed.before.record == closed.transition.record
    dtek.houses[PIKHOTNA] = {"4": emergency("19:35 23.10.2026")}

    await tick(poller, minutes(52.5), minutes(58), origin=T23)

    (moved,) = poller.drain_changes()
    assert (moved.transition.change, moved.replaced) == (Change.CHANGED, False)
    assert moved.transition.end_prev == kyiv("15:47 23.10.2026")
    assert moved.transition.record.end_est == kyiv("19:35 23.10.2026")
    assert moved.before.record == opened.transition.record  # the class before the change
    row = (await stored(repo))[address.id]
    assert row.state.record is not None
    assert (row.state.record.outage_class, row.state.record.end_est) == (
        OutageClass.EMERGENCY_CITY,
        kyiv("19:35 23.10.2026"),
    )


# --- v9: whether the admin's stale alert may wait for an answer ------------------------


async def test_the_poll_is_watching_only_while_it_has_a_street_to_ask(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    assert not poller.watching  # no map yet
    await track(add_address, repo, 1, MARKER_YASNO)  # DTEK lists no such street

    await tick(poller, 0, 30)  # the catalogue, then a round with nothing to ask

    assert dtek.calls == [STREETS]
    assert not poller.watching
    await track(add_address, repo, 2, KOTENKA)
    dtek.errors[KOTENKA] = UnknownStreet()

    await tick(poller, minutes(15), minutes(16))  # the next round maps it and asks it

    assert dtek.calls == [STREETS, KOTENKA]
    assert not poller.watching  # DTEK does not know it: skipped until the next catalogue
    await track(add_address, repo, 3, KHRESHCHATYK)

    await tick(poller, minutes(30), minutes(31))

    assert dtek.calls == [STREETS, KOTENKA, KHRESHCHATYK]
    assert poller.watching


# --- v9: an address moved to another house --------------------------------------------


async def test_a_moved_address_follows_its_new_house_and_its_status_is_reset(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    mover = await track(add_address, repo, 1, PIKHOTNA, "4")
    await track(add_address, repo, 2, KOTENKA)
    dtek.houses[PIKHOTNA] = {"4": accident("37.1")}
    await tick(poller, 0, 60)  # Котенка at 0:30, Піхотна at 1:00: the record opens
    assert (await stored(repo))[mover.id].state.phase is Phase.OPEN
    location = Location(KHRESHCHATYK, "1", None, "37.1", None, at(minutes(2)))
    assert await repo.update_location(1, mover.id, location) is not None
    dtek.houses[KHRESHCHATYK] = {"1": house("37.1")}

    await tick(poller, minutes(2.5), minutes(2.5))  # the next run sees the new resolved_at

    assert (await stored(repo))[mover.id] == DtekStatus(
        mover.id, DtekMatch.OK, at(minutes(2.5))
    )  # nothing known of the new house yet
    calls = await timeline(poller, dtek, minutes(3), minutes(16))
    assert calls == [(15.5, KOTENKA), (16, KHRESHCHATYK)]  # Піхотна is no longer asked
    row = (await stored(repo))[mover.id]
    assert (row.state, row.checked_at) == (HouseState(), at(minutes(16)))
    assert [c.transition.change for c in poller.drain_changes()] == [Change.OPEN]


async def test_a_group_recheck_that_keeps_the_house_keeps_its_status(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    address = await track(add_address, repo, 1, PIKHOTNA, "4")
    dtek.houses[PIKHOTNA] = {"4": accident("37.1")}
    await tick(poller, 0, 30)
    before = await stored(repo)

    assert await repo.update_group(address.id, "37.1", at(minutes(2)))  # the 6-hourly re-check
    await tick(poller, minutes(2.5), minutes(2.5))

    assert await stored(repo) == before


async def test_an_on_demand_check_follows_a_moved_address(
    poller: DtekHousePoller, dtek: FakeDtek, repo: Repo, add_address: AddAddress
) -> None:
    mover = await track(add_address, repo, 1, KOTENKA)
    await tick(poller, 0, 30)
    location = Location(PIKHOTNA, "4", None, "37.1", None, at(60))
    assert await repo.update_location(1, mover.id, location) is not None
    dtek.houses[PIKHOTNA] = {"4": accident("37.1")}

    await poller.check_now([mover.id], at(90))

    assert dtek.calls == [STREETS, KOTENKA, PIKHOTNA]
    row = (await stored(repo))[mover.id]
    assert (row.state.phase, row.checked_at) == (Phase.OPEN, at(90))
