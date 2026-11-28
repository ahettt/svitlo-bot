"""The DTEK per-house poll (v8; shown to users since v9): the state and logic
behind `Engine.poll_dtek_house` and the on-demand check handlers call (`check_now`).

The poller is the only writer of ``dtek_status``: after every answered street it stores the
status of every address on it (how its house matched, the house's record state, when DTEK
answered and DTEK's stamp), and at every map build a row for each address whose street
DTEK does not list. Readers (the light check, the pin, the notifier) use the repo. It also
writes logs, ``source_state("dtek_house")`` and history rows, and queues each record change
with its address ids (`DtekChange`, `drain_changes`) for the notifier; it never calls the
notifier or the bot itself.

What DTEK is asked, and how often:
- only the DTEK streets of saved addresses whose street matched, by DTEK's byte-exact
  label: never a house number, never an HTML page;
- at most one client call per run of the 30 s job (`DTEK_TICK`), plus a bootstrap inside
  the client, which keeps 5-7 s between requests and gives up after 10 s, so a run ends
  within its tick;
- a full round of every tracked street, one per run, every 15 min (`DTEK_ROUND_EVERY`).
  The address map is rebuilt at each round, so a new address joins and a deleted one
  leaves within 15 min, with no hook in the handlers;
- between rounds a sentinel asks one street (in rotation) every 150 s while DTEK's last
  ``updateTimestamp`` is 10-20 min old, at most `sentinel_cap` times per cycle (the time
  between two round builds). A new stamp it sees queues the other streets at once;
- at an open record's ETA (``end_est``) plus `DTEK_EXPIRY_GRACE`, its street once, past
  the round's timer (owner, 2026-10-22), so a closure or an extension shows sooner and a
  stuck timer cannot delay it. A moved ETA gets its own ask. Nothing extra for a record
  seen to expire or close first, while DTEK is failing (a failure streak retries only the
  failed call) or for a strange ETA: not after the record's start, past or more than
  `DTEK_EXPIRY_HORIZON` ahead when first seen, or due more than `DTEK_EXPIRY_LATE` ago.
  The round sees those. A street still queued in the round is asked as the round's call,
  so it is not asked twice;
- a street with a tracked house whose record is open or expired, again once
  `DTEK_HOT_EVERY` (5 min) has passed since its last ask, to catch ETA moves quickly
  (owner, 2026-10-24); not while DTEK is failing, and not when it is next in the round;
- on demand (`check_now`, a user's light check), each street of the given addresses that
  DTEK has not answered for `DTEK_FRESH_FOR`, at most `DTEK_CHECK_STREETS` per check;
- the street catalogue once a day (`DTEK_CATALOG_TTL`); a failed or implausible refresh
  keeps the previous catalogue;
- after failures 1, 2, 4 … 60 min of backoff (`dtek_house_backoff`), gated on the
  persisted ``source_state`` like the YASNO poll, so it survives restarts. A 403 or an
  hCaptcha page stops every request until the process restarts, as DTEK then refuses the
  bot outright; a restart probes once more.

Every call goes through one shared client (5-7 s apart) and one poller lock, which a run
of the job and an on-demand check both take, so their calls and counters never interleave.
An on-demand check respects the stop, the backoff and skipped streets, maps an address
added or moved since the last map build first, never raises, and is not cancelled by a
caller that stops waiting. While it runs, the job's next run waits for the lock.

No data never means «power on» and never closes or expires a record: a stub, a block, a
failed or unknown street, or an answer with empty ``data`` gives the record tracker
nothing. An ambiguous house is never observed. A street DTEK does not know is skipped until the next
catalogue; a round in which every street (2 or more) is unknown is a source failure and
refetches the catalogue, so a changed DTEK form cannot look healthy.

Privacy: log lines carry counts, enum words and times only, never a street or house label,
an address or chat id, a cookie or the CSRF token. Error texts stored in ``source_state``
come from the client, which never names a street. ``dtek_status`` rows hold an address id
and state, never a label.

History (`svitlo.engine.dtek_history`): one ``dtek_outage`` row per transition of a
tracked house's record, named by its keyed ref (``HISTORY_REF_KEY``; without one a random
key per process, with a WARNING) and carrying the YASNO plan at the record's start; one
``dtek_coverage`` row per Kyiv day, from its first round without a failure.

The working state is in memory and mirrored in ``dtek_status``: the first map build after
a start seeds each tracked house from a stored row whose house matched and that was written
after its address's location was resolved (`HouseBook.restore`), so a record still open
opens nothing again, and one gone meanwhile expires or closes. A start queues a full
round. An address moved to another house (its ``resolved_at`` changed) is followed at the
next run or check: the map is rebuilt and its row reset. The change
queue is memory only (`Engine.deliver_dtek_changes` drains it, and keeps a change whose notice
failed to send for a while). The counters of each UTC hour go into the history as a ``dtek_poll``
row (`DtekPollStats`); `Engine.shutdown` writes the partial window.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from svitlo.bot.services import YASNO_SOURCE
from svitlo.emergency.dtek_house import (
    MAX_SUB_TYPE_CHARS,
    NO_RECORD,
    Change,
    DtekRecord,
    HouseBook,
    HouseRead,
    HouseState,
    OutageClass,
    Phase,
    Skip,
    Transition,
    parse_dtek_time,
    read_house,
    street_counts,
)
from svitlo.engine.dtek_history import SOURCE, coverage_event, house_ref, outage_event, plan_at
from svitlo.geo.dtek_address import (
    AddressMap,
    DtekStreetCatalog,
    HouseMatch,
    StreetMatch,
    TrackedHouse,
    build_address_map,
    resolve_house,
)
from svitlo.sources.dtek import DtekBlocked, StreetHouses, UnknownStreet
from svitlo.sources.http import SourceError
from svitlo.storage.repo import Address, DtekMatch, DtekStatus, HistoryEvent, HistoryKind, Repo
from svitlo.timeutil import KYIV, elapsed

log = logging.getLogger(__name__)

DTEK_TICK = timedelta(seconds=30)  # no trigger jitter: the client jitters its gap
DTEK_ROUND_EVERY = timedelta(minutes=15)  # DTEK's own page refreshes every 15 min
DTEK_SENTINEL_EVERY = timedelta(seconds=150)
DTEK_SENTINEL_FROM = timedelta(minutes=10)  # after DTEK's last stamp
DTEK_SENTINEL_UNTIL = timedelta(minutes=20)
DTEK_SENTINEL_MAX = 4  # calls per cycle, whatever the number of streets
DTEK_CATALOG_TTL = timedelta(hours=24)
DTEK_MIN_BACKOFF = timedelta(minutes=1)
DTEK_MAX_BACKOFF = timedelta(minutes=60)  # while blocked, about one request an hour
DTEK_EXPIRY_GRACE = timedelta(minutes=2)  # after an ETA: DTEK needs a moment to close it
DTEK_EXPIRY_HORIZON = timedelta(hours=72)  # an ETA farther ahead when first seen is strange
DTEK_EXPIRY_LATE = timedelta(minutes=60)  # an ask due longer ago is left to the round
DTEK_HOT_EVERY = timedelta(minutes=5)  # a street with an open or expired record
DTEK_FRESH_FOR = timedelta(minutes=5)  # an on-demand check asks a street answered longer ago
DTEK_CHECK_STREETS = 3  # streets one on-demand check may ask

_HELD = frozenset({Phase.OPEN, Phase.EXPIRED_UNCLEAR})
_DISCARDED = frozenset({Skip.CEK, Skip.VOLUNTARILY, Skip.STALE})
_UNREADABLE = frozenset({Skip.UNREADABLE, Skip.UNPARSED})
_NOT_WATCHED = frozenset({Skip.CEK, Skip.VOLUNTARILY})
# A house value DTEK may hold a record in that the tracker cannot use: stored with no fresh
# check, so a reader never takes it for a fresh "no record".
_UNUSABLE = frozenset({Skip.UNREADABLE, Skip.UNPARSED, Skip.STALE})
_SIGHTED = frozenset({Change.OPEN, Change.CHANGED, Change.REOPENED})
_REPLACEMENT = frozenset({Change.CLOSED, Change.OPEN})
_EPOCH = datetime.min.replace(tzinfo=UTC)

type DtekCheck = Callable[[Collection[int]], Awaitable[None]]
"""The on-demand check handlers get (``dtek_check``): ask DTEK now about the streets of
those address ids, then read ``dtek_status``. It never raises."""


def dtek_house_backoff(failures: int) -> timedelta:
    """How long to wait after `failures` consecutive DTEK failures: 1, 2, 4 … ≤ 60 min."""
    if failures <= 0:
        return timedelta(0)
    return min(DTEK_MIN_BACKOFF * 2 ** (failures - 1), DTEK_MAX_BACKOFF)


def sentinel_cap(streets: int) -> int:
    """Sentinel calls allowed per cycle for `streets` tracked streets: a quarter of them,
    at least 1 and at most 4."""
    return min(DTEK_SENTINEL_MAX, max(1, streets // 4))


def _due(last: datetime | None, now: datetime, interval: timedelta, tick: timedelta) -> bool:
    """Whether `interval` has passed since `last`, rounded to the nearest tick (as
    `svitlo.engine.jobs._due`; that module imports this one)."""
    return last is None or elapsed(last, now) + tick / 2 >= interval


def _iso(moment: datetime | None) -> str | None:
    return moment.astimezone(KYIV).isoformat() if moment is not None else None


def _held_eta(state: HouseState | None) -> datetime | None:
    """The ETA of the record a house's state holds, in UTC; None without one."""
    if state is None or state.record is None or state.record.end_est is None:
        return None
    return state.record.end_est.astimezone(UTC)


