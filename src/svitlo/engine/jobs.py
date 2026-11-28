"""Background jobs run by APScheduler's `AsyncIOScheduler` in Kyiv time.

- `poll_yasno` (120 s): the schedule with ``If-None-Match``, exponential backoff on errors.
- `poll_mirror` (5 min tick): a 15 min cross-check, or the data source while YASNO fails;
  every 5 min while an address's group has emergency shutdowns today or tomorrow.
- `poll_tg` (90 s): DTEK channel posts → emergency state and district accident messages;
  schedule and accident posts re-poll YASNO.
- `poll_dtek_house` (30 s, when wired): DTEK's per-house outage records for the streets of
  saved addresses (`DtekHousePoller`): each address's ``dtek_status`` row, logs and
  history; handlers reach its on-demand check through `Engine.dtek_check`.
- `deliver_dtek_changes` (15 s, when wired): the record changes the poll queued, as DTEK
  notices to the addresses of each house (`Notifier.dtek_changes`); a change whose notice
  failed to send for a passing reason, or whose run raised, is handed in again on the next
  runs for up to 10 min, unless newer news of its house comes first.
- `send_reminders` (60 s): reminders before outages and power returns, from stored days,
  per address, each with the user's own minutes.
- `send_digests` (60 s): the scheduled digests, one per address, at the times each user
  chose.
- `midnight_rollover` (00:00:30): every address's pinned message moves to the new day by
  an edit; old deliveries are pruned. Also `reresolve_groups` (6 h, per address) and
  `stale_watch` (5 min), which alerts the admin of a source without an answer.
- `announce_update` (once, 20 s after the start): the one-time «Бот обновился» message,
  which brings the new reply keyboard to users who registered before the release.

A chat may have several addresses; the notifier sends each chat's messages of one fetch
or tick as one batch, its primary address last (`Notifier`).

Every published day is also kept as its group's planned schedule (`planned_days`), which
stays readable while YASNO reports emergency shutdowns with empty slots; the DTEK mirror
fills it for emergency days YASNO never published (`Engine.planned`).

New schedule versions (YASNO and the mirror) and derived events (recognised Kyiv posts as
metadata only, emergencies, starts) are appended to the history after the user-facing work;
those writes are best-effort and never raise (`Repo.record_versions`, `Repo.record_events`).

Jobs gate themselves on the persisted `source_state`, so cadence and backoff survive
restarts, and every job takes an optional `now` for tests.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from asyncio import sleep
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Protocol

import httpx
from aiogram.exceptions import ClientDecodeError, TelegramAPIError, TelegramForbiddenError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from pydantic import SecretStr

from svitlo.bot.pinned import PinnedManager
from svitlo.bot.prefs import due_digest
from svitlo.bot.services import (
    YASNO_SOURCE,
    GroupStatus,
    YasnoApi,
    no_data_day,
    reresolve_group,
)
from svitlo.emergency.classifier import Classification, Kind, Scope, classify
from svitlo.emergency.feed import CHANNEL, FeedUnavailable, Post
from svitlo.emergency.state import (
    EMERGENCY_TTL,
    ActiveEmergency,
    EmergencyEvent,
    EmergencyState,
    EventKind,
)
from svitlo.engine.dtek_poll import (
    DTEK_TICK,
    DtekChange,
    DtekCheck,
    DtekHouseApi,
    DtekHousePoller,
)
from svitlo.engine.notifier import (
    MAX_ERROR_CHARS,
    Notifier,
    Reminder,
    due_reminders,
    reminder_windows,
)
from svitlo.schedule.model import (
    DayStatus,
    ScheduleDay,
    SlotState,
    comparable,
    day_hash,
    from_mirror,
    from_yasno,
    yasno_updated_on,
)
from svitlo.sources.http import SourceError
from svitlo.storage.repo import (
    EmergencyRecord,
    HistoryEvent,
    HistoryKind,
    Recipient,
    Repo,
    SourceState,
    StoredPlannedDay,
    StoredScheduleDay,
)
from svitlo.timeutil import KYIV, elapsed, now_kyiv

log = logging.getLogger(__name__)

MIRROR_SOURCE = "mirror"
TG_SOURCE = "tg"
SOURCES = (YASNO_SOURCE, MIRROR_SOURCE, TG_SOURCE)  # watched: a stale one alerts the admin
# DTEK's per-house status (v8); equal to `dtek_history.SOURCE`, which the
# poll records under. Its stale alert has a rule of its own (`Engine.stale_watch`).
DTEK_HOUSE_SOURCE = "dtek_house"
# Every source the history covers: each start records where each one left off (BOT_START);
# outages show as SOURCE_DOWN/UP events. Air-raid alerts ("alerts") and Ukrenergo's channel
# ("ukrenergo") were collected until 2026-10-24; their old rows stay readable.
HISTORY_SOURCES = (*SOURCES, DTEK_HOUSE_SOURCE)

YASNO_INTERVAL = timedelta(seconds=120)
YASNO_MIN_INTERVAL = timedelta(seconds=60)  # never ask YASNO more often, even when forced
YASNO_MAX_BACKOFF = timedelta(minutes=15)
TG_INTERVAL = timedelta(seconds=90)
# The mirror's cadence while it is the data source or a user's group has an emergency.
MIRROR_TICK = timedelta(minutes=5)
MIRROR_CROSS_CHECK = timedelta(minutes=15)
MIRROR_UPDATE_FORMAT = "%d.%m.%Y %H:%M"  # the mirror's ``fact.update``, Kyiv wall clock
FALLBACK_AFTER = timedelta(minutes=10)  # YASNO failing this long makes the mirror the source
RERESOLVE_INTERVAL = timedelta(hours=6)
RERESOLVE_STAGGER_S = 2.0
STALE_WATCH_INTERVAL = timedelta(minutes=5)
STALE_AFTER = timedelta(minutes=30)
# DTEK's per-house status: a round every 15 min and the hot asks answer well within this.
DTEK_STALE_AFTER = timedelta(hours=1)
DTEK_DELIVER_TICK = timedelta(seconds=15)  # the DTEK notices of the poll's queued changes
DTEK_DELIVER_DELAY = timedelta(seconds=20)  # after the start: before the poll's first change
DTEK_RETRY_FOR = timedelta(minutes=10)  # a change whose notice failed, from its first try
DTEK_LAST_DELIVERY_S = 5.0  # `Engine.shutdown`'s last delivery of the queued changes
REMINDER_TICK = timedelta(seconds=60)
DIGEST_TICK = timedelta(seconds=60)
DELIVERY_RETENTION = timedelta(days=7)  # older delivery marks are pruned at midnight
NEW_ADDRESS_GRACE = timedelta(minutes=2)  # a new address pins its own schedule message
SHUTDOWN_GRACE_S = 10.0
# The v6 release message goes once to the users who registered before ANNOUNCE_BEFORE
# (the end of the deploy day, or the deploy time); later users get the new keyboard with
# /start. Its delivery key names no day, so midnight prunes its marks after a week and a
# restart would send it again: it is sent only for ANNOUNCE_FOR from ANNOUNCE_BEFORE, a
# day short of DELIVERY_RETENTION because the deploy may come up to a day earlier.
# If the deploy slips past its day, move this date and commit before deploying.
ANNOUNCE_BEFORE = datetime(2026, 10, 21, tzinfo=KYIV)
ANNOUNCE_FOR = DELIVERY_RETENTION - timedelta(days=1)
ANNOUNCE_DELAY = timedelta(seconds=20)  # after the start
ANNOUNCE_PAUSE_S = 0.05  # between users: under Telegram's ~30 messages a second

_PUBLISHED = frozenset({DayStatus.SCHEDULE_APPLIES, DayStatus.NO_OUTAGES})
_REPOLL_KINDS = frozenset({Kind.TOMORROW_PUBLISHED, Kind.INTRADAY})


@dataclass(frozen=True, slots=True)
class _Untold:
    """A DTEK record change whose notice has not reached every address yet: when it was
    first handed to the notifier, and how many of those calls failed to send it or raised."""

    change: DtekChange
    since: datetime
    attempts: int = 0


class MirrorApi(Protocol):
    """The part of `svitlo.sources.mirror.MirrorClient` the jobs use."""

    async def fetch(self, now: datetime) -> dict[str, Any]: ...


FetchPosts = Callable[[int | None], Awaitable[list[Post]]]
"""`svitlo.emergency.feed.fetch_posts` with its HTTP client bound."""


def yasno_backoff(failures: int) -> timedelta:
    """How long to wait after `failures` consecutive YASNO failures: 2, 4, 8 … ≤ 15 min."""
    if failures <= 0:
        return timedelta(0)
    return min(YASNO_INTERVAL * 2 ** (failures - 1), YASNO_MAX_BACKOFF)


def _due(last: datetime | None, now: datetime, interval: timedelta, tick: timedelta) -> bool:
    """Whether `interval` has passed since `last`, for a job that runs every `tick`.

    The wait is rounded to the nearest tick, which absorbs scheduler jitter and keeps
    the longest wait within `interval`.
    """
    return last is None or elapsed(last, now) + tick / 2 >= interval


class Engine:
    """The polling jobs and their shared state; `schedule` hands them to APScheduler."""

    def __init__(
        self,
        *,
        repo: Repo,
        yasno: YasnoApi,
        mirror: MirrorApi,
        fetch_posts: FetchPosts,
        pinned: PinnedManager,
        notifier: Notifier,
        clock: Callable[[], datetime] = now_kyiv,
        dtek_house: DtekHouseApi | None = None,
        history_ref_key: SecretStr | None = None,
    ) -> None:
        self._repo = repo
        self._yasno = yasno
        self._mirror = mirror
        self._fetch_posts = fetch_posts
        self._pinned = pinned
        self._notifier = notifier
        self._clock = clock
        self._started_at = clock()  # the reference for sources that never answered
        # None: DTEK's per-house status is not collected (no job, no request, no row).
        # The key names its houses in the history; without one the poller makes its own.
        ref_key = history_ref_key.get_secret_value().encode() if history_ref_key else None
        self._dtek = (
            DtekHousePoller(repo, dtek_house, self._started_at, ref_key=ref_key)
            if dtek_house is not None
            else None
        )
        self._untold: list[_Untold] = []  # DTEK changes to hand the notifier again
        self._emergency = EmergencyState()
        self._schedule_lock = asyncio.Lock()  # one writer of schedule_days at a time
        self._running: set[asyncio.Task[Any]] = set()

    # --- lifecycle --------------------------------------------------------------

    async def load(self) -> None:
        """Restore the emergencies an earlier run left active, and record the start in the
        history with each source's last success, which marks where the previous run's
        coverage ends (even after a crash)."""
        active: dict[Scope, ActiveEmergency] = {}
        for record in await self._repo.all_emergency_states():
            if not record.active or record.started_at is None:
                continue
            try:
                scope = Scope(record.scope)
            except ValueError:
                log.warning("Ignoring stored emergency of unknown scope %r", record.scope)
                continue
            active[scope] = ActiveEmergency(record.started_at, _post_id(record.evidence))
        self._emergency = EmergencyState(active)
        if active:
            log.info("Active emergencies restored: %s", ", ".join(sorted(active)))
        now = self._clock()
        last_ok = {
            f"{source}_last_ok_at": _iso((await self._repo.get_source_state(source)).last_ok_at)
            for source in HISTORY_SOURCES
        }
        started = HistoryEvent(HistoryKind.BOT_START, now, "bot", payload=last_ok)
        await self._repo.record_events([started], now)

    def schedule(self, scheduler: AsyncIOScheduler) -> None:
        """Add every job to `scheduler`; the polls and reminders run right away, the mirror
        30 s later, the DTEK per-house poll (when wired) and digests on their first tick a
        minute later (digests after the first YASNO poll, and well inside their 15 min
        window), the DTEK notices (when wired) 20 s after the start. The update
        announcement runs once, 20 s after the start."""
        now = self._clock()

        def add(job: Callable[[], Awaitable[None]], trigger: Any, first: datetime | None) -> None:
            first_run = {} if first is None else {"next_run_time": first}
            name = job.__name__
            scheduler.add_job(
                self._tracked(job), trigger, id=name, name=name, replace_existing=True, **first_run
            )

        def every(interval: timedelta) -> IntervalTrigger:
            return IntervalTrigger(seconds=interval.total_seconds(), timezone=KYIV)

        add(self.poll_yasno, every(YASNO_INTERVAL), now)
        add(self.poll_tg, every(TG_INTERVAL), now)
        add(self.poll_mirror, every(MIRROR_TICK), now + timedelta(seconds=30))
        if self._dtek is not None:
            add(self.poll_dtek_house, every(DTEK_TICK), now + timedelta(seconds=60))
            add(self.deliver_dtek_changes, every(DTEK_DELIVER_TICK), now + DTEK_DELIVER_DELAY)
        add(self.send_reminders, every(REMINDER_TICK), now)
        add(self.send_digests, every(DIGEST_TICK), None)
        add(self.stale_watch, every(STALE_WATCH_INTERVAL), None)
        add(self.reresolve_groups, every(RERESOLVE_INTERVAL), None)
        add(self.midnight_rollover, CronTrigger(hour=0, minute=0, second=30, timezone=KYIV), None)
        add(self.announce_update, DateTrigger(now + ANNOUNCE_DELAY, timezone=KYIV), None)

    async def shutdown(
        self, scheduler: AsyncIOScheduler, grace_s: float = SHUTDOWN_GRACE_S
    ) -> None:
        """Stop starting jobs, let running ones finish (cancelled after `grace_s`), hand the
        notifier the DTEK changes still to tell once more (`_last_dtek_delivery`), write the
        DTEK poll's partial hourly window (the database is still open), stop."""
        if not scheduler.running:
            return
        scheduler.pause()
        running = set(self._running)
        if running:
            log.info("Waiting for %d running jobs", len(running))
            _, pending = await asyncio.wait(running, timeout=grace_s)
            if pending:
                log.warning("Cancelling %d jobs still running after %s s", len(pending), grace_s)
        if self._dtek is not None:
            await self._last_dtek_delivery()
            await self._dtek.flush(self._clock())
        scheduler.shutdown(wait=False)  # cancels what is left
        await asyncio.sleep(0)  # AsyncIOScheduler shuts down on the next loop iteration

    async def _last_dtek_delivery(self) -> None:
        """One more `deliver_dtek_changes` before the process stops, within
        `DTEK_LAST_DELIVERY_S`: what it cannot tell is lost with the memory. A failure is
        logged by its type only, as an error text may name a chat."""
        try:
            async with asyncio.timeout(DTEK_LAST_DELIVERY_S):
                await self.deliver_dtek_changes(self._clock())
        except Exception as exc:  # the shutdown goes on
            log.warning("Last DTEK notices not delivered: %s", type(exc).__name__)

    def _tracked(self, job: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        """`job` registered as running while it runs, so `shutdown` can wait for it."""

        @functools.wraps(job)
        async def run() -> None:
            task = asyncio.current_task()
            if task is None:  # always set inside the executor's task; kept for typing
                await job()
                return
            self._running.add(task)
            try:
                await job()
            finally:
                self._running.discard(task)

        return run

    # --- YASNO ------------------------------------------------------------------

    async def poll_yasno(self, now: datetime | None = None, *, force: bool = False) -> None:
        """Fetch YASNO when due, store the days and hand every changed day to the notifier.

        Due means: always after a success; after failures once the backoff has passed;
        `force` (a DTEK post about new schedules) skips the backoff. Never within 60 s of
        the previous request. Pinned messages are refreshed on every tick either way.
        """
        now = now or self._clock()
        async with self._schedule_lock:
            state = await self._repo.get_source_state(YASNO_SOURCE)
            if self._yasno_due(state, now, force):
                await self._fetch_yasno(state, now)
        await self.refresh_pinned(now)

    @staticmethod
    def _yasno_due(state: SourceState, now: datetime, force: bool) -> bool:
        if state.last_attempt_at is None:
            return True
        if elapsed(state.last_attempt_at, now) < YASNO_MIN_INTERVAL:
            return False
        if force or state.consecutive_failures == 0:
            return True
        backoff = yasno_backoff(state.consecutive_failures)
        return _due(state.last_attempt_at, now, backoff, YASNO_INTERVAL)

    async def _fetch_yasno(self, state: SourceState, now: datetime) -> None:
        try:
            payload, etag = await self._yasno.planned_outages(state.etag)
        except SourceError as exc:
            await self._repo.record_source_failure(YASNO_SOURCE, now, str(exc))
            failures = state.consecutive_failures + 1
            log.warning(
                "YASNO poll failed (%d in a row; next try in %s): %s",
                failures,
                yasno_backoff(failures),
                exc,
            )
            return
        if payload is None:
            await self._repo.record_source_ok(YASNO_SOURCE, now, etag)
            log.info("YASNO poll ok: not modified")
            return
        days = from_yasno(payload)
        changed = await self._store(days, now)
        # Before the ETag is saved: a crash in between costs a 200 next time, not the version.
        recorded = await self._repo.record_versions(days, now, yasno_updated_on(payload))
        await self._repo.record_source_ok(YASNO_SOURCE, now, etag)
        log.info(
            "YASNO poll ok: %d days, %d changed, %d versions recorded",
            len(days),
            changed,
            recorded,
        )

    def _yasno_failing(self, state: SourceState, now: datetime) -> bool:
        """YASNO's latest attempt failed and it has not answered for over 10 min."""
        last_ok = state.last_ok_at or self._started_at
        return state.consecutive_failures > 0 and elapsed(last_ok, now) > FALLBACK_AFTER

    async def _store(self, days: Iterable[ScheduleDay], now: datetime) -> int:
        """Upsert `days`, then hand the notifier (old, new) of every changed one at once,
        as one batch rendered from the stored state. Returns the count.

        The planned schedule is brought up to date first (`_keep_planned`), so the
        notifier already finds it when an emergency starts.
        """
        changed: list[tuple[ScheduleDay | None, ScheduleDay]] = []
        for day in days:
            stored = await self._repo.get_schedule_record(day.group_key, day.day)
            await self._keep_planned(day, stored, now)
            if await self._repo.upsert_schedule_day(day, now):
                changed.append((stored.day if stored else None, day))
        if changed:
            await self._notifier.schedule_changes(changed, now)
        return len(changed)

    async def refresh_pinned(self, now: datetime) -> None:
        """Bring every address's pinned message up to date with the stored schedule
        (`PinnedManager.refresh`); an address whose update fails is logged and skipped.

        Cheap: Telegram is called only when a message's visible content changes (a new
        schedule, status, planned schedule or day); a range ending does not change it.
        Addresses go round-robin, highest position first, so a chat's edits are spread
        out and a pass that has to send leaves each chat's primary for last. A chat that
        got a new message is lifted once at the end (`PinnedManager.lift`): a pin sent
        for another address must not stay above the primary's. Midnight only edits, so it
        never lifts. An address added less than `NEW_ADDRESS_GRACE` ago without a pin is
        skipped: its flow is pinning its own message. A chat that blocked the bot is
        skipped for the rest of the pass.
        """
        addresses = sorted(await self._repo.all_addresses(), key=lambda a: (-a.position, a.chat_id))
        sent: dict[int, None] = {}  # chats that got a new message, in order
        blocked: set[int] = set()
        for address in addresses:
            if address.chat_id in blocked:
                continue
            try:
                if await self._pinned.refresh(
                    address.chat_id, now, address_id=address.id, grace=NEW_ADDRESS_GRACE
                ):
                    sent[address.chat_id] = None
            except TelegramForbiddenError:
                blocked.add(address.chat_id)
                log.debug(
                    "Pinned message of address %s in chat %s not updated: the bot is blocked",
                    address.id,
                    address.chat_id,
                )
            except (TelegramAPIError, ClientDecodeError) as exc:  # the latter: not JSON
                log.warning(
                    "Pinned message of address %s in chat %s not updated: %s",
                    address.id,
                    address.chat_id,
                    str(exc)[:MAX_ERROR_CHARS],
                )
        for chat_id in sent:
            if chat_id in blocked:
                continue
            try:
                await self._pinned.lift(chat_id, now)
            except TelegramForbiddenError:
                log.debug("Primary pin of chat %s not lifted: the bot is blocked", chat_id)
            except (TelegramAPIError, ClientDecodeError) as exc:  # the latter: not JSON
                error = str(exc)[:MAX_ERROR_CHARS]
                log.warning("Primary pin of chat %s not lifted: %s", chat_id, error)

    # --- Planned schedule -------------------------------------------------------

    async def planned(self, group: str, day: date) -> ScheduleDay | None:
        """The planned schedule of `group` on `day`, to show while YASNO reports emergency
        shutdowns: the last published one, or the DTEK mirror's when that is fresher or
        nothing was published. None when neither was seen.

        Its status is SCHEDULE_APPLIES; ``source`` says where it came from.
        """
        return await self._repo.get_planned_day(group, day)

    async def _keep_planned(
        self, day: ScheduleDay, stored: StoredScheduleDay | None, now: datetime
    ) -> None:
        """Keep `day` as the planned schedule of its group and date if it is published.

        Emergency shutdowns (empty slots), waiting, unknown and empty days never replace
        the plan. When one replaces a published `stored` day, that day becomes the plan
        if the copy differs: the forced fetch behind «Обновить» stores days without
        passing here, so it may hold a version this job never saw.
        """
        planned, captured_at = _planned_copy(day), now
        if planned is None:
            if stored is None or (planned := _planned_copy(stored.day)) is None:
                return
            captured_at = stored.fetched_at  # when that version was last seen
        copy = await self._repo.get_planned_record(day.group_key, day.day)
        await self._set_planned(planned, copy, captured_at)

    async def _plan_from_mirror(
        self, days: Iterable[ScheduleDay], updated_at: datetime | None, now: datetime
    ) -> None:
        """Keep the mirror's `days`, which YASNO reports as emergency shutdowns, as their
        planned schedule: the mirror keeps DTEK's planned schedule meanwhile.

        A copy from YASNO stays when it is fresher, i.e. captured after DTEK last updated
        the mirror's data (`updated_at`; unknown counts as older). Empty days are skipped.
        """
        taken = 0
        for day in days:
            planned = _planned_copy(day)
            if planned is None:
                continue
            copy = await self._repo.get_planned_record(day.group_key, day.day)
            if copy is not None and _fresher_from_yasno(copy, updated_at):
                continue
            if await self._set_planned(planned, copy, now):
                taken += 1
        if taken:
            log.info("Planned schedule taken from the mirror for %d emergency group days", taken)

    async def _set_planned(
        self, planned: ScheduleDay, copy: StoredPlannedDay | None, captured_at: datetime
    ) -> bool:
        """Store `planned` unless `copy`, the stored one, already holds it from the same
        source. Returns whether it was stored."""
        if copy is None or copy.hash != day_hash(planned) or copy.day.source != planned.source:
            await self._repo.upsert_planned_day(planned, planned.source, captured_at)
            return True
        return False

    # --- GitHub mirror ----------------------------------------------------------

    async def poll_mirror(self, now: datetime | None = None) -> None:
        """Fetch the mirror: a cross-check every 15 min that only logs differences, or,
        while YASNO has been failing for over 10 min, the data source every 5 min.

        Either way, days YASNO reports as emergency shutdowns take the mirror's schedule
        as their plan unless YASNO's own is fresher (`_plan_from_mirror`), and while a
        user's group has such a day today or tomorrow the mirror is fetched every 5 min,
        so that plan arrives promptly. Every mirror day, held back or not, is recorded in
        the history as a 'mirror' version.
        """
        now = now or self._clock()
        fallback = self._yasno_failing(await self._repo.get_source_state(YASNO_SOURCE), now)
        state = await self._repo.get_source_state(MIRROR_SOURCE)
        if not (
            fallback
            or _due(state.last_attempt_at, now, MIRROR_CROSS_CHECK, MIRROR_TICK)
            or await self._emergency_stored(now)
        ):
            return
        try:
            payload = await self._mirror.fetch(now)
        except SourceError as exc:
            await self._repo.record_source_failure(MIRROR_SOURCE, now, str(exc))
            log.warning("Mirror poll failed: %s", exc)
            return
        await self._repo.record_source_ok(MIRROR_SOURCE, now)
        days = from_mirror(payload)
        updated_at = _mirror_updated_at(payload)
        async with self._schedule_lock:
            usable, held = await self._outside_emergency(days)
            await self._plan_from_mirror(held, updated_at, now)
            changed = await self._store(usable, now) if fallback else 0
        recorded = await self._repo.record_versions(days, now, updated_at)
        if recorded:
            log.info("History: %d mirror versions recorded", recorded)
        if not fallback:
            await self._cross_check(usable, len(held))
            return
        log.warning(
            "YASNO is failing; mirror used: %d days, %d changed, %d skipped (YASNO emergency)",
            len(days),
            changed,
            len(held),
        )
        await self.refresh_pinned(now)

    async def _emergency_stored(self, now: datetime) -> bool:
        """Whether YASNO reports emergency shutdowns today or tomorrow for an address's
        group.

        Only the addresses' groups are read: their plans are the ones messages show.
        """
        today = now.astimezone(KYIV).date()
        for group in await self._repo.groups_in_use():
            for day in (today, today + timedelta(days=1)):
                stored = await self._repo.get_schedule_day(group, day)
                if stored is not None and stored.status is DayStatus.EMERGENCY:
                    return True
        return False

    async def _outside_emergency(
        self, days: Iterable[ScheduleDay]
    ) -> tuple[list[ScheduleDay], list[ScheduleDay]]:
        """The mirror days that may replace stored ones, and the ones held back.

        The mirror has no emergency status: it keeps the planned schedule while YASNO
        reports emergency shutdowns, so storing it would announce a false end of them.
        """
        usable, held = [], []
        for day in days:
            stored = await self._repo.get_schedule_day(day.group_key, day.day)
            emergency = stored is not None and stored.status is DayStatus.EMERGENCY
            (held if emergency else usable).append(day)
        return usable, held

    async def _cross_check(self, days: Iterable[ScheduleDay], emergency: int) -> None:
        """Log how the mirror's `days` compare with YASNO's stored ones; `emergency` more
        were left out because YASNO reports emergency shutdowns for them."""
        compared, differ = 0, []
        for day in days:
            stored = await self._repo.get_schedule_day(day.group_key, day.day)
            if stored is None or stored.source == MIRROR_SOURCE or stored.status not in _PUBLISHED:
                continue
            compared += 1
            if (comparable(stored).status, stored.slots) != (day.status, day.slots):
                differ.append(f"{day.group_key} {day.day}")
        skipped = f"; skipped {emergency} (YASNO emergency)" if emergency else ""
        if differ:
            log.info(
                "Mirror cross-check: %d of %d group days differ from YASNO, e.g. %s%s",
                len(differ),
                compared,
                ", ".join(differ[:5]),
                skipped,
            )
        elif compared or not emergency:
            log.info("Mirror cross-check: %d group days match YASNO%s", compared, skipped)
        else:
            log.info("Mirror cross-check: skipped %d (YASNO emergency)", emergency)

    # --- DTEK channel -----------------------------------------------------------

    async def poll_tg(self, now: datetime | None = None) -> None:
        """Read new posts of the DTEK channel preview.

        Emergency on/off posts drive the emergency state and notify users. Accident posts
        for districts, a bank or the whole city notify the users there and re-poll YASNO,
        but never enter the emergency state (DTEK posts no end to them); ones older than
        the 12 h emergency TTL (a startup backlog) are skipped. Accident posts naming only
        a neighbourhood (ATTACK) change nothing. Posts about new or updated schedules
        trigger an immediate YASNO poll. Emergencies with no cancellation for 12 h become
        unclear.

        Recognised Kyiv posts (metadata only, never their text) and every emergency event
        are recorded in the history after the messages and before the last post id is
        saved: a crash in between reads the posts again, and their dedupe keys make the
        second write a no-op. Emergency events are the exception: their state is already
        saved, so the re-read emits none and those rows are lost.
        """
        now = now or self._clock()
        posts: list[Post] = []
        try:
            posts = await self._fetch_posts(None)
        except (FeedUnavailable, httpx.HTTPError) as exc:
            await self._repo.record_source_failure(TG_SOURCE, now, str(exc))
            log.warning("t.me poll failed: %s", exc)
        else:
            await self._repo.record_source_ok(TG_SOURCE, now)
        last_id = await self._repo.get_last_post_id(CHANNEL)
        new = [p for p in posts if last_id is None or p.id > last_id]

        events: list[tuple[EmergencyEvent, datetime]] = []
        accidents: list[tuple[Classification, Post]] = []
        history: list[HistoryEvent] = []
        repoll = False
        for post in new:
            found = classify(post.text)
            if (entry := _post_event(found, post, now)) is not None:
                history.append(entry)
            if found.kind is Kind.DISTRICT_ACCIDENT:
                if elapsed(post.posted_at, now) > EMERGENCY_TTL:
                    log.info(
                        "DTEK accident post %s is older than %s: skipped", post.id, EMERGENCY_TTL
                    )
                else:
                    accidents.append((found, post))
                    repoll = True
                continue
            if found.kind in _REPOLL_KINDS:
                repoll = True
            elif found.kind is Kind.ATTACK:
                log.info("DTEK post %s is a local outage (%s): not broadcast", post.id, found.scope)
            events.extend((e, post.posted_at) for e in self._emergency.apply(found, post, now))
        events.extend((e, now) for e in self._emergency.expire(now))

        net = _net_events(e for e, _ in events)
        for event, at in events:
            await self._save_emergency(event, at)
            history.append(_emergency_event(event, at, announced=event in net))
        for event in net:
            await self._notifier.emergency(event, now)
        for found, post in accidents:
            await self._notifier.district_accident(found, post, now)
        await self._repo.record_events(history, now)
        if new:
            await self._repo.set_last_post_id(CHANNEL, new[-1].id)
        if posts:
            log.info("t.me poll ok: %d posts, %d new", len(posts), len(new))
        if repoll:
            await self.poll_yasno(now, force=True)

    async def _save_emergency(self, event: EmergencyEvent, at: datetime) -> None:
        active = event.kind is EventKind.ON
        await self._repo.set_emergency_state(
            EmergencyRecord(
                scope=event.scope.value,
                active=active,
                kind=event.kind.value,
                started_at=event.started_at,
                ended_at=None if active else at,
                evidence=f"{CHANNEL}/{event.post_id}",
            )
        )

    # --- DTEK per-house status ---------------------------------------------------

    @property
    def dtek_check(self) -> DtekCheck | None:
        """The on-demand DTEK check handlers call with a chat's address ids
        (`DtekHousePoller.check_now`, at the engine's clock); None when DTEK's per-house
        status is off."""
        return self._check_dtek if self._dtek is not None else None

    async def _check_dtek(self, address_ids: Collection[int]) -> None:
        if self._dtek is not None:
            await self._dtek.check_now(address_ids, self._clock())

    async def poll_dtek_house(self, now: datetime | None = None) -> None:
        """Poll DTEK's per-house outage records for the streets of saved addresses
        (`DtekHousePoller`): ``dtek_status`` rows, ``source_state``, history rows and the
        queue of record changes. It sends nothing itself: `deliver_dtek_changes` tells the
        queued changes, and `stale_watch` alerts the admin when DTEK stops answering. At
        most one DTEK call per run, so a run ends within its 30 s tick; a 403 or an hCaptcha
        page stops the polling until the process restarts.
        """
        if self._dtek is None:
            return
        await self._dtek.poll(now or self._clock())

    async def deliver_dtek_changes(self, now: datetime | None = None) -> None:
        """Hand the record changes the DTEK poll queued to the notifier, which tells the
        addresses of each house (`Notifier.dtek_changes`), after the changes still untold.

        The queue lives in memory and grows with every change, so each run takes all of it,
        whether or not a change tells anyone. Delivery is at least once within a bound: a
        change the notifier hands back (a send failed for a passing reason: a network or
        server error, flood control that lasts) is kept here and handed in again on the next
        runs, ahead of the new ones, until a run finds it `DTEK_RETRY_FOR` old: it is then
        dropped, with one INFO line of counts. A run whose notifier call raises keeps all
        its changes the same way, and counts as an attempt of each. The deliveries table
        sends each notice once per address, so handing a change in again, or a change seen
        twice (a record that a restart could not restore opens again), tells only the
        addresses that did not get it; a change handed in again gives way to newer news of
        its house in the same run (`Notifier.dtek_changes`, ``retried``).
        """
        if self._dtek is None:
            return
        now = now or self._clock()
        fresh = [_Untold(change, now) for change in self._dtek.drain_changes()]
        due = [untold for untold in self._untold if elapsed(untold.since, now) < DTEK_RETRY_FOR]
        if dropped := [u for u in self._untold if elapsed(u.since, now) >= DTEK_RETRY_FOR]:
            log.info(
                "DTEK notices dropped after failing for %d min: changes=%d attempts=%d",
                DTEK_RETRY_FOR // timedelta(minutes=1),
                len(dropped),
                sum(untold.attempts for untold in dropped),
            )
        batch = [*due, *fresh]
        self._untold = batch  # kept should the notifier raise: the next run tries again
        if not batch:
            return
        try:
            failed = await self._notifier.dtek_changes(
                [untold.change for untold in batch], now, retried=len(due)
            )
        except Exception:
            self._untold = [replace(untold, attempts=untold.attempts + 1) for untold in batch]
            raise
        again = {id(change) for change in failed}  # the very objects handed in
        self._untold = [
            replace(untold, attempts=untold.attempts + 1)
            for untold in batch
            if id(untold.change) in again
        ]

    # --- Other jobs -------------------------------------------------------------

    async def send_reminders(self, now: datetime | None = None) -> None:
        """Remind every address with notifications on before an outage, a possible outage
        and power returning, as many minutes ahead as its user chose (`reminder_windows`),
        from the stored today and tomorrow of its group; one tick's reminders to a chat
        ring once.

        Stateless: each tick plans again from the stored days, and the deliveries table
        sends each reminder once, so schedule changes, restarts and DST need no
        bookkeeping. A change that moves an outage into the window is reminded on the next
        tick with the real minutes left; a failed send is retried on the next tick.
        """
        now = now or self._clock()
        today = now.astimezone(KYIV).date()
        tomorrow = today + timedelta(days=1)
        days: dict[str, tuple[ScheduleDay | None, ScheduleDay | None]] = {}
        due: list[tuple[Recipient, Reminder]] = []
        for r in await self._repo.recipients():
            if not r.address.notify:
                continue
            windows = reminder_windows(r.settings)
            if not windows:
                continue
            group = r.address.group_key
            if group not in days:
                days[group] = (
                    await self._repo.get_schedule_day(group, today),
                    await self._repo.get_schedule_day(group, tomorrow),
                )
            due.extend((r, reminder) for reminder in due_reminders(*days[group], now, windows))
        if due:
            await self._notifier.remind(due, now)

    async def send_digests(self, now: datetime | None = None) -> None:
        """Send every user's scheduled digests at the times they chose (Kyiv wall clock),
        one per address with notifications on, the chat's primary last.

        Stateless like `send_reminders`: a digest is due from its time until 15 min later
        in real time (`due_digest`), so a late tick or the first one after a restart still
        sends it, and the deliveries table sends it once. A failed send is retried on the
        next tick inside that window.
        """
        now = now or self._clock()
        chats: dict[int, list[Recipient]] = {}  # `recipients` puts each chat's primary last
        for r in await self._repo.recipients():
            if r.address.notify:
                chats.setdefault(r.address.chat_id, []).append(r)
        for recipients in chats.values():
            due = due_digest(recipients[0].settings, now)
            if due is not None:
                day, at = due
                await self._notifier.digest(recipients, day, at, now)

    async def midnight_rollover(self, now: datetime | None = None) -> None:
        """Move every address's pinned message to the new day, by edits only, then forget
        delivery marks older than 7 days, and log how much history is stored: the only sign
        in the logs that history collection still works.

        The move is a silent edit, never a new message: yesterday's «завтра» becomes
        «сегодня» under the neutral heading (`refresh_pinned`, which never lifts here
        because nothing is sent). Pruning is safe only while
        every delivery key names its day, event or post, so that a forgotten mark is never
        due again; a one-off key with no date would be resent. The release message has
        one, so it is sent only before its marks can be pruned (`announce_update`).
        """
        now = now or self._clock()
        await self.refresh_pinned(now)
        log.info("Pinned messages moved to %s", now.astimezone(KYIV).date())
        pruned = await self._repo.prune_deliveries(now - DELIVERY_RETENTION)
        log.info("Deliveries pruned: %d older than %d days", pruned, DELIVERY_RETENTION.days)
        try:
            versions, events = await self._repo.history_counts()
        except Exception as exc:  # history never breaks the job
            log.warning("History not counted: %s", exc)
        else:
            log.info("History: %d schedule versions, %d events", versions, events)

    async def reresolve_groups(self, now: datetime | None = None) -> None:
        """Look every address up again by its labels, 2 s apart.

        Groups are assigned per building and can change; the user is told which address
        moved, and its pinned message follows the new group. An address deleted meanwhile
        is skipped.
        """
        ids = [a.id for a in await self._repo.all_addresses()]
        changed = 0
        for i, address_id in enumerate(ids):
            if i:
                await sleep(RERESOLVE_STAGGER_S)
            recipient = await self._repo.get_recipient(address_id)  # it may have changed
            if recipient is None:
                continue
            at = now or self._clock()
            check = await reresolve_group(self._yasno, self._repo, recipient.address, at)
            if check.status is not GroupStatus.CHANGED:
                continue
            changed += 1
            group, today = check.address.group_key, at.astimezone(KYIV).date()
            day = await self._repo.get_schedule_day(group, today) or no_data_day(group, today)
            moved = replace(recipient, address=check.address)
            await self._notifier.group_changed(moved, check.old_group, day, at)
        log.info("Group re-check done: %d addresses, %d changed", len(ids), changed)

    async def stale_watch(self, now: datetime | None = None) -> None:
        """Alert the admin once per incident when a source has not answered for 30 min.

        DTEK's per-house status, while it is polled (``DTEK_HOUSE_ENABLED``), after an hour
        (`DTEK_STALE_AFTER`) without an answer, and only while it fails (a block, a 403
        stop included) or has a street to ask: with none only the daily catalogue is asked,
        and its answer grows old with nothing wrong. Users never get a source alert.
        """
        now = now or self._clock()
        for source in SOURCES:
            await self._watch(source, STALE_AFTER, now)
        if self._dtek is not None:
            await self._watch(
                DTEK_HOUSE_SOURCE, DTEK_STALE_AFTER, now, idle=not self._dtek.watching
            )

    async def _watch(
        self, source: str, after: timedelta, now: datetime, *, idle: bool = False
    ) -> None:
        """Alert the admin when `source` has not answered for longer than `after`, once per
        incident; an `idle` source (nothing to ask) is stale only while it fails."""
        state = await self._repo.get_source_state(source)
        since = state.last_ok_at or self._started_at
        if state.stale_alert_sent or elapsed(since, now) <= after:
            return
        if idle and not state.consecutive_failures:
            return
        # Flagged before sending: one alert per incident; a success clears the flag.
        await self._repo.set_source_state(replace(state, stale_alert_sent=True))
        await self._notifier.source_stale(
            source, since, now, state.last_error, ever_ok=state.last_ok_at is not None
        )

    async def announce_update(self, now: datetime | None = None) -> None:
        """Send the one-time «Бот обновился» message, with the new reply keyboard, to every
        user who registered before `ANNOUNCE_BEFORE`, address or not, 0.05 s apart
        (`Notifier.announce`); one summary line is logged.

        Runs once after each start. The deliveries table sends it to each user once, so a
        later start sends it only to users a failed send missed, and never to one who
        blocked the bot. From `ANNOUNCE_FOR` after `ANNOUNCE_BEFORE` it sends nothing:
        midnight may have pruned its marks by then.
        """
        now = now or self._clock()
        if elapsed(ANNOUNCE_BEFORE, now) >= ANNOUNCE_FOR:
            log.warning("Update announcement: over since %s", ANNOUNCE_BEFORE + ANNOUNCE_FOR)
            return
        if elapsed(now, ANNOUNCE_BEFORE) > timedelta(days=1):
            log.warning(
                "Update announcement: ANNOUNCE_BEFORE (%s) is over a day ahead; "
                "its marks could be pruned before the window ends",
                ANNOUNCE_BEFORE,
            )
        users = await self._repo.all_users()
        earlier = [
            chat_id
            for chat_id, created_at in users
            if elapsed(created_at, ANNOUNCE_BEFORE) > timedelta(0)  # real time, not wall clock
        ]
        sent = 0
        for i, chat_id in enumerate(earlier):
            if i:
                await sleep(ANNOUNCE_PAUSE_S)
            try:
                if await self._notifier.announce(chat_id, now):
                    sent += 1
            except Exception:
                log.exception("Update announcement to chat %s failed", chat_id)
        log.info(
            "Update announcement: %d sent, %d not sent (sent before, blocked or failed), "
            "%d newer users skipped",
            sent,
            len(earlier) - sent,
            len(users) - len(earlier),
        )


def _net_events(events: Iterable[EmergencyEvent]) -> list[EmergencyEvent]:
    """Events worth announcing: an emergency that opened and closed within one batch
    (a backlog after downtime or at the first start) is over, so it is dropped."""
    events = list(events)
    opened = {(e.scope, e.started_at) for e in events if e.kind is EventKind.ON}
    closed = {(e.scope, e.started_at) for e in events if e.kind is EventKind.OFF}
    finished = opened & closed
    return [e for e in events if (e.scope, e.started_at) not in finished]


def _post_event(found: Classification, post: Post, now: datetime) -> HistoryEvent | None:
    """The history row of a recognised Kyiv post, or None for any other post.

    Metadata only: class, scope, districts, and whether it was older than the emergency
    TTL when read (a backlog post). Never the post's text, under Telegram's terms.
    """
    if found.kind is Kind.NONE or found.scope is None:
        return None
    ref = f"{CHANNEL}/{post.id}"
    payload = {
        "class": found.kind.value,
        "districts": sorted(found.districts),
        "partial": found.partial,
        "stale": elapsed(post.posted_at, now) > EMERGENCY_TTL,
    }
    return HistoryEvent(
        kind=HistoryKind.TG_POST,
        at=post.posted_at,
        source=TG_SOURCE,
        scope=found.scope.value,
        ref=ref,
        payload=payload,
        key=f"tg:{ref}",
    )


def _emergency_event(event: EmergencyEvent, at: datetime, *, announced: bool) -> HistoryEvent:
    """The history row of an emergency state event at `at`; `announced` is False for an
    emergency that opened and closed within one batch, which users are not told of."""
    kind = HistoryKind(f"emergency_{event.kind.value}")
    scope = event.scope.value
    started = event.started_at.astimezone(KYIV).isoformat()
    return HistoryEvent(
        kind=kind,
        at=at,
        source=TG_SOURCE,
        scope=scope,
        # post id 0: an emergency restored from a record with unknown evidence
        ref=f"{CHANNEL}/{event.post_id}" if event.post_id else None,
        payload={"started_at": started, "announced": announced},
        key=f"em:{scope}:{started}:{kind}",
    )


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _post_id(evidence: str | None) -> int:
    """The post id from stored evidence such as ``"dtek_ua/4601"`` (0 if unknown)."""
    _, _, raw = (evidence or "").rpartition("/")
    return int(raw) if raw.isdigit() else 0


def _planned_copy(day: ScheduleDay) -> ScheduleDay | None:
    """`day` as a planned schedule (status SCHEDULE_APPLIES), or None if it holds none.

    A NO_OUTAGES day is planned as power all day, as the mirror reports it (`comparable`).
    Emergency shutdowns, waiting and unknown days hold none, and neither does a day whose
    slots are all unknown.
    """
    if day.status not in _PUBLISHED or all(s is SlotState.UNKNOWN for s in day.slots):
        return None
    return comparable(day)


def _fresher_from_yasno(copy: StoredPlannedDay, updated_at: datetime | None) -> bool:
    """Whether the planned `copy` came from YASNO after DTEK last updated the mirror's
    data at `updated_at` (unknown counts as older); compared in real time, not wall clock."""
    return copy.day.source == YASNO_SOURCE and (
        updated_at is None or elapsed(updated_at, copy.captured_at) > timedelta(0)
    )


def _mirror_updated_at(payload: Mapping[str, Any]) -> datetime | None:
    """When DTEK last updated the mirror's schedules (``fact.update``, e.g.
    ``"12.10.2026 20:40"`` on the Kyiv wall clock, ``fold=0``); None if missing or bad."""
    fact = payload.get("fact")
    raw = fact.get("update") if isinstance(fact, Mapping) else None
    if not isinstance(raw, str):
        return None
    try:
        return datetime.strptime(raw.strip(), MIRROR_UPDATE_FORMAT).replace(tzinfo=KYIV)
    except ValueError:
        log.warning("Mirror fact.update %r is not a time", raw)
        return None
