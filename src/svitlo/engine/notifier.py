"""User and admin notifications: today's and tomorrow's schedule, scheduled digests,
reminders before outages and power returns, emergencies, district accidents, DTEK's
per-house records, group changes, and the one-time message about a bot update.

Each user gets what their settings ask for. A message a user does not want is skipped
without being marked as delivered, so it can still reach them once they turn it on.

A chat may have several addresses (`Recipient`). A message about one address (its
schedule, group, bank or district) goes per address, under a delivery key that ends in
':a<id>' (`address_key`), and starts with the address's name as a bold line of its own
when the chat has 2 or more addresses (`address_tag`); a single-address chat gets the
same text as before. An address with its notifications off gets no message of any kind,
only a silent edit of its pinned message. A message whose text is the same for every
address (a Kyiv-wide unclear status, a city-wide accident) goes once per chat, untagged,
under an unscoped key, and only to a chat with an address whose notifications are on.

Schedule messages (today's or tomorrow's schedule changed, emergency shutdowns started
or ended, the address moved to another group, a scheduled digest) carry the schedule as
the pinned message shows it, in the user's look, with DTEK's line while the address has
an open accident (`ShownDays.with_dtek`) and suspended while emergency shutdowns the DTEK
channel announced cover it (`pinned.under_emergency`), and are pinned in place of that
address's previous one (`PinnedManager.adopt`). An address of the group that gets no
message about a change has its pinned message edited instead. Accidents, reminders, DTEK
notices and admin alerts carry no schedule and are never pinned.

DTEK notices (`dtek_changes`, decided on 2026-10-24) tell the addresses of a house
when DTEK opens an outage record there, moves its estimated end by `DTEK_MOVE_MIN` or more,
changes its cause, closes it, or lists a record it closed again; a closing says power should
be there only when the plan says so. Stabilization records (scheduled outages) and expiries
tell nothing. They ring as usual, quiet hours aside, and never say that power is on. They are
delivered at least once: a send that fails for a passing reason (a network or server error,
flood control that lasts) forgets its mark and its change goes back to the caller
(`svitlo.engine.jobs`), which hands it in again on a later call. A message Telegram rejects
(a Bad Request) keeps its mark: it would be rejected again.

When one event or tick sends a chat several messages, they go highest position first,
so the primary address comes last, and only the last one rings; quiet hours still apply,
and the last one rings through them when any message of the batch would (an emergency).
When such a batch leaves another address's pin newer than the primary's, the batch ends
with one `PinnedManager.lift` per chat, a silent re-send that puts the primary on top.

Every message goes through the deliveries table first (`Repo.mark_delivered`), so an
event reaches an address (or a chat) at most once. A batch claims all its messages to a
chat before it sends the first, so the last new one rings even when the primary's was
delivered earlier. The claims follow the batch's order: a message whose mark an earlier
one forgets once sent (a return of a record DTEK closed, then its closing again) is no
duplicate. An error that is no Telegram answer (the database, a cancellation) releases the
claims of the messages not sent yet, so a later call sends them; only a process dying
mid-batch leaves claimed but unsent marks (the same window as for one message, only
longer). Messages are sent one by one; flood control is
waited out, and users who blocked the bot are logged and skipped. User messages are
sent silently during the user's quiet hours, except emergency starts and accidents for
users who want those to ring (`silent_for`); admin alerts always ring.

Every message is in its recipient's language (`lang_of` of their settings, `tx`), never in
the language of an update that caused it: a user saving an address or tapping «Обновить»
can notify the other users of the group. Admin alerts follow the admin chat's settings.
Delivery keys name no language, so a language switch never sends a message again.
"""

from __future__ import annotations

import html
import logging
import math
from asyncio import sleep
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, assert_never

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardMarkup, Message, ReplyKeyboardMarkup

from svitlo.bot import keyboards
from svitlo.bot.pinned import (
    PinKind,
    PinnedManager,
    ShownDays,
    address_tag,
    as_emergency,
    emergency_covers,
    shown_days,
    under_emergency,
)
from svitlo.bot.power import PlanNow, capitalized, clock_text, plan_now
from svitlo.bot.prefs import effective_tomorrow, lang_of, silent_for, wants_today_changes
from svitlo.bot.render import format_address, style_for, tagged
from svitlo.bot.texts import Texts, tx
from svitlo.emergency.classifier import Classification, Scope
from svitlo.emergency.dtek_house import Change, DtekRecord, OutageClass, Phase
from svitlo.emergency.feed import Post
from svitlo.emergency.state import EmergencyEvent, EventKind
from svitlo.geo.bank import lookup_bank
from svitlo.geo.normalize import DISTRICTS
from svitlo.schedule.model import (
    PUBLISHED_STATUSES,
    DayStatus,
    ScheduleDay,
    SlotState,
    comparable,
    day_hash,
    future_changed,
    without_possible,
)
from svitlo.storage.repo import (
    Address,
    Bank,
    EmergencyRecord,
    Recipient,
    Repo,
    TomorrowMode,
    UserSettings,
    address_key,
)
from svitlo.timeutil import KYIV, SLOTS_PER_DAY, elapsed, now_kyiv, slot_bounds, slot_start_dt

if TYPE_CHECKING:  # the poller imports the bot's services, which import this module
    from svitlo.engine.dtek_poll import DtekChange

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3  # per message while Telegram answers with flood control (RetryAfter)
MAX_ERROR_CHARS = 300
# Delivery key of the v6 release message (`Notifier.announce`). It is per chat, never
# passed through `address_key`, and matches none of `ADDRESS_KEY_PREFIXES`. It names no
# day, so once midnight prunes its marks it could be sent again: the jobs send it only in
# the days after the release (`svitlo.engine.jobs.ANNOUNCE_FOR`).
ANNOUNCE_KEY = "announce:plan6"

_SCOPE_BANK: dict[Scope, Bank] = {Scope.LEFT: "left", Scope.RIGHT: "right"}
_ALL_DISTRICTS = frozenset(DISTRICTS)
_LEFT_BANK_DISTRICTS = frozenset({"Дарницький", "Деснянський", "Дніпровський"})
_BANK_DISTRICTS: dict[Bank, frozenset[str]] = {
    "left": _LEFT_BANK_DISTRICTS,
    "right": _ALL_DISTRICTS - _LEFT_BANK_DISTRICTS,
}


def emergency_day_keys(day: date, on: bool) -> tuple[str, str]:
    """(key, opposite key) of the emergency start (`on`) or end message for `day`.

    YASNO's group emergency status and a Kyiv-wide emergency in the DTEK channel are the
    same news, so both paths share these keys and each user gets whichever comes first.
    Sending one forgets the opposite key, so a second emergency on the same day is
    announced again.
    """
    on_key, off_key = f"em:day:{day.isoformat()}:on", f"em:day:{day.isoformat()}:off"
    return (on_key, off_key) if on else (off_key, on_key)


def tomorrow_event_key(day: ScheduleDay) -> str:
    """Delivery key of the tomorrow notice showing `day` (its group, date and content).

    Deterministic, so a forced fetch and a poll storing the same day send it once, and a
    caller that shows `day` itself can mark it delivered in advance.
    """
    return f"tomorrow:{day.group_key}:{day.day.isoformat()}:{day_hash(comparable(day))}"


@dataclass(frozen=True, slots=True)
class _Notice:
    """One message about an address: its delivery key, its heading (HTML) and, for a
    schedule message, what it is pinned as (None: a text-only message, never pinned).

    `key` and `forget` name the event, not the address; delivery scopes both to the
    address (`address_key`). `forget` is a delivery key to forget once it is sent (the
    opposite emergency message). `urgent` lets it ring through quiet hours for users who
    want emergencies with sound. With `retry`, a failed send forgets its mark so a later
    call sends it; with `keep_rejected` too, a message Telegram rejects (`_Outcome.REJECTED`)
    keeps its mark all the same, as it would be rejected again.
    """

    key: str
    heading: str
    kind: PinKind | None = None
    forget: str | None = None
    urgent: bool = False
    retry: bool = False
    keep_rejected: bool = False