def _strange_eta(record: DtekRecord, seen: datetime) -> bool:
    """Whether `record`'s ETA, first seen at `seen`, gets no ask of its own (the round's
    timer only): not after the record's start, not after `seen`, or more than
    `DTEK_EXPIRY_HORIZON` after it."""
    if record.end_est is None:
        return True
    ahead = elapsed(seen, record.end_est)
    return elapsed(record.start, record.end_est) <= timedelta(0) or not (
        timedelta(0) < ahead <= DTEK_EXPIRY_HORIZON
    )


def _match(label: str | None, read: HouseRead) -> DtekMatch:
    """How a tracked house that is not ambiguous matched an answer: absent (no `label`),
    a house DTEK keeps no status for (cek, voluntarily), or found."""
    if label is None:
        return DtekMatch.NO_HOUSE
    if read.skip in _NOT_WATCHED:
        return DtekMatch.NOT_WATCHED
    return DtekMatch.OK


class DtekHouseApi(Protocol):
    """The part of `svitlo.sources.dtek.DtekHouseClient` the poll uses."""

    @property
    def requests(self) -> int: ...

    @property
    def bootstraps(self) -> int: ...

    async def get_streets(self) -> tuple[str, ...]: ...

    async def get_houses(self, street: str) -> StreetHouses: ...


class Outcome(StrEnum):
    """What one client call ended in; each has its counter in the ``dtek_poll`` row."""

    OK = "ok"  # a good getStreets or getHomeNum answer
    STUB = "stub"  # an Imperva stub, another non-JSON page, a redirect, a failed bootstrap
    BAD_REQUEST = "bad_request"  # a 400 despite a token: the next call bootstraps again
    FORBIDDEN = "forbidden"  # a 403 or an hCaptcha page: polling stops until restart
    UNKNOWN_STREET = "unknown_street"  # DTEK does not know the label: not a failure
    FAILED = "failed"  # a transport error, a 5xx, a malformed or implausible answer


BLOCK_OUTCOMES = {
    "stub": Outcome.STUB,
    "not_json": Outcome.STUB,
    "redirect": Outcome.STUB,
    "bootstrap": Outcome.STUB,
    "csrf": Outcome.BAD_REQUEST,
    "forbidden": Outcome.FORBIDDEN,
    "captcha": Outcome.FORBIDDEN,
}
"""The outcome of each `DtekBlocked.reason`."""
_ANSWERED = frozenset({Outcome.OK, Outcome.UNKNOWN_STREET})  # calls that are no failure


