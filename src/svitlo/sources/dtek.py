"""DTEK KEM per-house outage status (``getHomeNum``): shown to users since v9.

One endpoint, ``POST /ua/ajax`` (form-encoded): the JSON endpoint DTEK's public outage
page itself calls. It is protected by Yii2 CSRF and a web application firewall. A request
without a token gets 400 and the ``_csrf-dtek-kem`` cookie; every method request then sends
the masked ``X-CSRF-Token``, as the page does. Only street labels are sent, never a house
number.

A refusal is recognised from the answer, not from the status alone: the firewall can
answer with a challenge page and HTTP 200. Any refusal clears the cookie jar and is not
retried; the poll job backs off, and ``DTEK_HOUSE_ENABLED=false`` stops every request.

The client interprets nothing: it returns DTEK's raw house values and the raw
``updateTimestamp``. ``svitlo.emergency.dtek_house`` is the only record parser.

Error texts and logs never carry a street, a house, a cookie value or the CSRF token,
because `SourceError` texts reach ``source_state`` and the history.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

import httpx

from svitlo.sources.http import (
    INCAPSULA_MARKER,
    SourceBlocked,
    SourceError,
    ensure_json,
    post,
    raise_for_status,
)

log = logging.getLogger(__name__)

AJAX_URL = "https://www.dtek-kem.com.ua/ua/ajax"
ORIGIN = "https://www.dtek-kem.com.ua"
REFERER = f"{ORIGIN}/ua/shutdowns"  # sent as a header only, never fetched
CSRF_COOKIE = "_csrf-dtek-kem"
MIN_GAP_S = 5.0  # between two requests of the process, bootstraps included
JITTER_S = 2.0  # added to the gap
# One try and 10 s: the worst call (a bootstrap, the gap, the request) is 10 + 7 + 10 =
# 27 s, inside the poll job's 30 s tick. A failed bootstrap raises; the job backs off.
BOOTSTRAP_TRIES = 1
REQUEST_TIMEOUT_S = 10.0
BLOCK_REASONS = ("stub", "not_json", "csrf", "forbidden", "captcha", "redirect", "bootstrap")

_HEADERS = {
    "X-Requested-With": "XMLHttpRequest",
    "Referer": REFERER,
    "Origin": ORIGIN,
    "Accept": "application/json, text/javascript, */*; q=0.01",
}
_BOOTSTRAP_FORM = {"method": "getStreets"}
# The Yii2 token inside the serialized cookie value; printable ASCII, so it masks byte
# for byte.
_RAW32 = re.compile(r's:32:"([!#-~]{32})"')
_CAPTCHA_MARKER = b"hcaptcha"  # searched in the lower-cased body


class DtekBlocked(SourceBlocked):
    """DTEK or Imperva refused the request; `reason` is one of `BLOCK_REASONS`.

    stub: an Imperva challenge page (HTTP 200); not_json: another non-JSON body; csrf: a
    400 to a request with a token; forbidden: a 403; captcha: an hCaptcha page; redirect:
    any 3xx; bootstrap: no CSRF cookie after `BOOTSTRAP_TRIES`.
    """

    def __init__(self, reason: str) -> None:
        if reason not in BLOCK_REASONS:
            raise ValueError(f"unknown DTEK block reason {reason!r}")
        super().__init__(f"DTEK house request blocked ({reason})")
        self.reason = reason


class UnknownStreet(SourceError):
    """DTEK does not know a street label (``{"result": false, "text": "Error"}``).

    It concerns one street, not the source. The text never names the street.
    """

    def __init__(self) -> None:
        super().__init__("DTEK does not know the street label")


@dataclass(frozen=True, slots=True)
class StreetHouses:
    """One raw ``getHomeNum`` answer.

    ``houses`` maps DTEK's house labels to their values exactly as DTEK sent them (a dict,
    a list of dicts or anything else); empty when the street lists no house. ``stamp`` is
    the raw ``updateTimestamp`` string, or None when it is missing or not a string.
    """

    houses: Mapping[str, object]
    stamp: str | None


def _jitter() -> float:
    return random.uniform(0.0, JITTER_S)


class DtekHouseClient:
    """Reads DTEK's street catalogue and the houses of one street.

    - It needs its own `httpx.AsyncClient`: a block clears that client's whole cookie jar.
      The poll job wires a separate one.
    - Every caller shares one instance: the lock and the gap between requests are per
      instance.
    - The User-Agent is the bot's own ``USER_AGENT`` from `make_client`; it does not
      pretend to be a browser.

    `sleep`, `monotonic` and `jitter` are injected for tests. The read-only `requests`
    (every POST, bootstraps included) and `bootstraps` counters only grow.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        jitter: Callable[[], float] = _jitter,
    ) -> None:
        self._client = client
        self._sleep = sleep
        self._monotonic = monotonic
        self._jitter = jitter
        self._lock = asyncio.Lock()
        self._next_at: float | None = None
        self._requests = 0
        self._bootstraps = 0

    @property
    def requests(self) -> int:
        """POSTs sent so far, bootstraps included."""
        return self._requests

    @property
    def bootstraps(self) -> int:
        """Bootstrap POSTs sent so far."""
        return self._bootstraps

    async def get_streets(self) -> tuple[str, ...]:
        """DTEK's street labels, byte-exact and in DTEK's order; non-strings are dropped.

        Raises `SourceError` (`DtekBlocked` for a block) when there is no label.
        """
        payload = await self._call({"method": "getStreets"})
        if payload.get("result") is not True:
            raise SourceError("DTEK getStreets answered without result true")
        streets = payload.get("streets")
        if not isinstance(streets, list):
            raise SourceError(f"DTEK getStreets streets is a {type(streets).__name__}")
        labels = tuple(label for label in streets if isinstance(label, str))
        if not labels:
            raise SourceError("DTEK getStreets listed no street")
        return labels

    async def get_houses(self, street: str) -> StreetHouses:
        """The raw houses of `street`, a DTEK label sent byte-exact.

        The body is jQuery's ``serializeArray`` shape from DTEK's page, with an empty
        ``updateFact`` (no fact or preset in the answer) and never a house number.
        Raises `UnknownStreet` when DTEK does not know the label, `DtekBlocked` for a
        block and `SourceError` for any other failure.
        """
        payload = await self._call(
            {
                "method": "getHomeNum",
                "data[0][name]": "street",
                "data[0][value]": street,
                "data[1][name]": "updateFact",
                "data[1][value]": "",
            }
        )
        result = payload.get("result")
        if result is not True:
            if result is False and payload.get("text") == "Error":
                raise UnknownStreet
            raise SourceError("DTEK getHomeNum answered without result true")
        data = payload.get("data")
        if isinstance(data, list) and not data:
            data = {}  # PHP encodes an empty array as []
        if not isinstance(data, dict):
            raise SourceError(f"DTEK getHomeNum data is a {type(data).__name__}")
        stamp = payload.get("updateTimestamp")
        return StreetHouses(data, stamp if isinstance(stamp, str) else None)

    async def _call(self, form: Mapping[str, str]) -> dict[str, Any]:
        """One method request, after a bootstrap when the jar holds no CSRF cookie: the
        answer's JSON object, checked for blocks."""
        async with self._lock:
            raw32 = self._raw32() or await self._bootstrap()
            resp = await self._post(form, {"X-CSRF-Token": _masked(raw32)})
            self._check_block(resp)
            if resp.status_code == httpx.codes.BAD_REQUEST:
                raise self._blocked("csrf")
            try:
                payload = ensure_json(resp)
            except SourceBlocked as exc:
                stub = INCAPSULA_MARKER in resp.content
                raise self._blocked("stub" if stub else "not_json") from exc
            raise_for_status(resp)
            if not isinstance(payload, dict):
                raise SourceError(f"DTEK payload is a {type(payload).__name__}")
            return payload

    async def _bootstrap(self) -> str:
        """The raw token of a new session: a POST without a token sets the CSRF cookie."""
        for _ in range(BOOTSTRAP_TRIES):
            self._bootstraps += 1
            resp = await self._post(_BOOTSTRAP_FORM, {})
            self._check_block(resp)
            raw32 = self._raw32()
            if raw32 is not None:
                return raw32
        raise self._blocked("bootstrap")

    async def _post(self, form: Mapping[str, str], headers: Mapping[str, str]) -> httpx.Response:
        """One POST, no sooner than the gap after the previous one ends."""
        if self._next_at is not None:
            delay = self._next_at - self._monotonic()
            if delay > 0:
                await self._sleep(delay)
        self._requests += 1
        try:
            return await post(
                self._client,
                AJAX_URL,
                data=form,
                headers={**_HEADERS, **headers},
                follow_redirects=False,  # make_client follows them by default
                timeout=REQUEST_TIMEOUT_S,
            )
        finally:
            self._next_at = self._monotonic() + MIN_GAP_S + self._jitter()

    def _check_block(self, resp: httpx.Response) -> None:
        """Blocks every answer can carry, bootstraps included: a redirect, a captcha page
        (whatever the status) and a 403."""
        if 300 <= resp.status_code < 400:
            raise self._blocked("redirect")
        if _CAPTCHA_MARKER in resp.content.lower():
            raise self._blocked("captcha")
        if resp.status_code == httpx.codes.FORBIDDEN:
            raise self._blocked("forbidden")

    def _blocked(self, reason: str) -> DtekBlocked:
        """Resets the session, so the next call bootstraps again, and returns the error."""
        self._client.cookies.clear()
        log.debug("DTEK house session reset (%s)", reason)
        return DtekBlocked(reason)

    def _raw32(self) -> str | None:
        """The raw token in the jar's CSRF cookie, read anew for every request."""
        for cookie in self._client.cookies.jar:
            if cookie.name == CSRF_COOKIE and cookie.value:
                match = _RAW32.search(unquote(cookie.value))
                if match:
                    return match.group(1)
        return None


def _masked(raw32: str) -> str:
    """Yii2's masked token: base64url(mask + (mask XOR raw)), padding kept (verified live)."""
    raw = raw32.encode("ascii")
    mask = secrets.token_bytes(len(raw))
    return base64.urlsafe_b64encode(
        mask + bytes(m ^ r for m, r in zip(mask, raw, strict=True))
    ).decode()