@dataclass(frozen=True, slots=True)
class _Item:
    """A notice for one recipient address. With `days` (its group's days) it tops that
    schedule, shown with the address's DTEK line, and is pinned as showing `basis`
    (default `days`) with that line; without, the heading goes alone, with `markup`."""

    recipient: Recipient
    notice: _Notice
    days: ShownDays | None = None
    markup: InlineKeyboardMarkup | None = None
    basis: ShownDays | None = None


class _Outcome(StrEnum):
    """What became of one message to one chat."""

    SENT = "sent"
    DUPLICATE = "duplicate"  # the chat had it already: its delivery mark was there
    BLOCKED = "blocked"  # the chat blocked the bot: the mark stays, so it is never retried
    FAILED = "failed"  # a network or server error, or flood control that lasts: may pass
    REJECTED = "rejected"  # Telegram refused the message itself (a Bad Request …)


@dataclass(frozen=True, slots=True)
class _Claim:
    """A message of a chat's batch claimed for sending: its index in the batch and its
    delivery key, scoped to its address. With `after`, the key was marked already and the
    batch's earlier item at that index forgets it once sent (`_Notice.forget`): this one
    then holds the mark, and is sent only if that one is."""

    index: int
    key: str
    after: int | None = None


DTEK_MOVE_MIN = timedelta(minutes=30)
"""A DTEK estimated end moved by this much or more is told (owner, 2026-10-24); a smaller
move only changes what the «💡» answer and the pin show. Each move is compared with the end
just before it (the transition's ``end_prev``), so several smaller moves are never told,
however far they add up (a known limitation, kept as is)."""


class DtekNews(StrEnum):
    """What a DTEK notice tells (`dtek_notices`)."""

    OPENED = "opened"  # an outage record at the address
    MOVED = "moved"  # its estimated end moved by DTEK_MOVE_MIN or more
    CAUSE = "cause"  # another class: of the same record, or of a record in its place
    CLOSED = "closed"  # DTEK closed it
    REOPENED = "reopened"  # DTEK lists a record it closed again
    SCHEDULED = "scheduled"  # it gave way to a stabilization record: a scheduled outage


@dataclass(frozen=True, slots=True)
class DtekNotice:
    """One DTEK notice, in no language: what it tells, its delivery key (per house;
    delivery scopes it to each address) and the record it is about. For CLOSED and
    SCHEDULED that is the record DTEK closed, and `then` the stabilization record in its
    place (SCHEDULED); `end_prev` is the estimated end before a move (MOVED). `forget` is
    the key a sent notice forgets: a closing and a return forget each other's, and a notice
    about a record in another's place forgets its closing, so the next one is told again."""

    news: DtekNews
    key: str
    record: DtekRecord
    end_prev: datetime | None = None
    then: DtekRecord | None = None
    forget: str | None = None


class ReminderKind(StrEnum):
    OFF = "off"  # an outage starts
    POSSIBLE = "possible"  # a possible outage starts
    ON = "on"  # power returns after an outage


@dataclass(frozen=True, slots=True)
class Reminder:
    """A change at the start of slot `slot` of `day`, `minutes` from now (rounded up).

    `until` is the end of an outage as "HH:MM" ("24:00" at midnight), or None when it is
    not known yet (the outage runs into an unpublished day) or the kind is not OFF.
    """

    kind: ReminderKind
    day: date
    slot: int
    minutes: int
    until: str | None = None

    def event_key(self, chat_id: int) -> str:
        return f"remind:{chat_id}:{self.day.isoformat()}:{self.slot}:{self.kind.value}"

    def text(self, t: Texts) -> str:
        """The reminder in the language of `t`."""
        if self.kind is ReminderKind.ON:
            return t.REMIND_ON.format(minutes=self.minutes)
        if self.kind is ReminderKind.POSSIBLE:
            return t.REMIND_POSSIBLE.format(minutes=self.minutes)
        if self.until is None:
            return t.REMIND_OFF_OPEN.format(minutes=self.minutes)
        return t.REMIND_OFF.format(minutes=self.minutes, end=self.until)


_UNKNOWN_DAY = (SlotState.UNKNOWN,) * SLOTS_PER_DAY


def reminder_windows(settings: UserSettings) -> dict[ReminderKind, int]:
    """How many minutes ahead the user wants each kind of reminder.

    An outage uses ``remind_off``, and so does a possible outage while
    ``remind_possible`` is on; power returning uses ``remind_on``. Kinds the user wants
    no reminder of (0 minutes, or possible outages turned off) are left out.
    """
    windows = {
        ReminderKind.OFF: settings.remind_off,
        ReminderKind.POSSIBLE: settings.remind_off if settings.remind_possible else 0,
        ReminderKind.ON: settings.remind_on,
    }
    return {kind: minutes for kind, minutes in windows.items() if minutes > 0}