@dataclass(frozen=True, slots=True)
class DtekChange:
    """A change of a tracked house's record, for the notifier (`drain_changes`).

    `address_ids` are the addresses behind the house, in address order. `replaced` marks
    both halves of a record replaced in one answer: the held record's CLOSED and the new
    record's OPEN, queued in that order. `before` is the house's state before the answer,
    so a change of the record's class can be told from its previous class.
    """

    address_ids: tuple[int, ...]
    transition: Transition
    replaced: bool = False
    before: HouseState = field(default_factory=HouseState)


def _utc_hour(moment: datetime) -> datetime:
    """The start of `moment`'s hour in UTC; Kyiv offsets are whole hours, so it is also a
    Kyiv hour mark."""
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


@dataclass(slots=True)
class DtekPollStats:
    """The poll's counters over one window, written as a ``dtek_poll`` row.

    The first window starts with the job; after a flush the next one starts at the top
    of the current hour. Windows are UTC hours, compared in UTC, never on the wall
    clock: 03:00-03:59 of 2026-10-25 is two windows.
    """

    start: datetime
    requests: int = 0
    bootstraps: int = 0
    outcomes: dict[Outcome, int] = field(default_factory=lambda: dict.fromkeys(Outcome, 0))
    sentinel: int = 0
    expiry: int = 0  # asks at a record's ETA, past the round's timer
    hot: int = 0  # asks of a street with an open or expired record, past the round's timer
    on_demand: int = 0  # asks of an on-demand check
    updates: int = 0
    rounds: int = 0
    discarded: int = 0
    unreadable: int = 0
    backoff_max: timedelta = timedelta(0)

    def count(self, outcome: Outcome) -> None:
        self.outcomes[outcome] += 1

    def due(self, now: datetime) -> bool:
        """Whether the window start and `now` fall in different UTC hours."""
        return _utc_hour(self.start) != _utc_hour(now)

    def event(
        self,
        now: datetime,
        *,
        streets: int,
        houses: int,
        unmatched: int,
        records: int,
        ambiguous_houses: int,
        never_seen: int,
        group_mismatch: int,
        streets_skipped: int,
    ) -> HistoryEvent:
        """The window's row, ending at `now`, with the gauges given (`dtek_history`)."""
        payload = {
            "window_end": _iso(now),
            "requests": self.requests,
            "bootstraps": self.bootstraps,
            **{outcome.value: count for outcome, count in self.outcomes.items()},
            "sentinel": self.sentinel,
            "expiry": self.expiry,
            "hot": self.hot,
            "on_demand": self.on_demand,
            "updates": self.updates,
            "rounds": self.rounds,
            "streets": streets,
            "houses": houses,
            "unmatched": unmatched,
            "records": records,
            "discarded": self.discarded,
            "unreadable": self.unreadable,
            "ambiguous_houses": ambiguous_houses,
            "never_seen": never_seen,
            "group_mismatch": group_mismatch,
            "streets_skipped": streets_skipped,
            "backoff_max_s": int(self.backoff_max.total_seconds()),
        }
        key = f"dtekpoll:{self.start.astimezone(UTC).isoformat()}"
        return HistoryEvent(HistoryKind.DTEK_POLL, self.start, SOURCE, payload=payload, key=key)

    def reset(self, now: datetime) -> None:
        """Start the next window: at the top of `now`'s hour when this one began before
        it (an hourly flush), otherwise at `now` (a flush within the hour, at shutdown),
        so no two windows share a start or a key."""
        hour = _utc_hour(now)
        start = hour if self.start.astimezone(UTC) < hour else now
        fresh = DtekPollStats(start.astimezone(KYIV))
        for item in fields(self):
            setattr(self, item.name, getattr(fresh, item.name))


@dataclass(slots=True)
class _Round:
    """The full round under way, for its log line and the all-unknown guard."""

    started: datetime
    streets: int
    requests_before: int  # the client's counter when it began
    polled: int = 0  # streets answered, known or not
    unknown: list[str] = field(default_factory=list)
    stub: int = 0
    forbidden: int = 0
    failures: int = 0  # calls that failed (an unknown street is no failure)


@dataclass(frozen=True, slots=True)
class _Look:
    """A tracked house's last lookup, and whether any answer has found it."""

    ambiguous: bool = False
    mismatch: bool = False
    found: bool = False


class DtekHousePoller:
    """The DTEK per-house poll: one shared client, a tracker mirrored in ``dtek_status``,
    a change queue and hourly counters.

    `poll` is one run of the job, `check_now` an on-demand check, `drain_changes` hands the
    queued record changes over, and `flush` writes the current window (at shutdown).
    `ref_key` (``HISTORY_REF_KEY``) names the houses in the history; without it a random
    key of this process does, so the refs change on every restart.
    """

    def __init__(
        self,
        repo: Repo,
        client: DtekHouseApi,
        started_at: datetime,
        *,
        ref_key: bytes | None = None,
    ) -> None:
        self._repo = repo
        self._client = client
        if ref_key is None:
            log.warning("HISTORY_REF_KEY is not set: DTEK house refs change on every restart")
            ref_key = secrets.token_bytes(32)
        self._ref_key = ref_key  # never logged, never stored
        self._stats = DtekPollStats(started_at)
        self._catalog: DtekStreetCatalog | None = None
        self._catalog_at: datetime | None = None
        self._refetch = False  # every street of a round was unknown: refetch the catalogue
        self._map: AddressMap | None = None  # from the last round build
        self._map_counts: tuple[int, int, int, int] | None = None  # as last logged at INFO
        self._book: HouseBook[TrackedHouse] = HouseBook()
        self._looks: dict[TrackedHouse, _Look] = {}
        self._stamp: str | None = None  # DTEK's last updateTimestamp seen, raw
        self._queue: deque[str] = deque()  # streets left in the round under way
        self._queued_at: datetime | None = None  # the last round build
        self._round: _Round | None = None
        self._rotation = 0  # the sentinel's next street
        self._sentinel_at: datetime | None = None
        self._sentinel_calls = 0  # in this cycle
        self._skipped: set[str] = set()  # streets DTEK called unknown, until the next catalogue
        self._markers: set[tuple[TrackedHouse, datetime]] = set()  # emergency marker logged
        # (house, ETA in UTC) already asked at, or strange: no ask at that ETA.
        self._eta_done: set[tuple[TrackedHouse, datetime]] = set()
        self._sub_types: set[str] = set()  # unknown sub_type values logged
        self._failures = 0  # consecutive failures, as the run read them from source_state
        self._stopped = False  # a 403 or a captcha: no request until the process restarts
        self._lock = asyncio.Lock()  # one run or on-demand check at a time
        self._asked_at: dict[str, datetime] = {}  # each tracked street's last ask
        self._answered_at: dict[str, datetime] = {}  # and its last good answer
        self._resolved: dict[int, datetime] = {}  # resolved_at (UTC) at the last map build
        self._restored = False  # the tracker was seeded from dtek_status
        self._changes: list[DtekChange] = []  # for the notifier, until drained
        self._checks: set[asyncio.Task[None]] = set()  # on-demand checks under way

    @property
    def stopped(self) -> bool:
        """Whether a 403 or an hCaptcha page stopped every request until restart."""
        return self._stopped

    @property
    def watching(self) -> bool:
        """Whether the last map has a street to ask (one DTEK did not call unknown): a
        healthy poll then gets an answer within minutes. Without one only the daily
        catalogue is asked."""
        return bool(self._streets())

    async def poll(self, now: datetime) -> None:
        """One run of the job (at most one client call), then the hourly row when its
        window is over, whatever path the run took."""
        async with self._lock:
            await self._run(now)
            if self._stats.due(now):
                await self.flush(now)

    async def check_now(self, address_ids: Iterable[int], now: datetime) -> None:
        """Ask DTEK now about the streets of `address_ids`, so their ``dtek_status`` rows
        are fresh: each street DTEK has not answered for `DTEK_FRESH_FOR`, in the order of
        the addresses, at most `DTEK_CHECK_STREETS` of them.

        It waits for a run of the job under way, respects the stop, the backoff and skipped
        streets, maps an address added or moved since the last map build first, and stops
        at the first failed call. It never raises: failures are counted and logged like
        those of any call. A caller that stops waiting (its timeout) does not cancel it: the
        check finishes on its own, so an answer is never half taken (the tracker moved on,
        its row or change lost) and the next reader finds it stored.
        """
        task = asyncio.create_task(self._checked(list(dict.fromkeys(address_ids)), now))
        self._checks.add(task)  # a reference until it ends, so it is never collected
        task.add_done_callback(self._checks.discard)
        await asyncio.shield(task)

    async def _checked(self, ids: list[int], now: datetime) -> None:
        async with self._lock:
            try:
                await self._check(ids, now)
            except Exception as exc:  # the caller falls back to the stored rows
                log.warning("DTEK house check failed: %s", type(exc).__name__)

    def drain_changes(self) -> list[DtekChange]:
        """The record changes queued since the last call, in order; the queue is cleared."""
        changes, self._changes = self._changes, []
        return changes

    async def flush(self, now: datetime) -> None:
        """Record the current window as a ``dtek_poll`` row (best-effort), log it and
        start the next one."""
        gauges = self._gauges()
        await self._repo.record_events([self._stats.event(now, **gauges)], now)
        stats, outcomes = self._stats, self._stats.outcomes
        log.info(
            "DTEK house hour: requests=%d ok=%d stub=%d forbidden=%d bad_request=%d "
            "unknown_street=%d failed=%d rounds=%d updates=%d expiry=%d hot=%d on_demand=%d "
            "streets=%d houses=%d unmatched=%d records=%d ambiguous=%d never_seen=%d "
            "group_mismatch=%d",
            stats.requests,
            outcomes[Outcome.OK],
            outcomes[Outcome.STUB],
            outcomes[Outcome.FORBIDDEN],
            outcomes[Outcome.BAD_REQUEST],
            outcomes[Outcome.UNKNOWN_STREET],
            outcomes[Outcome.FAILED],
            stats.rounds,
            stats.updates,
            stats.expiry,
            stats.hot,
            stats.on_demand,
            gauges["streets"],
            gauges["houses"],
            gauges["unmatched"],
            gauges["records"],
            gauges["ambiguous_houses"],
            gauges["never_seen"],
            gauges["group_mismatch"],
        )
        stats.reset(now)

    # --- one run ---------------------------------------------------------------------

    async def _run(self, now: datetime) -> None:
        await self._follow_locations(now)
        if not await self._open(now):
            return
        due = [] if self._failures else self._etas_due(now)
        hot = None if self._failures or due else self._hot_street(now)
        if due:  # past the round's timer: before the queue, the round and the sentinel
            await self._eta_ask(due, now)
        elif not self._queue and _due(self._queued_at, now, DTEK_ROUND_EVERY, DTEK_TICK):
            await self._start_round(now)  # a due round asks a hot street anyway
        elif hot is not None:
            await self._hot_ask(hot, now)
        elif self._queue:
            await self._next_street(now)
        elif self._sentinel_due(now):
            await self._sentinel(now)

    async def _open(self, now: datetime) -> bool:
        """Whether a call may go now: polling is not stopped and no backoff is in force
        (read from the persisted ``source_state``, so it survives restarts)."""
        if self._stopped:
            return False
        state = await self._repo.get_source_state(SOURCE)
        self._failures = state.consecutive_failures
        if self._failures:
            wait = dtek_house_backoff(self._failures)
            self._note_backoff(wait)
            if not _due(state.last_attempt_at, now, wait, DTEK_TICK):
                return False
        return True

    async def _start_round(self, now: datetime) -> None:
        """Map the saved addresses and queue their streets, after fetching the catalogue
        (as this run's call) when it is missing, a day old or to be refetched."""
        addresses = await self._repo.all_addresses()
        if not addresses:  # nothing to ask, not even the catalogue
            self._set_map(AddressMap({}, {}))
            self._resolved = {}
            self._queued_at = now
            return
        catalog = self._catalog
        if catalog is None or self._refetch or self._catalog_due(now):
            await self._fetch_catalog(now)
            return
        await self._build_map(addresses, catalog, now)
        streets = self._streets()
        self._queue = deque(streets)
        self._queued_at = now
        self._sentinel_calls = 0  # a new cycle
        if streets:
            self._round = _Round(now, len(streets), self._client.requests)
            await self._next_street(now)

    async def _next_street(self, now: datetime) -> Outcome:
        """Ask the round's next street; a failure keeps it first in the queue."""
        street = self._queue[0]
        outcome, _ = await self._ask(street, now)
        if outcome not in _ANSWERED:
            return outcome
        self._queue.popleft()
        if self._round is not None:
            self._round.polled += 1
            if outcome is Outcome.UNKNOWN_STREET:
                self._round.unknown.append(street)
        if not self._queue:
            await self._end_round(now)
        return outcome

    async def _ask_once(self, street: str, now: datetime) -> Outcome:
        """Ask `street` past the round's timer. A street still queued in the round is
        asked as the round's call, so it is not asked twice."""
        if street in self._queue:
            self._queue.remove(street)
            self._queue.appendleft(street)
            return await self._next_street(now)
        outcome, _ = await self._ask(street, now)
        return outcome

    async def _end_round(self, now: datetime) -> None:
        done, self._round = self._round, None
        if done is None:
            return
        self._stats.rounds += 1
        if done.polled >= 2 and len(done.unknown) == done.polled:
            # A changed DTEK form would otherwise look healthy, every street skipped.
            self._skipped.difference_update(done.unknown)
            self._refetch = True
            await self._fail(now, "all streets unknown")
        elif not done.failures:  # its key keeps the first such round of each Kyiv day
            address_map = self._map or AddressMap({}, {})
            await self._repo.record_events([coverage_event(address_map, now)], now)
        gauges = self._gauges()
        log.info(
            "DTEK house round: streets=%d requests=%d stub=%d forbidden=%d houses=%d "
            "records=%d took=%.0fs",
            done.streets,
            self._client.requests - done.requests_before,
            done.stub,
            done.forbidden,
            gauges["houses"],
            gauges["records"],
            elapsed(done.started, now).total_seconds(),
        )

    def _catalog_due(self, now: datetime) -> bool:
        return _due(self._catalog_at, now, DTEK_CATALOG_TTL, DTEK_TICK)

    def _sentinel_due(self, now: datetime) -> bool:
        streets = self._streets()
        if not streets or self._sentinel_calls >= sentinel_cap(len(streets)):
            return False
        if not _due(self._sentinel_at, now, DTEK_SENTINEL_EVERY, DTEK_TICK):
            return False
        stamped = parse_dtek_time(self._stamp)
        if stamped is None:  # unknown: no age to wait for
            return True
        return DTEK_SENTINEL_FROM <= elapsed(stamped, now) <= DTEK_SENTINEL_UNTIL

    async def _sentinel(self, now: datetime) -> None:
        """Ask the next street in rotation; a new stamp queues the other streets."""
        streets = self._streets()
        street = streets[self._rotation % len(streets)]
        self._rotation += 1
        self._sentinel_at = now
        self._sentinel_calls += 1
        self._stats.sentinel += 1
        requests_before = self._client.requests
        outcome, updated = await self._ask(street, now)
        if not updated:
            log.debug("DTEK house sentinel: no update (%s)", outcome)
            return
        log.info("DTEK house update: dtek_updated_at=%s", _iso(parse_dtek_time(self._stamp)))
        others = [other for other in self._streets() if other != street]
        self._queue = deque(others)
        self._queued_at = now
        self._sentinel_calls = 0  # a new cycle
        self._round = _Round(now, len(others) + 1, requests_before, polled=1)
        if not others:
            await self._end_round(now)

    def _etas_due(self, now: datetime) -> list[tuple[TrackedHouse, datetime]]:
        """(house, ETA in UTC) of each open record whose ETA plus `DTEK_EXPIRY_GRACE` has
        come and which is still to be asked at it; one due more than `DTEK_EXPIRY_LATE` ago
        is left to the round, and a skipped street is not asked."""
        due: list[tuple[TrackedHouse, datetime]] = []
        for house, state in self._book.states.items():
            eta = _held_eta(state)
            if state.phase is not Phase.OPEN or eta is None or house.street in self._skipped:
                continue
            if (house, eta) in self._eta_done:
                continue
            late = elapsed(eta, now) - DTEK_EXPIRY_GRACE
            if timedelta(0) <= late <= DTEK_EXPIRY_LATE:
                due.append((house, eta))
        return due

    async def _eta_ask(self, due: list[tuple[TrackedHouse, datetime]], now: datetime) -> None:
        """Ask the street of the earliest due ETA once, for every record due on it. A street
        still queued in the round is asked as the round's call, so it is not asked twice."""
        street = min(due, key=lambda key: key[1])[0].street
        for house, eta in due:
            if house.street == street:
                self._eta_done.add((house, eta))
                ref = house_ref(self._ref_key, house)
                log.info("DTEK house expiry ask: href=%s end_est=%s", ref, _iso(eta))
        self._stats.expiry += 1
        await self._ask_once(street, now)

    def _hot_street(self, now: datetime) -> str | None:
        """The street to ask for its open or expired records: of the tracked streets with
        such a record and not skipped, those last asked `DTEK_HOT_EVERY` ago or never, the
        one asked longest ago. The round's next street is left to the round."""
        states = self._book.states
        hot = {
            house.street
            for house in self._houses()
            if (state := states.get(house)) is not None and state.phase in _HELD
        }
        hot -= self._skipped
        if self._queue:
            hot.discard(self._queue[0])
        due = [s for s in hot if _due(self._asked_at.get(s), now, DTEK_HOT_EVERY, DTEK_TICK)]
        if not due:
            return None
        return min(
            due, key=lambda street: (self._asked_at.get(street, _EPOCH).astimezone(UTC), street)
        )

    async def _hot_ask(self, street: str, now: datetime) -> None:
        self._stats.hot += 1
        await self._ask_once(street, now)

    # --- on demand -------------------------------------------------------------------

    async def _check(self, ids: list[int], now: datetime) -> None:
        await self._follow_locations(now, ids)
        if not await self._open(now):
            return
        houses = self._house_of()
        streets: dict[str, None] = {}  # in the order of the addresses, each once
        for address_id in ids:
            house = houses.get(address_id)
            if house is None or house.street in self._skipped:
                continue  # its street matched no DTEK label, or DTEK does not know it
            answered = self._answered_at.get(house.street)
            if answered is None or elapsed(answered, now) >= DTEK_FRESH_FOR:
                streets.setdefault(house.street)
        for street in list(streets)[:DTEK_CHECK_STREETS]:
            self._stats.on_demand += 1
            if await self._ask_once(street, now) not in _ANSWERED:
                return  # a backoff or a stop is in force now

    # --- the address map -------------------------------------------------------------

    async def _follow_locations(self, now: datetime, wanted: Collection[int] = ()) -> None:
        """Rebuild the map when an address of the last build moved (its ``resolved_at``
        changed, e.g. a new location for the same id) or a `wanted` one is not in it yet.
        Needs the catalogue; asks nothing."""
        catalog = self._catalog
        if catalog is None:
            return
        addresses = await self._repo.all_addresses()
        for address in addresses:
            seen = self._resolved.get(address.id)
            moved = seen is not None and seen != address.resolved_at.astimezone(UTC)
            if moved or (seen is None and address.id in wanted):
                await self._build_map(addresses, catalog, now)
                return

    async def _build_map(
        self, addresses: list[Address], catalog: DtekStreetCatalog, now: datetime
    ) -> None:
        """Map `addresses` with `catalog` and store what the map alone tells: a row for
        each address whose street DTEK does not list, and a reset row for each address
        whose house changed with its ``resolved_at`` (a moved address). The first build
        seeds the tracker from the stored rows."""
        before, resolved_before = self._house_of(), self._resolved
        self._set_map(build_address_map(addresses, catalog))
        self._resolved = {address.id: address.resolved_at.astimezone(UTC) for address in addresses}
        moved = {i for i, at in self._resolved.items() if resolved_before.get(i, at) != at}
        if not self._restored:
            await self._restore(now)
        houses = self._house_of()
        states = self._book.states
        rows: list[DtekStatus] = []
        for address in addresses:
            house = houses.get(address.id)
            if house is None:  # left out of the map: its street matched no single label
                street = catalog.match(address.street_label).status
                match = (
                    DtekMatch.AMBIGUOUS if street is StreetMatch.AMBIGUOUS else DtekMatch.NO_STREET
                )
                rows.append(DtekStatus(address.id, match, now))
            elif address.id in moved and before.get(address.id) != house:
                # Its row describes the old house; nothing is checked of the new one yet.
                state = states.get(house, HouseState())
                rows.append(DtekStatus(address.id, DtekMatch.OK, now, state))
        await self._store(rows)

    async def _restore(self, now: datetime) -> None:
        """Seed each tracked house the tracker does not hold from the stored row of one of
        its addresses whose house matched (the latest checked), once per process; the
        restored records open nothing (`HouseBook.restore`).

        Only a row written after its address's location was resolved counts: an older one
        may describe a house the address left while the bot was down (another house's
        record would close at once). A group re-check also renews ``resolved_at``, so a row
        from just before one is passed over too: that house starts unknown, which is safe.
        """
        houses = self._houses()
        missing = [house for house in houses if house not in self._book.states]
        try:
            stored = await self._repo.dtek_statuses(i for house in missing for i in houses[house])
        except Exception as exc:  # the next map build tries again
            log.warning("DTEK house: stored statuses not read: %s", type(exc).__name__)
            return
        self._restored = True
        restored = records = 0
        for house in missing:
            rows = [
                row
                for i in houses[house]
                if (row := stored.get(i)) is not None
                and row.match is DtekMatch.OK
                and row.updated_at.astimezone(UTC) >= self._resolved.get(i, _EPOCH)
            ]
            if not rows:
                continue
            row = max(rows, key=lambda row: (row.checked_at or _EPOCH).astimezone(UTC))
            if self._book.restore(house, row.state, now):
                restored += 1
                records += row.state.phase in _HELD
                self._judge_restored(house, row.state)
        if restored:
            log.info("DTEK house restored: houses=%d records=%d", restored, records)

    def _judge_restored(self, house: TrackedHouse, state: HouseState) -> None:
        """Rule out the ask at a restored record's ETA when it was strange when first
        seen, as `_judge_eta` did before the restart."""
        record = state.record
        if state.phase is not Phase.OPEN or record is None or record.end_est is None:
            return
        if state.first_seen is not None and _strange_eta(record, state.first_seen):
            self._eta_done.add((house, record.end_est.astimezone(UTC)))

    # --- client calls ------------------------------------------------------------------

    async def _fetch_catalog(self, now: datetime) -> None:
        before = self._counters()
        try:
            labels = await self._client.get_streets()
        except SourceError as exc:
            await self._failed(exc, before, now)
            if self._catalog is not None and not self._refetch:
                self._catalog_at = now  # keep the previous one for another day
            return
        catalog = DtekStreetCatalog(labels)
        if catalog.plausible:
            self._tally(Outcome.OK, before)
            self._catalog, self._catalog_at, self._refetch = catalog, now, False
            self._skipped.clear()
            await self._succeeded(now)
            log.info("DTEK house catalogue: labels=%d", len(catalog))
            return
        self._tally(Outcome.FAILED, before)  # e.g. a stub parsed as a short list
        if self._catalog is not None:
            self._catalog_at, self._refetch = now, False
            log.info("DTEK house catalogue: labels=%d, kept previous", len(catalog))
            return
        log.info("DTEK house catalogue: labels=%d, implausible", len(catalog))
        await self._fail(now, "implausible street catalogue")  # no map without one

    async def _ask(self, street: str, now: datetime) -> tuple[Outcome, bool]:
        """Ask DTEK for the houses of `street` and take the answer. Returns the outcome
        and whether the answer carried a new DTEK stamp; failures are handled here."""
        before = self._counters()
        self._asked_at[street] = now
        try:
            answer = await self._client.get_houses(street)
        except UnknownStreet:  # before SourceError, which it is
            self._tally(Outcome.UNKNOWN_STREET, before)
            await self._succeeded(now)
            self._skipped.add(street)
            affected = sum(
                len(ids) for house, ids in self._houses().items() if house.street == street
            )
            log.info(
                "DTEK house: unknown street skipped until the next catalogue (addresses=%d)",
                affected,
            )
            return Outcome.UNKNOWN_STREET, False
        except SourceError as exc:
            return await self._failed(exc, before, now), False
        self._tally(Outcome.OK, before)
        self._answered_at[street] = now
        updated = answer.stamp is not None and answer.stamp != self._stamp
        if updated:
            self._stamp = answer.stamp
            self._stats.updates += 1
        await self._observe(street, answer, now)
        await self._succeeded(now)
        return Outcome.OK, updated

    async def _failed(self, exc: SourceError, before: tuple[int, int], now: datetime) -> Outcome:
        """Count and record a failed call; a 403 or a captcha stops the poll."""
        if not isinstance(exc, DtekBlocked):
            self._tally(Outcome.FAILED, before)
            await self._fail(now, str(exc))
            return Outcome.FAILED
        outcome = BLOCK_OUTCOMES[exc.reason]
        self._tally(outcome, before)
        label = outcome.value if outcome.value == exc.reason else f"{outcome}: {exc.reason}"
        if outcome is Outcome.FORBIDDEN:
            self._stopped = True
            await self._record_failure(now, str(exc))
            log.warning(
                "DTEK house blocked (%s; %d in a row; abort criterion: 403/hCaptcha; "
                "polling stopped until restart)",
                label,
                self._failures,
            )
        else:
            wait = await self._record_failure(now, str(exc))
            log.warning(
                "DTEK house blocked (%s; %d in a row; next try in %s)", label, self._failures, wait
            )
        return outcome

    async def _fail(self, now: datetime, error: str) -> None:
        """Record a failure that is not a block, with its WARNING."""
        wait = await self._record_failure(now, error)
        log.warning(
            "DTEK house poll failed (%d in a row; next try in %s): %s", self._failures, wait, error
        )

    async def _record_failure(self, now: datetime, error: str) -> timedelta:
        """Record a source failure: the backoff starts or grows (SOURCE_DOWN on the first).
        Returns the wait before the next try."""
        self._failures += 1
        await self._repo.record_source_failure(SOURCE, now, error)
        wait = dtek_house_backoff(self._failures)
        if not self._stopped:
            self._note_backoff(wait)
        return wait

    async def _succeeded(self, now: datetime) -> None:
        await self._repo.record_source_ok(SOURCE, now)
        self._failures = 0

    def _counters(self) -> tuple[int, int]:
        return self._client.requests, self._client.bootstraps

    def _tally(self, outcome: Outcome, before: tuple[int, int]) -> None:
        """Count one call: its outcome and the requests it took (bootstraps included)."""
        requests, bootstraps = self._counters()
        self._stats.requests += requests - before[0]
        self._stats.bootstraps += bootstraps - before[1]
        self._stats.count(outcome)
        if self._round is not None:
            self._round.stub += outcome is Outcome.STUB
            self._round.forbidden += outcome is Outcome.FORBIDDEN
            self._round.failures += outcome not in (Outcome.OK, Outcome.UNKNOWN_STREET)

    def _note_backoff(self, wait: timedelta) -> None:
        self._stats.backoff_max = max(self._stats.backoff_max, wait)

    # --- the tracker ---------------------------------------------------------------------

    async def _observe(self, street: str, answer: StreetHouses, now: datetime) -> None:
        """Hand the tracker what one good answer says about the street's tracked houses,
        record each transition in the history (best-effort), store the status of every
        address behind those houses, then queue the transitions for the notifier.

        Empty ``data`` says nothing, so nothing is stored either; an ambiguous house is
        never observed (an empty read would expire or close its record); an absent one has
        no record.
        """
        tracked = self._houses()
        houses = [house for house in tracked if house.street == street]
        if not houses or not answer.houses:
            return
        reads = {label: read_house(value, now) for label, value in answer.houses.items()}
        candidates = {label: read.groups for label, read in reads.items()}
        with_record, in_answer = street_counts(reads)
        before = self._book.states  # each house's state before this answer
        events: list[HistoryEvent] = []
        changes: list[DtekChange] = []
        matches: dict[TrackedHouse, DtekMatch] = {}
        blind: set[TrackedHouse] = set()
        for house in houses:
            lookup = resolve_house(house, candidates)
            ambiguous = lookup.status is HouseMatch.AMBIGUOUS
            found = self._looks.get(house, _Look()).found or lookup.label is not None
            self._looks[house] = _Look(ambiguous, lookup.group_mismatch, found)
            if ambiguous:
                matches[house] = DtekMatch.AMBIGUOUS
                continue
            read = NO_RECORD if lookup.label is None else reads[lookup.label]
            matches[house] = _match(lookup.label, read)
            if read.skip in _UNUSABLE:
                blind.add(house)
            self._count_read(read)
            transitions = self._book.observe(house, read, now, answer.stamp)
            replaced = {transition.change for transition in transitions} >= _REPLACEMENT
            for transition in transitions:
                self._judge_eta(house, transition)
                ref = house_ref(self._ref_key, house)
                self._log_transition(house, transition, ref)
                plan = await self._plan_at(house.group_key, transition.record.start)
                event = outage_event(
                    transition,
                    house,
                    ref,
                    street_houses=in_answer,
                    street_houses_with_record=with_record,
                    stamp=answer.stamp,
                    plan_at_start=plan,
                )
                events.append(event)
                pair = replaced and transition.change in _REPLACEMENT
                held = before.get(house, HouseState())
                changes.append(DtekChange(tracked[house], transition, pair, held))
        if events:
            await self._repo.record_events(events, now)
        states = self._book.states
        updated = parse_dtek_time(answer.stamp)
        await self._store(
            DtekStatus(
                i,
                match,
                updated_at=now,
                state=states.get(house, HouseState()),
                checked_at=None if house in blind else now,
                dtek_updated_at=updated,
            )
            for house, match in matches.items()
            for i in tracked[house]
        )
        self._changes.extend(changes)  # after the rows, so a reader sees the new state

    async def _store(self, statuses: Iterable[DtekStatus]) -> None:
        """Store address statuses (best-effort, like the history: the tracker has already
        moved on, and the next answer stores them again). Never logs a label or an id."""
        rows = list(statuses)
        if not rows:
            return
        try:
            await self._repo.save_dtek_statuses(rows)
        except Exception as exc:
            log.warning("DTEK house: statuses not stored: %s", type(exc).__name__)

    async def _plan_at(self, group_key: str, start: datetime) -> str | None:
        """The YASNO plan of `group_key` in force at `start` (`plan_at`); None if unread.

        The tracker has already moved on, so a failed read must not lose the row.
        """
        day = start.astimezone(KYIV).date()
        try:
            versions = await self._repo.schedule_versions(group_key, day, YASNO_SOURCE)
        except Exception as exc:  # best-effort, like the history write that follows
            log.warning("DTEK house: plan at start not read: %s", type(exc).__name__)
            return None
        return plan_at(versions, start)

    def _judge_eta(self, house: TrackedHouse, transition: Transition) -> None:
        """Rule out the ask at a strange ETA when it is first seen: with a new record, or
        when a held record's ETA moved."""
        record = transition.record
        if transition.change not in _SIGHTED or record.end_est is None:
            return
        eta = record.end_est.astimezone(UTC)
        moved = transition.end_prev is None or transition.end_prev.astimezone(UTC) != eta
        if (transition.change is Change.OPEN or moved) and _strange_eta(record, transition.at):
            self._eta_done.add((house, eta))

    def _count_read(self, read: HouseRead) -> None:
        if read.skip in _DISCARDED:
            self._stats.discarded += 1
        elif read.skip in _UNREADABLE:
            self._stats.unreadable += 1

    def _log_transition(self, house: TrackedHouse, transition: Transition, ref: str) -> None:
        """One INFO line per transition, with the house's ref, enum words and times only;
        the emergency marker and an unknown sub_type get their own line, once."""
        record = transition.record
        start = _iso(record.start)
        log.info(
            "DTEK house record %s: href=%s class=%s type=%s start=%s end_est=%s",
            transition.change,
            ref,
            record.outage_class,
            record.type or "-",
            start,
            _iso(record.end_est),
        )
        if transition.change not in _SIGHTED:
            return
        marker = (house, record.start.astimezone(UTC))
        if record.outage_class is OutageClass.EMERGENCY_CITY and marker not in self._markers:
            self._markers.add(marker)
            log.warning("DTEK house: emergency marker seen (href=%s start=%s)", ref, start)
        if record.sub_type_raw is not None and record.sub_type_raw not in self._sub_types:
            self._sub_types.add(record.sub_type_raw)  # DTEK's category text, not user data
            log.info(
                "DTEK house: unknown sub_type %r recorded as other",
                record.sub_type_raw[:MAX_SUB_TYPE_CHARS],
            )

    # --- the map ---------------------------------------------------------------------------

    def _set_map(self, address_map: AddressMap) -> None:
        """Take a new map: houses no longer tracked are forgotten; the summary is logged
        at INFO when its counts change."""
        self._map = address_map
        tracked = address_map.houses
        self._book.forget(tracked)
        self._looks = {house: look for house, look in self._looks.items() if house in tracked}
        self._markers = {marker for marker in self._markers if marker[0] in tracked}
        states = self._book.states  # at most one key per house: its held record's ETA
        self._eta_done = {key for key in self._eta_done if _held_eta(states.get(key[0])) == key[1]}
        streets = set(address_map.streets)
        self._asked_at = {s: t for s, t in self._asked_at.items() if s in streets}
        self._answered_at = {s: t for s, t in self._answered_at.items() if s in streets}
        counts = (
            len(address_map.streets),
            len(tracked),
            address_map.unmatched.get(StreetMatch.UNMATCHED, 0),
            address_map.unmatched.get(StreetMatch.AMBIGUOUS, 0),
        )
        level = logging.DEBUG if counts == self._map_counts else logging.INFO
        self._map_counts = counts
        log.log(level, "DTEK house map: streets=%d houses=%d unmatched=%d ambiguous=%d", *counts)

    def _houses(self) -> Mapping[TrackedHouse, tuple[int, ...]]:
        """Every tracked house, with the ids of the addresses behind it."""
        return self._map.houses if self._map is not None else {}

    def _house_of(self) -> dict[int, TrackedHouse]:
        """The tracked house of each mapped address id."""
        return {i: house for house, ids in self._houses().items() for i in ids}

    def _streets(self) -> list[str]:
        """The tracked streets to ask, sorted: the map's, but for skipped ones."""
        if self._map is None:
            return []
        return [street for street in self._map.streets if street not in self._skipped]

    def _gauges(self) -> dict[str, int]:
        """The gauges of the ``dtek_poll`` row and the round line, over tracked houses."""
        address_map = self._map or AddressMap({}, {})
        states = self._book.states
        looks = [self._looks[house] for house in address_map.houses if house in self._looks]
        records = sum(
            1
            for house in address_map.houses
            if (state := states.get(house)) is not None and state.phase in _HELD
        )
        return {
            "streets": len(address_map.streets),
            "houses": len(address_map.houses),
            "unmatched": sum(address_map.unmatched.values()),
            "records": records,
            "ambiguous_houses": sum(look.ambiguous for look in looks),
            "never_seen": sum(not look.found for look in looks),
            "group_mismatch": sum(look.mismatch for look in looks),
            "streets_skipped": len(self._skipped),
        }