def due_reminders(
    today: ScheduleDay | None,
    tomorrow: ScheduleDay | None,
    now: datetime,
    windows: Mapping[ReminderKind, int],
) -> list[Reminder]:
    """The reminders due at `now` for a user who wants each kind `windows[kind]` minutes
    ahead (`reminder_windows`); a kind that is missing or at 0 minutes is never due.

    `today` and `tomorrow` are the group's stored days for `now`'s Kyiv date and the next
    one; their slots run on as one sequence, so changes at midnight count too. A day that
    is missing, for another date, or not a published schedule (emergency, waiting …)
    counts as unknown: nothing is announced inside it, and an outage before it has no
    known end, so a run crossing midnight never promises power that tomorrow may not
    bring. A change is due when it is more than 0 and at most its kind's minutes away in
    real time.
    """
    local_today = now.astimezone(KYIV).date()
    dates = (local_today, local_today + timedelta(days=1))
    slots = _known_slots(today, dates[0]) + _known_slots(tomorrow, dates[1])
    found: list[Reminder] = []
    for i in range(1, len(slots)):
        kind = _transition(slots[i - 1], slots[i])
        if kind is None or windows.get(kind, 0) <= 0:
            continue
        day, slot = dates[i // SLOTS_PER_DAY], i % SLOTS_PER_DAY
        left = elapsed(now, slot_start_dt(day, slot))
        if not timedelta(0) < left <= timedelta(minutes=windows[kind]):
            continue
        until = _outage_end(slots, i) if kind is ReminderKind.OFF else None
        found.append(Reminder(kind, day, slot, math.ceil(left / timedelta(minutes=1)), until))
    return found


def _known_slots(day: ScheduleDay | None, expected: date) -> tuple[SlotState, ...]:
    if day is None or day.day != expected or day.status not in PUBLISHED_STATUSES:
        return _UNKNOWN_DAY
    return day.slots


def _transition(before: SlotState, after: SlotState) -> ReminderKind | None:
    if after is SlotState.OFF and before is not SlotState.OFF:
        return ReminderKind.OFF
    if after is SlotState.POSSIBLE and before not in (SlotState.OFF, SlotState.POSSIBLE):
        return ReminderKind.POSSIBLE
    if after is SlotState.ON and before is SlotState.OFF:
        return ReminderKind.ON
    return None


def _outage_end(slots: tuple[SlotState, ...], start: int) -> str | None:
    """Wall-clock end of the outage starting at `start`, or None if it is not known."""
    end = start
    while end < len(slots) and slots[end] is SlotState.OFF:
        end += 1
    if end == len(slots) or slots[end] is SlotState.UNKNOWN:
        return None
    if end == SLOTS_PER_DAY:
        return "24:00"
    hour, minute = divmod(slot_bounds(end % SLOTS_PER_DAY)[0], 60)
    return f"{hour:02d}:{minute:02d}"


class Notifier:
    """Turns schedule changes and emergency events into messages, and pins the schedule
    messages."""

    def __init__(
        self, bot: Bot, repo: Repo, pinned: PinnedManager, admin_chat_id: int | None = None
    ) -> None:
        self._bot = bot
        self._repo = repo
        self._pinned = pinned
        self._admin_chat_id = admin_chat_id

    async def schedule_changed(
        self, old: ScheduleDay | None, new: ScheduleDay, now: datetime | None = None
    ) -> None:
        """A stored day changed from `old` (None: nothing stored before) to `new`.

        Matches `svitlo.bot.services.ChangeHandler`, which reports one change at a time;
        see `schedule_changes`.
        """
        await self.schedule_changes([(old, new)], now)

    async def schedule_changes(
        self,
        changes: Sequence[tuple[ScheduleDay | None, ScheduleDay]],
        now: datetime | None = None,
    ) -> None:
        """Stored days changed, each from `old` (None: nothing stored before) to `new`;
        one fetch's changes are one batch.

        A change to today reaches the addresses of the group whose users want it
        (`_today_notice`): the part of the day still ahead changed, or YASNO's emergency
        status started or ended. Tomorrow's schedule is sent when it is published and on
        every later change (`_tomorrow_notice`) to users who get it at once; each gets
        the heading in their own language, under one delivery key. Addresses with their
        notifications off get nothing. Every address of the group that gets no message
        has its pinned message brought up to date. Other days send nothing.
        """
        now = now or now_kyiv()
        today = now.astimezone(KYIV).date()
        touched: dict[int, Recipient] = {}  # every address of a changed group, by id
        items: list[_Item] = []
        for old, new in changes:
            if new.day not in (today, today + timedelta(days=1)):
                continue
            recipients = await self._repo.recipients(new.group_key)
            for r in recipients:
                touched.setdefault(r.address.id, r)
            notify = [r for r in recipients if r.address.notify]
            if new.day == today:
                if notify:
                    days = await self._shown(new, now)
                    for r in notify:
                        notice = _today_notice(old, new, now, r.settings)
                        if notice is not None:
                            items.append(_Item(r, notice, days))
                continue
            news = _tomorrow_notice(old, new)
            instant = [r for r in notify if effective_tomorrow(r.settings) is TomorrowMode.INSTANT]
            if news is None or not instant:  # nothing to announce; the pins may still change
                continue
            key = tomorrow_event_key(new)
            days = await self._shown(new, now)
            for r in instant:
                t = tx(lang_of(r.settings))
                heading = (
                    t.TOMORROW_PUBLISHED if news is _Tomorrow.PUBLISHED else t.TOMORROW_CHANGED
                )
                items.append(_Item(r, _Notice(key, heading, PinKind.TOMORROW, retry=True), days))
        sent = await self._deliver_all(items, now)
        lift = [item.recipient.address.chat_id for item in sent]
        reached = {item.recipient.address.id for item in sent}
        for address_id, r in touched.items():
            if address_id not in reached and await self._refresh_pinned(r.address, now):
                lift.append(r.address.chat_id)
        await self._lift(lift, now)

    async def emergency(self, event: EmergencyEvent, now: datetime | None = None) -> None:
        """Announce an emergency event from the DTEK channel to the addresses whose users
        want emergency messages, each address once.

        Kyiv-wide events reach every address. Events for one bank reach the addresses on
        that bank, and addresses whose bank is unknown with conditional wording and
        buttons to set that address's bank, so nobody misses one silently. A Kyiv-wide
        start or end shares its key with YASNO's group emergency status of today
        (`emergency_day_keys`), so each address hears the news once. An unclear Kyiv-wide
        status reads the same for every address, so it goes once per chat, untagged.

        A start shows today's schedule of the address's group as suspended, with its
        planned schedule (`pinned.as_emergency`); an end shows the schedule as stored. Both
        are pinned, as what the pins show while the emergency is in force (`_deliver`). A
        start rings through quiet hours for users who want that. Conditional messages carry
        no schedule (the condition may not hold) and are not pinned, so their bank buttons
        stay; the same goes for an unclear status, which is no news about the schedule.
        """
        now = now or now_kyiv()
        bank = _SCOPE_BANK.get(event.scope)
        key, opposite = _emergency_keys(event, now)
        started = event.kind is EventKind.ON
        unclear = event.kind is EventKind.UNCLEAR
        today = now.astimezone(KYIV).date()
        shown: dict[str, tuple[ShownDays, ShownDays]] = {}  # by group: (in the message, stored)
        told: set[int] = set()  # chats told of an unclear Kyiv-wide status
        items: list[_Item] = []
        for r in await self._repo.recipients():
            address, settings = r.address, r.settings
            if not (address.notify and settings.notify_emergency):
                continue
            t = tx(lang_of(settings))
            if bank is None and unclear:
                if address.chat_id not in told:
                    told.add(address.chat_id)
                    text = _emergency_text(event, None, t)
                    silent = silent_for(settings, now)
                    await self._send(address.chat_id, key, text, now=now, silent=silent)
                continue
            if bank is not None and address.bank not in (bank, None):
                continue
            unknown_bank = bank is not None and address.bank is None
            heading = _emergency_text(event, bank if unknown_bank else None, t)
            notice = _Notice(key, heading, PinKind.EMERGENCY, forget=opposite, urgent=started)
            if unknown_bank:
                markup = keyboards.notice_bank_choice(t, address.id)
                items.append(_Item(r, notice, markup=markup))
                continue
            if unclear:
                items.append(_Item(r, notice))
                continue
            group = address.group_key
            if group not in shown:
                days = await shown_days(self._repo, group, today)
                shown[group] = (as_emergency(days) if started else days, days)
            in_message, stored = shown[group]
            # Pinned as `refresh` shows the stored days: under the emergency once its state
            # is stored (the jobs store it first), else as they are, so that `refresh` keeps
            # the emergency view until they change.
            items.append(_Item(r, notice, in_message, basis=stored))
        sent = await self._deliver_all(items, now)
        await self._lift([i.recipient.address.chat_id for i in sent if i.days is not None], now)

    async def district_accident(
        self, found: Classification, post: Post, now: datetime | None = None
    ) -> None:
        """Announce a DTEK accident post (`Kind.DISTRICT_ACCIDENT`) to the addresses it
        concerns, of users who want it.

        An address's districts come from its street (`lookup_bank`), else from its bank,
        else all of Kyiv. Addresses whose districts are all named get a plain message,
        addresses with only some named a conditional one, each address its own; a post
        naming every district is one Kyiv-wide message per chat, untagged. Accidents in
        the user's districts and city-wide ones are separate settings; both ring through
        quiet hours for users who want emergencies with sound. Accidents are never pinned.
        """
        now = now or now_kyiv()
        city_wide = found.districts >= _ALL_DISTRICTS
        key = f"acc:{post.id}"
        told: set[int] = set()  # chats told of a city-wide accident
        items: list[_Item] = []
        for r in await self._repo.recipients():
            address, settings = r.address, r.settings
            wanted = (
                settings.notify_accident_city if city_wide else settings.notify_accident_district
            )
            if not (address.notify and wanted):
                continue
            t = tx(lang_of(settings))
            if city_wide:
                if address.chat_id not in told:
                    told.add(address.chat_id)
                    silent = silent_for(settings, now, urgent=True)
                    await self._send(address.chat_id, key, t.ACCIDENT_CITY, now=now, silent=silent)
                continue
            text = _accident_text(found, address, t)
            if text is not None:
                items.append(_Item(r, _Notice(key, text, urgent=True)))
        await self._deliver_all(items, now)

    async def dtek_changes(
        self, changes: Sequence[DtekChange], now: datetime | None = None, *, retried: int = 0
    ) -> list[DtekChange]:
        """Tell the addresses of each house what the DTEK poller's queued record `changes`
        mean (`dtek_notices`), each address once per notice, in its recipient's language;
        returns the changes to hand in again on a later call, in order.

        Addresses with their notifications off get none. Notices are text only, never
        pinned, and ring as usual: silent in quiet hours, whatever the emergency sound
        setting. One call's notices to a chat ring once, its primary address last. A closing
        reads the plan of the address's group now (`power.plan_now`), suspended while a
        channel-announced emergency covers the address (`pinned.emergency_covers`). Then
        every address of the changes, muted or not, has its pinned message brought up to
        date, as what it shows of DTEK may have changed; the notices themselves lift nothing,
        only a pin sent anew (one that could not be edited) puts its chat's primary back on
        top.

        Delivery is at least once: a send that fails for a passing reason (a network or
        server error, flood control that lasts) forgets its mark, and its change (both halves
        of a replacement) is returned, unless a later notice about the same house in
        `changes` supersedes it (told late, it would land after the newer news). A message
        Telegram rejects, or a blocked bot, keeps its mark and is not returned. Addresses
        that got a notice keep its mark, so handing a change in again tells only those that
        did not.

        The first `retried` changes are ones handed in again. Such a change is dropped when
        a later notice about its house is in `changes`: its news is stale by now, and that
        notice tells the addresses it missed what holds now.
        """
        now = now or now_kyiv()
        today = now.astimezone(KYIV).date()
        recipients: dict[int, Recipient | None] = {}  # every address of the changes, in order
        for change in changes:
            for address_id in change.address_ids:
                if address_id not in recipients:
                    recipients[address_id] = await self._repo.get_recipient(address_id)
        told = [(at, group, notice) for at, group, notice in _told(changes) if notice is not None]
        houses = [group[0].address_ids for _, group, _ in told]
        last = {house: index for index, house in enumerate(houses)}  # each house's last notice
        plans: dict[tuple[str, bool], PlanNow] = {}  # by group and channel emergency
        emergencies: list[EmergencyRecord] | None = None  # read once a closing needs them
        entries: list[tuple[int, _Item]] = []  # (index in `told`, item)
        for index, (at, group, notice) in enumerate(told):
            if at < retried and last[houses[index]] != index:
                continue  # handed in again, and newer news of its house follows
            for address_id in group[0].address_ids:
                r = recipients[address_id]
                if r is None or not r.address.notify:
                    continue
                plan = None
                if notice.news is DtekNews.CLOSED:
                    if emergencies is None:
                        emergencies = await self._repo.all_emergency_states()
                    covered = emergency_covers(emergencies, r.address.bank)
                    key = (r.address.group_key, covered)
                    if key not in plans:
                        days = await shown_days(self._repo, r.address.group_key, today)
                        days = as_emergency(days) if covered else days
                        plans[key] = plan_now(
                            days.today,
                            days.planned_today,
                            now,
                            tomorrow=days.tomorrow,
                            planned_tomorrow=days.planned_tomorrow,
                        )
                    plan = plans[key]
                text = dtek_text(notice, plan, now, tx(lang_of(r.settings)))
                sent_as = _Notice(
                    notice.key, text, forget=notice.forget, retry=True, keep_rejected=True
                )
                entries.append((index, _Item(r, sent_as)))
        outcomes = await self._deliver_each([item for _, item in entries], now)
        failed = {
            index
            for (index, _), outcome in zip(entries, outcomes, strict=True)
            if outcome is _Outcome.FAILED
        }
        lift = [
            r.address.chat_id
            for r in recipients.values()
            if r is not None and await self._refresh_pinned(r.address, now)
        ]
        await self._lift(lift, now)
        return [
            change
            for index in sorted(failed)
            if last[houses[index]] == index  # not superseded
            for change in told[index][1]
        ]

    async def remind(self, due: Iterable[tuple[Recipient, Reminder]], now: datetime) -> int:
        """Send each reminder about its address once, in the language and quiet hours of
        the recipient's settings; a failed send is retried on a later call. Returns how
        many were sent.

        One call's reminders to a chat ring once (`_deliver_all`). Addresses with their
        notifications off get none.
        """
        items = [
            _Item(
                r,
                _Notice(
                    reminder.event_key(r.address.chat_id),
                    reminder.text(tx(lang_of(r.settings))),
                    retry=True,
                ),
            )
            for r, reminder in due
            if r.address.notify
        ]
        return len(await self._deliver_all(items, now))

    async def digest(
        self, recipients: Sequence[Recipient], day: date, at: time, now: datetime | None = None
    ) -> int:
        """Send the scheduled digest the user set for `at` on `day` (Kyiv) once to each of
        the chat's `recipients` (its addresses with notifications on; others are skipped);
        returns how many were sent now. The jobs decide when it is due
        (`prefs.due_digest`).

        Each shows today's schedule of its address's group as of `now` in the user's look,
        with the planned schedule while there are emergency shutdowns. Tomorrow follows
        only for users who get tomorrow's schedule with their digests
        (`effective_tomorrow`), and only when a schedule message would show it (published,
        or an emergency with a known plan). Each is pinned instead of its address's
        previous one, the primary's last, and goes silently during quiet hours; a failed
        send forgets its mark, so a later call retries it.
        """
        now = now or now_kyiv()
        today = now.astimezone(KYIV).date()
        hhmm = f"{at:%H:%M}"
        shown: dict[str, ShownDays] = {}
        items: list[_Item] = []
        for r in recipients:
            address, settings = r.address, r.settings
            if not address.notify:
                continue
            if address.group_key not in shown:
                shown[address.group_key] = await shown_days(self._repo, address.group_key, today)
            days = shown[address.group_key]
            if effective_tomorrow(settings) is not TomorrowMode.DIGEST:
                days = replace(days, tomorrow=None, planned_tomorrow=None)
            notice = _Notice(
                f"digest:{address.chat_id}:{day.isoformat()}:{hhmm}",
                tx(lang_of(settings)).DIGEST_HEADING.format(time=hhmm),
                PinKind.DIGEST,
                retry=True,
            )
            items.append(_Item(r, notice, days))
        sent = await self._deliver_all(items, now)
        await self._lift([item.recipient.address.chat_id for item in sent], now)
        return len(sent)

    async def group_changed(
        self, recipient: Recipient, old_group: str, today: ScheduleDay, now: datetime
    ) -> None:
        """Tell the user an address moved to another group, with that group's schedule;
        the message is pinned instead of the address's previous one.

        `recipient.address` is the stored address with the new group, `today` that
        group's day. It is sent whatever the settings, as it explains why the schedule
        changed, unless the address has its notifications off: then only its pinned
        message follows.
        """
        address = recipient.address
        sent: list[_Item] = []
        if address.notify:
            heading = tx(lang_of(recipient.settings)).GROUP_CHANGED.format(
                old=html.escape(old_group), new=html.escape(address.group_key)
            )
            notice = _Notice(
                f"group:{old_group}:{address.group_key}:{now.isoformat()}", heading, PinKind.GROUP
            )
            days = await self._shown(today, now)
            sent = await self._deliver_all([_Item(recipient, notice, days)], now)
        if sent or await self._refresh_pinned(address, now):
            await self._lift([address.chat_id], now)

    async def announce(self, chat_id: int, now: datetime | None = None) -> bool:
        """Tell the user once, silently, that the bot was updated (`Texts.ANNOUNCE_PLAN6`);
        True if it was sent now.

        It carries the reply keyboard: a user's keyboard changes only with a message that
        carries one, and keyboards from before lack «📍 Адреса». Both are in the user's
        language. It is no schedule message, so it is never pinned. A failed send forgets
        its mark, so a later call retries it; a chat that blocked the bot keeps it and is
        not tried again.
        """
        t = tx(lang_of(await self._repo.get_user_settings(chat_id)))
        message = await self._send(
            chat_id,
            ANNOUNCE_KEY,
            t.ANNOUNCE_PLAN6,
            keyboards.main_menu(t),
            now,
            silent=True,
            remove_on_failure=True,
        )
        return message is not None

    async def source_stale(
        self,
        source: str,
        since: datetime,
        now: datetime,
        error: str | None,
        *,
        ever_ok: bool = True,
    ) -> None:
        """Alert the admin that `source` has had no successful answer since `since`.

        `ever_ok=False` means it never answered since the bot started (at `since`). The
        alert is in the admin chat's language: Ukrainian while it has none (e.g. a group).
        """
        minutes = int(elapsed(since, now).total_seconds() // 60)
        if self._admin_chat_id is None:
            log.warning("Source %s stale for %d min (no ADMIN_CHAT_ID): %s", source, minutes, error)
            return
        t = tx(lang_of(await self._repo.get_user_settings(self._admin_chat_id)))
        when = f"{since.astimezone(KYIV):%d.%m %H:%M}" if ever_ok else t.ADMIN_NEVER_OK
        text = t.ADMIN_SOURCE_STALE.format(
            source=html.escape(t.SOURCE_NAMES.get(source, source)),
            minutes=minutes,
            since=when,
            error=html.escape((error or t.ADMIN_NO_ERROR)[:MAX_ERROR_CHARS]),
        )
        await self._send(
            self._admin_chat_id, f"stale:{source}:{since.isoformat()}", text, now=now, silent=False
        )

    async def _shown(self, day: ScheduleDay, now: datetime) -> ShownDays:
        """What a schedule message about `day` shows: the stored days of its group, as
        the pinned message shows them (`shown_days`), with `day` itself as today's or
        tomorrow's schedule."""
        today = now.astimezone(KYIV).date()
        days = await shown_days(self._repo, day.group_key, today)
        if day.day == today:
            return replace(days, today=day)
        if day.day == today + timedelta(days=1):
            return replace(days, tomorrow=day)
        return days

    async def _deliver_all(self, items: Iterable[_Item], now: datetime) -> list[_Item]:
        """Send each item once to its address (`_deliver_each`); the items sent now."""
        batch = list(items)
        outcomes = await self._deliver_each(batch, now)
        return [
            item for item, outcome in zip(batch, outcomes, strict=True) if outcome is _Outcome.SENT
        ]

    async def _deliver_each(self, items: Sequence[_Item], now: datetime) -> list[_Outcome]:
        """Send each item once to its address; what became of each, in the order of `items`.

        The items of a chat go highest position first, so its primary address comes last
        (items of one address keep their order), and only the last of them rings: the
        others are silent. All of a chat's items are claimed first, so the last new one
        rings even when the primary's was delivered before; an item's `forget` leaves the
        marks claimed for its batch's later items alone. The last one rings through quiet
        hours as an urgent message (`silent_for`) when any claimed item of the chat is
        urgent, e.g. an emergency start followed by tomorrow's schedule.

        Claims follow the items' order, as their sends would: an item whose mark is there
        already, but forgotten by an earlier claimed item once that one is sent, is claimed
        after it (`_Claim.after`) and sent only if that one was. So a closing told before,
        a return and the closing again all reach the chat, and the closing again stays back
        when the return could not be sent. An exception that is no Telegram answer (the
        database, a cancellation) releases the claims of the chat's items not sent yet
        (`_release`) before it propagates.
        """
        outcomes = [_Outcome.DUPLICATE] * len(items)
        chats: dict[int, list[int]] = {}
        for i, item in enumerate(items):
            chats.setdefault(item.recipient.address.chat_id, []).append(i)
        for chat_id, batch in chats.items():
            batch.sort(key=lambda i: -items[i].recipient.address.position)
            claims: list[_Claim] = []
            try:
                forgotten: dict[str, int] = {}  # scoped key -> the claimed item forgetting it
                for i in batch:
                    notice, address_id = items[i].notice, items[i].recipient.address.id
                    key = address_key(notice.key, address_id)
                    if await self._repo.mark_delivered(key, chat_id, now):
                        claims.append(_Claim(i, key))
                    elif key in forgotten:
                        claims.append(_Claim(i, key, after=forgotten[key]))
                    else:
                        log.debug("Event %s already delivered to chat %s", key, chat_id)
                        continue
                    if notice.forget is not None:
                        forgotten[address_key(notice.forget, address_id)] = i
                urgent = any(items[c.index].notice.urgent for c in claims)  # settings: per chat
                for n, claim in enumerate(claims):
                    if claim.after is not None and outcomes[claim.after] is not _Outcome.SENT:
                        continue  # the mark is still that of the news told before
                    outcomes[claim.index] = await self._deliver(
                        items[claim.index],
                        now,
                        quiet=n < len(claims) - 1,
                        urgent=urgent,
                        keep={c.key for c in claims[n + 1 :]},
                    )
            except BaseException:
                await self._release(chat_id, claims, outcomes)
                raise
        return outcomes

    async def _release(
        self, chat_id: int, claims: Sequence[_Claim], outcomes: Sequence[_Outcome]
    ) -> None:
        """Forget the marks of `claims` whose items an exception stopped before they were
        sent (their outcome is still DUPLICATE), so a later call sends them; at least once,
        so the item being sent when it struck counts as not sent. A mark held after an item
        that was not sent (`_Claim.after`) stays: it is still that of the news told before.
        A mark that cannot be forgotten is logged by the error's type."""
        for claim in claims:
            if outcomes[claim.index] is not _Outcome.DUPLICATE:
                continue  # sent, failed, rejected or blocked: `_deliver` settled its mark
            if claim.after is not None and outcomes[claim.after] is not _Outcome.SENT:
                continue
            try:
                await self._repo.unmark_delivered(claim.key, chat_id)
            except Exception as exc:  # the original error propagates all the same
                log.warning("Delivery mark not released: %s", type(exc).__name__)

    async def _deliver(
        self,
        item: _Item,
        now: datetime,
        *,
        quiet: bool = False,
        urgent: bool = False,
        keep: Collection[str] = (),
    ) -> _Outcome:
        """Send one item, already claimed by `_deliver_each`: SENT, BLOCKED, FAILED or
        REJECTED.

        With `days` the heading tops that schedule in the user's look, with DTEK's line of
        the address (its stored row, `ShownDays.with_dtek`) and suspended while a
        channel-announced emergency covers the address (`pinned.under_emergency`), and the
        message is pinned instead of the address's previous one, as showing `basis` the same
        way: the pin's hash is of what the message shows, so the next refresh edits nothing.
        A tomorrow notice shows tomorrow first, the day it is about; the pinned manager keeps
        that order from its `kind`. Without, the heading goes alone (with `markup`) and is
        not pinned: a pinned message loses its buttons on the next edit. Either way the
        address's name line comes first in a chat with 2 or more addresses. `quiet` sends it
        silently whatever the settings; otherwise it counts as urgent if its notice is or
        `urgent` says so (the batch it rings for has one). A FAILED send of a notice with
        `retry` forgets its mark, and so does a REJECTED one unless the notice has
        `keep_rejected`. A sent notice forgets its `forget` mark unless that is in `keep`
        (claimed for a later item of the batch).
        """
        recipient, notice = item.recipient, item.notice
        address, settings = recipient.address, recipient.settings
        lang = lang_of(settings)
        tag = address_tag(address, recipient.siblings, lang)
        days = basis = None
        if item.days is not None:
            row = await self._repo.dtek_status(address.id)
            emergencies = await self._repo.all_emergency_states()
            days = under_emergency(item.days.with_dtek(row), address.bank, emergencies)
            if item.basis is not None:
                basis = under_emergency(item.basis.with_dtek(row), address.bank, emergencies)
            else:
                basis = days
            text = days.message(
                notice.heading,
                format_address(address),
                now,
                style=style_for(settings),
                updated_at=days.fetched_at,
                tag=tag,
                tomorrow_first=notice.kind is PinKind.TOMORROW,
            )
        else:
            text = tagged(notice.heading, tag)
        key = address_key(notice.key, address.id)
        silent = True if quiet else silent_for(settings, now, urgent=notice.urgent or urgent)
        message = await self._post(address.chat_id, key, text, item.markup, silent=silent)
        if isinstance(message, _Outcome):
            rejected = message is _Outcome.REJECTED and not notice.keep_rejected
            if notice.retry and (message is _Outcome.FAILED or rejected):
                await self._repo.unmark_delivered(key, address.chat_id)
            return message
        if notice.forget is not None:
            forget = address_key(notice.forget, address.id)
            if forget not in keep:
                await self._repo.unmark_delivered(forget, address.chat_id)
        if basis is not None and notice.kind is not None:
            await self._pinned.adopt(
                address.chat_id,
                message.message_id,
                notice.heading,  # untagged: the pinned manager adds the name line itself
                notice.kind,
                now,
                shown=basis,
                lang=lang,  # what `notice` and the body were rendered in
                address_id=address.id,
            )
        return _Outcome.SENT

    async def _refresh_pinned(self, address: Address, now: datetime) -> bool:
        """`PinnedManager.refresh` of an address that has a pinned message already; True
        if it sent a new one. Telegram errors are logged.

        An address without one gets its first from the jobs' refresh or with its own
        reply. Sending it from here could duplicate that reply, e.g. the schedule message
        of an address being saved, whose forced fetch reports its changes here.
        """
        if await self._repo.get_pin(address.id) is None:
            return False
        try:
            return await self._pinned.refresh(address.chat_id, now, address_id=address.id)
        except TelegramForbiddenError:
            log.debug(
                "Pinned message for chat %s (address %s) not updated: the bot is blocked",
                address.chat_id,
                address.id,
            )
        except TelegramAPIError as exc:
            log.warning(
                "Pinned message for chat %s not updated (address %s): %s",
                address.chat_id,
                address.id,
                exc,
            )
        return False

    async def _lift(self, chat_ids: Iterable[int], now: datetime) -> None:
        """Put each chat's primary pin back on top (`PinnedManager.lift`), once per chat;
        errors are logged. A no-op for a chat whose primary is on top already."""
        for chat_id in dict.fromkeys(chat_ids):
            try:
                await self._pinned.lift(chat_id, now)
            except TelegramForbiddenError:
                log.debug("Primary pin of chat %s not lifted: the bot is blocked", chat_id)
            except (TelegramAPIError, ClientDecodeError) as exc:  # the latter: not JSON
                log.warning(
                    "Primary pin of chat %s not lifted: %s", chat_id, str(exc)[:MAX_ERROR_CHARS]
                )

    async def _send(
        self,
        chat_id: int,
        event_key: str,
        text: str,
        markup: InlineKeyboardMarkup | ReplyKeyboardMarkup | None = None,
        now: datetime | None = None,
        *,
        silent: bool | None = None,
        remove_on_failure: bool = False,
    ) -> Message | None:
        """Send one event to one chat unless it already got it; the sent message, or None
        if nothing was sent.

        `silent=None` sends silently when `now` falls in the chat's quiet hours; pass
        False for admin alerts, which always ring. With `remove_on_failure` a send that
        fails for any reason but a blocked bot forgets its delivery mark, so the same
        event can be retried later; a chat that blocked the bot keeps the mark.
        """
        now = now or now_kyiv()
        if not await self._repo.mark_delivered(event_key, chat_id, now):
            log.debug("Event %s already delivered to chat %s", event_key, chat_id)
            return None
        if silent is None:
            silent = silent_for(await self._repo.get_user_settings(chat_id), now)
        message = await self._post(chat_id, event_key, text, markup, silent=silent)
        if message in (_Outcome.FAILED, _Outcome.REJECTED) and remove_on_failure:
            await self._repo.unmark_delivered(event_key, chat_id)
        return None if isinstance(message, _Outcome) else message

    async def _post(
        self,
        chat_id: int,
        event_key: str,
        text: str,
        markup: InlineKeyboardMarkup | ReplyKeyboardMarkup | None,
        *,
        silent: bool,
    ) -> Message | _Outcome:
        """Send `text` to `chat_id`, its delivery mark left to the caller; the message, or
        why there is none: BLOCKED, FAILED (a passing trouble, `_transient`, or flood control
        past `MAX_ATTEMPTS` waits) or REJECTED (anything else Telegram answers, such as a Bad
        Request). `event_key` only names the event in the logs."""
        attempt = 1
        while True:
            try:
                return await self._bot.send_message(
                    chat_id,
                    text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                    disable_notification=True if silent else None,
                )
            except TelegramRetryAfter as exc:
                if attempt >= MAX_ATTEMPTS:
                    log.warning("Flood control: event %s not sent to chat %s", event_key, chat_id)
                    return _Outcome.FAILED
                attempt += 1
                log.warning("Flood control; retrying in %s s", exc.retry_after)
                await sleep(exc.retry_after)
            except TelegramForbiddenError:
                log.info("Chat %s blocked the bot; event %s skipped", chat_id, event_key)
                return _Outcome.BLOCKED
            except (TelegramAPIError, ClientDecodeError) as exc:  # the latter: not JSON
                error = str(exc)[:MAX_ERROR_CHARS]
                log.warning("Event %s not sent to chat %s: %s", event_key, chat_id, error)
                return _Outcome.FAILED if _transient(exc) else _Outcome.REJECTED


def _transient(exc: TelegramAPIError | ClientDecodeError) -> bool:
    """Whether a send that failed with `exc` may succeed when tried again: a network error,
    a server error, or an answer that is no JSON (a proxy's error page). Anything else
    Telegram answers refuses the message itself (a Bad Request, a message too large …)."""
    if isinstance(exc, TelegramEntityTooLarge):  # a network error by class; the text is at fault
        return False
    return isinstance(exc, TelegramNetworkError | TelegramServerError | ClientDecodeError)


def _today_notice(
    old: ScheduleDay | None, new: ScheduleDay, now: datetime, settings: UserSettings
) -> _Notice | None:
    """The message about today changing from `old` to `new` for a user with `settings`,
    or None for no message.

    With nothing stored before there is nothing to compare with: the pinned message is
    the first view of the day. YASNO's emergency status starting or ending is for users
    who want emergency messages; one who does not, but wants today's changes, hears of
    the end as a change of today's schedule. Otherwise the part of the day still ahead
    must have changed as the user sees it: with ❔ ranges hidden, a change of possible
    outages alone is none.
    """
    if old is None:
        return None
    t = tx(lang_of(settings))
    started = new.status is DayStatus.EMERGENCY
    changed_key = f"today:{new.group_key}:{new.day.isoformat()}:{day_hash(new)}"
    if started != (old.status is DayStatus.EMERGENCY):
        key, opposite = emergency_day_keys(new.day, started)
        if settings.notify_emergency:
            template = t.GROUP_EMERGENCY_ON if started else t.GROUP_EMERGENCY_OFF
            heading = template.format(group=html.escape(new.group_key))
            return _Notice(key, heading, PinKind.EMERGENCY, forget=opposite, urgent=started)
        if started or not wants_today_changes(settings):
            return None
        # The end, as a change of today: a later start that day must still be announced.
        return _Notice(changed_key, t.TODAY_CHANGED, PinKind.TODAY, forget=opposite)
    if not wants_today_changes(settings):
        return None
    seen = comparable if settings.show_possible else _without_possible_comparable
    if future_changed(seen(old), seen(new), now):
        return _Notice(changed_key, t.TODAY_CHANGED, PinKind.TODAY)
    return None


def _without_possible_comparable(day: ScheduleDay) -> ScheduleDay:
    """`comparable` of `day` as a user who hides ❔ ranges sees it."""
    return comparable(without_possible(day))


class _Tomorrow(StrEnum):
    """What a message about tomorrow's schedule tells (`_tomorrow_notice`)."""

    PUBLISHED = "published"
    CHANGED = "changed"


def _tomorrow_notice(old: ScheduleDay | None, new: ScheduleDay) -> _Tomorrow | None:
    """What the message about tomorrow changing from `old` to `new` tells, or None.

    Published (SCHEDULE_APPLIES or NO_OUTAGES) after nothing, WAITING or anything else
    unpublished → PUBLISHED; published → published with other content → CHANGED.
    An unpublished `new` sends nothing: WAITING is no news, and an emergency is announced
    by the emergency path.
    """
    if new.status not in PUBLISHED_STATUSES:
        return None
    if old is None or old.status not in PUBLISHED_STATUSES:
        return _Tomorrow.PUBLISHED
    if day_hash(comparable(old)) != day_hash(comparable(new)):
        return _Tomorrow.CHANGED
    return None


def _emergency_keys(event: EmergencyEvent, now: datetime) -> tuple[str, str | None]:
    """(event key, key to forget once sent) of a channel emergency event.

    A Kyiv-wide start or end uses the shared day keys of `now`'s Kyiv date (an end may
    come the day after the start); other events have their own key.
    """
    if event.scope is Scope.KYIV and event.kind is not EventKind.UNCLEAR:
        return emergency_day_keys(now.astimezone(KYIV).date(), event.kind is EventKind.ON)
    return f"em:{event.scope.value}:{event.started_at.isoformat()}:{event.kind.value}", None


def _accident_text(found: Classification, address: Address, t: Texts) -> str | None:
    """The accident message for `address` in the language of `t`, or None if the post
    does not concern it."""
    candidates = frozenset(lookup_bank(address.street_label).districts)
    if not candidates:
        candidates = _BANK_DISTRICTS[address.bank] if address.bank else _ALL_DISTRICTS
    named = candidates & found.districts
    if not named:
        return None
    if named != candidates:
        template = t.ACCIDENT_IF
    else:
        template = t.ACCIDENT_YOURS_PARTIAL if found.partial else t.ACCIDENT_YOURS
    return template.format(districts=_district_names(named, t))


def _district_names(districts: frozenset[str], t: Texts) -> str:
    """«Дарницький, Дніпровський р-ны» in the canonical order of `DISTRICTS`: the names
    stay Ukrainian in every language, the suffix is `t`'s."""
    names = [d for d in DISTRICTS if d in districts]
    template = t.DISTRICT if len(names) == 1 else t.DISTRICTS
    return template.format(names=html.escape(", ".join(names), quote=False))


def _emergency_templates(kind: EventKind, t: Texts) -> tuple[str, str]:
    """(template for users on the bank or city-wide, template for an unknown bank)."""
    match kind:
        case EventKind.ON:
            return t.EMERGENCY_ON, t.EMERGENCY_ON_IF_BANK
        case EventKind.OFF:
            return t.EMERGENCY_OFF, t.EMERGENCY_OFF_IF_BANK
        case EventKind.UNCLEAR:
            return t.EMERGENCY_UNCLEAR, t.EMERGENCY_UNCLEAR_IF_BANK
        case _:
            assert_never(kind)


def _emergency_text(event: EmergencyEvent, unknown_bank: Bank | None, t: Texts) -> str:
    """The message for `event` in the language of `t`; `unknown_bank` is the event's bank
    for a user without one."""
    plain, conditional = _emergency_templates(event.kind, t)
    started = event.started_at.astimezone(KYIV)
    date = t.DATE.format(day=started.day, month=t.MONTHS_GENITIVE[started.month - 1])
    fields = {
        "where": t.EMERGENCY_WHERE[event.scope.value],
        "when": t.EMERGENCY_WHEN.format(date=date, time=f"{started:%H:%M}"),
    }
    if unknown_bank is None:
        return plain.format(**fields)
    text = conditional.format(**fields, bank=t.BANK_PREPOSITIONAL[unknown_bank])
    return f"{text}\n\n{t.BANK_UNKNOWN_HINT}"


# --- DTEK notices -----------------------------------------------------------------------


def dtek_notices(changes: Sequence[DtekChange]) -> list[tuple[tuple[int, ...], DtekNotice]]:
    """The notices of the DTEK poller's queued `changes`, in order, each with the address
    ids of its house; a change that tells nothing is left out.

    - OPEN of a record that is no stabilization one: OPENED (key ``:open``).
    - CHANGED or REOPENED (the same start again): another class is a new CAUSE, and within
      one class an estimated end moved by `DTEK_MOVE_MIN` or more, both ends known, is
      MOVED (both keyed ``:eta:`` with the end and the class, so each pair is told once). A
      stabilization record turning into another one is OPENED, as nobody was told of it;
      a record turning into a stabilization one is SCHEDULED.
    - REOPENED of a record DTEK had closed (the house's phase before it): REOPENED,
      whatever the end (key ``:reopened``), as its closing said power should be back. It
      forgets the closing's mark and a closing forgets the return's, so each next one is
      told again. A stabilization record tells nothing, and a record that was one when DTEK
      closed it is OPENED, as nobody was told of it.
    - CLOSED of a record that is no stabilization one: CLOSED (key ``:closed``).
    - EXPIRED: nothing; such a record often comes back with a new end.
    - A record replaced in one answer, the CLOSED and OPEN halves queued one after the
      other for the same addresses, is one notice, never «closed»: by the new record as
      above.

    A notice about a record in another's place (a replacement, or after a stabilization
    record: OPENED, CAUSE or MOVED) is keyed by the pair, ``{start}:after:{held start}``, and
    forgets the record's ``:closed`` mark, so its closing is told again; SCHEDULED is keyed
    ``{held start}:scheduled:{its start}``. So a record that comes back after a scheduled
    outage in its place is told, and a flip-flop between the same two records is told once
    each way. Keys name the record by its start in UTC and go through `address_key` on
    delivery.
    """
    return [
        (group[0].address_ids, notice) for _, group, notice in _told(changes) if notice is not None
    ]


def dtek_text(notice: DtekNotice, plan: PlanNow | None, now: datetime, t: Texts) -> str:
    """The text of `notice` at `now` in the language of `t`. `plan` is the plan of the
    address's group now (`power.plan_now`), which only a closing reads; None is unknown."""
    record = notice.record
    match notice.news:
        case DtekNews.OPENED:
            return t.DTEK_OPENED.format(
                reason=capitalized(_dtek_reason(record, t)),
                start=clock_text(record.start, now, t),
                eta=_dtek_eta(record, now, t),
            )
        case DtekNews.MOVED:
            if notice.end_prev is None:
                raise ValueError("a move needs the estimated end before it")
            return t.DTEK_MOVED.format(
                eta=_dtek_eta(record, now, t), before=clock_text(notice.end_prev, now, t)
            )
        case DtekNews.CAUSE:
            return t.DTEK_CAUSE.format(
                reason=_dtek_reason(record, t), eta=_dtek_eta(record, now, t)
            )
        case DtekNews.CLOSED | DtekNews.SCHEDULED:
            what = t.DTEK_CLOSED_WHAT[_class_key(record)].format(
                start=clock_text(record.start, now, t)
            )
            until = ""
            if plan is not None and plan.until is not None:
                until = Texts.POWER_UNTIL.format(time=clock_text(plan.until, now, t))
            then = notice.then
            eta = _dtek_eta(then, now, t) if then is not None else ""
            closing = "stabilization" if notice.news is DtekNews.SCHEDULED else _closing(plan)
            return t.DTEK_CLOSED[closing].format(what=what, until=until, eta=eta)
        case DtekNews.REOPENED:
            return t.DTEK_REOPENED.format(
                what=t.DTEK_REOPENED_WHAT[_class_key(record)], eta=_dtek_eta(record, now, t)
            )
        case _:
            assert_never(notice.news)


def _told(
    changes: Sequence[DtekChange],
) -> Iterator[tuple[int, tuple[DtekChange, ...], DtekNotice | None]]:
    """The changes in order, each with its index in `changes` and its notice (None: it
    tells nothing); the two halves of a record replaced in one answer go together, at the
    first one's index, as one notice (`dtek_notices`)."""
    i = 0
    while i < len(changes):
        change = changes[i]
        following = changes[i + 1] if i + 1 < len(changes) else None
        if following is not None and _halves(change, following):
            old, new = change.transition.record, following.transition.record
            yield i, (change, following), _successor(old, new, old.end_est, replaced=True)
            i += 2
        else:
            yield i, (change,), _dtek_notice(change)
            i += 1


def _halves(closed: DtekChange, opened: DtekChange) -> bool:
    """Whether two queued changes are the halves of one house's record replaced in one
    answer."""
    return (
        closed.replaced
        and opened.replaced
        and closed.transition.change is Change.CLOSED
        and opened.transition.change is Change.OPEN
        and closed.address_ids == opened.address_ids
    )


def _dtek_notice(change: DtekChange) -> DtekNotice | None:
    """The notice of one change on its own (`dtek_notices`)."""
    transition = change.transition
    record = transition.record
    scheduled = record.outage_class is OutageClass.STABILIZATION
    held = change.before.record or record  # the same start, maybe another class
    match transition.change:
        case Change.OPEN | Change.CLOSED if scheduled:
            return None
        case Change.OPEN if change.before.record is not None:
            # After another record of the house (closed, or the old half of a replacement):
            # keyed by the pair, so a record listed again after another's closing is told.
            previous = change.before.record
            after = _after_key(record, previous)
            return DtekNotice(DtekNews.OPENED, after, record, forget=_closed_key(record))
        case Change.OPEN:
            return DtekNotice(DtekNews.OPENED, _dtek_key(record, "open"), record)
        case Change.CLOSED:
            closed, back = _closed_key(record), _reopened_key(record)
            return DtekNotice(DtekNews.CLOSED, closed, record, forget=back)
        case Change.REOPENED if change.before.phase is Phase.CLOSED:
            return _back(held, record)
        case Change.CHANGED | Change.REOPENED:
            return _successor(held, record, transition.end_prev, replaced=False)
        case Change.EXPIRED:
            return None
        case _:
            assert_never(transition.change)


def _back(closed: DtekRecord, record: DtekRecord) -> DtekNotice | None:
    """The notice of `record` listed again after DTEK closed it (`closed`, the same start)."""
    if record.outage_class is OutageClass.STABILIZATION:
        return None  # a scheduled outage: its closing was told already, if anyone was
    closing = _closed_key(record)
    if closed.outage_class is OutageClass.STABILIZATION:  # nobody was told of that one
        return DtekNotice(DtekNews.OPENED, _after_key(record, closed), record, forget=closing)
    return DtekNotice(DtekNews.REOPENED, _reopened_key(record), record, forget=closing)


def _successor(
    held: DtekRecord, record: DtekRecord, end_prev: datetime | None, *, replaced: bool
) -> DtekNotice | None:
    """The notice of `record` after `held`: a record in its place (`replaced`) or the same
    record seen again, `end_prev` being its estimated end before. A notice about a record in
    another's place (replaced, or after a stabilization record) is keyed by the pair and
    forgets the record's closing (`dtek_notices`)."""
    if record.outage_class is OutageClass.STABILIZATION:
        if held.outage_class is OutageClass.STABILIZATION:
            return None  # scheduled outages only
        scheduled = _dtek_key(held, "scheduled", _start_key(record))
        return DtekNotice(DtekNews.SCHEDULED, scheduled, held, then=record)
    after, closing = _after_key(record, held), _closed_key(record)
    if held.outage_class is OutageClass.STABILIZATION:  # nobody was told of that one
        return DtekNotice(DtekNews.OPENED, after, record, forget=closing)
    key, forget = (after, closing) if replaced else (_eta_key(record), None)
    if held.outage_class is not record.outage_class:
        return DtekNotice(DtekNews.CAUSE, key, record, forget=forget)
    if _moved(end_prev, record.end_est):
        return DtekNotice(DtekNews.MOVED, key, record, end_prev=end_prev, forget=forget)
    return None


def _moved(before: datetime | None, after: datetime | None) -> bool:
    """Whether an estimated end moved by `DTEK_MOVE_MIN` or more, either way (real time)."""
    if before is None or after is None:
        return False
    return abs(elapsed(before, after)) >= DTEK_MOVE_MIN


def _dtek_key(record: DtekRecord, *parts: str) -> str:
    """The delivery key of news about `record`: its start in UTC, then `parts`."""
    return ":".join(("dtek", _start_key(record), *parts))


def _start_key(record: DtekRecord) -> str:
    """A record's start in a key: UTC."""
    return record.start.astimezone(UTC).isoformat()


def _eta_key(record: DtekRecord) -> str:
    """The key of news about a record's estimated end or class, with both in it."""
    return _dtek_key(record, "eta", _end_key(record), record.outage_class.value)


def _after_key(record: DtekRecord, held: DtekRecord) -> str:
    """The key of news about `record` in the place of `held` (its start may be the same)."""
    return _dtek_key(record, "after", _start_key(held))


def _closed_key(record: DtekRecord) -> str:
    """The key of news that DTEK closed `record`."""
    return _dtek_key(record, "closed")


def _reopened_key(record: DtekRecord) -> str:
    """The key of news that DTEK lists `record` again after closing it, whatever its end:
    a closing forgets it, so the next return is told whatever end the closed record had."""
    return _dtek_key(record, "reopened")


def _end_key(record: DtekRecord) -> str:
    """A record's estimated end in a key: UTC, or «none» without one."""
    return record.end_est.astimezone(UTC).isoformat() if record.end_est is not None else "none"


def _class_key(record: DtekRecord) -> str:
    """The key of `record`'s class in POWER_REASONS, DTEK_CLOSED_WHAT and
    DTEK_REOPENED_WHAT, which have no stabilization entry (such a record is never told of by
    its class)."""
    if record.outage_class is OutageClass.STABILIZATION:
        return OutageClass.OTHER.value
    return record.outage_class.value


def _dtek_reason(record: DtekRecord, t: Texts) -> str:
    return t.POWER_REASONS[_class_key(record)]


def _dtek_eta(record: DtekRecord, now: datetime, t: Texts) -> str:
    """POWER_ETA of `record`'s estimated end, or nothing without one."""
    if record.end_est is None:
        return ""
    return t.POWER_ETA.format(time=clock_text(record.end_est, now, t))


def _closing(plan: PlanNow | None) -> str:
    """The DTEK_CLOSED key of the plan now: its slot state, or «emergency»."""
    if plan is None:
        return SlotState.UNKNOWN.value
    if plan.emergency:
        return "emergency"
    return plan.state.value
