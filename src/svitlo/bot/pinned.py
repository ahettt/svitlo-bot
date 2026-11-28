"""The pinned schedule messages of each chat: one per address, the latest schedule
message the bot sent about it.

Every schedule message the bot sends about an address is pinned silently in place of
that address's previous one (`PinnedManager.adopt`), so the pinned message is that
message itself. In between, `PinnedManager.refresh` keeps each one current with silent
edits, and on a new day it moves it on by an edit, never a new message: yesterday's
tomorrow becomes today under the neutral heading. It sends a message only when an
address's pinned one is gone, or the address has none yet: one neutral schedule message,
silently, which it pins. An address with its pin switched off has no pinned message.

In a chat with 2 or more addresses every message about one of them starts with its name
as a bold line of its own (`address_tag`), so each pin says which address it shows. The
tag is part of the hashed body, so adding, renaming or deleting an address re-tags the
pins with silent edits.

Telegram shows the most recent pinned message by sending date on top, and pinning an
older message again does not lift it. So the primary address's pin is kept on top by
`PinnedManager.lift`, a silent re-send of its message that is pinned in place of the old
one; callers lift once per chat at the end of each batch of messages.

Each message is in the chat's language (`RenderStyle.lang`). A stored heading is kept
only on its own day and in the language it was rendered in (`PinRecord.lang`);
otherwise the neutral heading of the chat's language replaces it, e.g. after a switch.

A schedule message shows today first, except a tomorrow notice: the changed day goes
first, so it shows tomorrow above today. Its pin keeps that order while it is edited or
lifted on the same day (`_tomorrow_first`); the move to a new day stores the neutral kind,
so from then on it shows today first like every other pin.

While DTEK has an open record that is no stabilization at an address, its pinned message
shows DTEK's line (`power.pin_line`) under the name line and above the heading. The line
is read from the address's stored DTEK row (`shown_days` with an address id, or a group's
days `with_dtek`), is part of the hashed body, so it appearing, changing or going away edits
the message, and is never stored as the heading. Every message adopted as a pin (a notice, a
reply, an address confirmation) is rendered with that row, so its hash agrees with `refresh`.

While DTEK's channel has announced emergency shutdowns that cover an address (an active
``emergency_state`` row: all Kyiv, the address's bank, or either bank while its bank is
unknown), every message about it shows today as suspended, with the stored day as the
planned schedule (`as_emergency`), whether or not YASNO reports the emergency yet: the
pins and their edits (DTEK's line changing too), a lift, and every message adopted as a
pin (`address_days`, `under_emergency`). So an edit never takes the emergency view away,
and the view goes with the next edit once the emergency ends.

The lock is per chat; `refresh` takes it once per address, not across the chat.
`shown_days` decides what any schedule message shows, so a reply, a notice and the
edits of the pinned messages all render the same days.
"""

from __future__ import annotations

import hashlib
import logging
from asyncio import Lock, sleep
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import StrEnum

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramRetryAfter,
)
from aiogram.methods import (
    EditMessageText,
    PinChatMessage,
    SendMessage,
    TelegramMethod,
    UnpinChatMessage,
)

from svitlo.bot import power
from svitlo.bot.render import (
    RenderStyle,
    address_name_html,
    format_address,
    render_schedule_body,
    render_schedule_message,
    style_for,
    with_footer,
)
from svitlo.bot.texts import tx
from svitlo.emergency.classifier import Scope
from svitlo.lang import Lang
from svitlo.schedule.model import PUBLISHED_STATUSES, DayStatus, ScheduleDay, no_data_day
from svitlo.storage.repo import (
    Address,
    Bank,
    DtekStatus,
    EmergencyRecord,
    PinRecord,
    Repo,
    StoredScheduleDay,
)
from svitlo.timeutil import KYIV, elapsed, now_kyiv

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3  # per API call while Telegram answers with flood control (RetryAfter)
MAX_ERROR_CHARS = 300  # of an error in the log: a non-JSON answer embeds a whole HTML page

# Substrings of Telegram's "Bad Request" descriptions, compared in lower case.
_NOT_MODIFIED = "message is not modified"
_MESSAGE_GONE = ("message to edit not found", "message can't be edited", "message_id_invalid")
_YASNO = "yasno"  # svitlo.bot.services.YASNO_SOURCE, which imports this module
_SCOPES = frozenset(Scope)  # the channel's scopes, as `emergency_state.scope` stores them


class PinKind(StrEnum):
    """What the pinned message was sent as; stored in ``pinned.kind``."""

    SCHEDULE = "schedule"  # a neutral schedule message the manager sent itself (and v1 rows)
    REFRESH = "refresh"  # the «Обновить» reply
    ADDRESS = "address"  # the schedule sent after an address confirmation
    TODAY = "today"  # today's schedule changed
    TOMORROW = "tomorrow"  # tomorrow published or changed, or its same-day lift: tomorrow first
    EMERGENCY = "emergency"  # emergency shutdowns started or ended
    GROUP = "group"  # the address moved to another group
    DIGEST = "digest"  # a scheduled digest


@dataclass(frozen=True, slots=True)
class ShownDays:
    """The days a schedule message of one group shows, and DTEK's line of one address.

    ``today`` is a placeholder when nothing is stored. ``tomorrow`` is set once it is
    published, or while it is an emergency with a known planned schedule.
    ``planned_today`` and ``planned_tomorrow`` are the planned schedules of the days that
    are emergencies (None otherwise or when unknown). ``fetched_at`` is when today's
    stored schedule was fetched, None when nothing is stored.

    ``dtek`` is the stored DTEK row of the address the message is about (`shown_days`
    with an address id, or `with_dtek`), None for a group's days or without a row. The
    message shows its line (`power_line`) above the heading: it is kept as the row, not as
    text, because the line is in the reader's language and read at the time of the render.
    """

    today: ScheduleDay
    tomorrow: ScheduleDay | None = None
    planned_today: ScheduleDay | None = None
    planned_tomorrow: ScheduleDay | None = None
    fetched_at: datetime | None = None
    dtek: DtekStatus | None = None

    def with_dtek(self, row: DtekStatus | None) -> ShownDays:
        """These days as a message about one address shows them: with `row`, that address's
        stored DTEK row (`Repo.dtek_status`), for its line. A group's days become one
        address's this way; render and pin a message from the same result, so its pin's
        hash is of what it shows."""
        return replace(self, dtek=row)

    def power_line(self, now: datetime, lang: Lang) -> str | None:
        """DTEK's line for the pinned message in `lang` at `now` (`power.pin_line`): only
        while the row is fresh and holds an open record that is no stabilization, or such
        a record whose estimated end passed; None otherwise or without a row.

        The pins read the stored row whether or not DTEK is polled: after the kill switch
        is turned off, a row left from before shows its line until it goes stale, at most
        `power.STALE_AFTER` later (a known limitation, kept as is)."""
        if self.dtek is None:
            return None
        status = power.power_status(
            self.dtek,
            self.today,
            self.planned_today,
            now,
            tomorrow=self.tomorrow,
            planned_tomorrow=self.planned_tomorrow,
        )
        return power.pin_line(status, tx(lang))

    def body(
        self,
        heading: str | None,
        address_label: str | None,
        now: datetime,
        *,
        style: RenderStyle,
        tag: str | None = None,
        tomorrow_first: bool = False,
    ) -> str:
        """`message` without the «Обновлено» footer; its hash decides on an edit."""
        return render_schedule_body(
            heading,
            address_label,
            self.today,
            self.tomorrow,
            now,
            style=style,
            planned_today=self.planned_today,
            planned_tomorrow=self.planned_tomorrow,
            tag=tag,
            tomorrow_first=tomorrow_first,
            power_line=self.power_line(now, style.lang),
        )

    def message(
        self,
        heading: str | None,
        address_label: str | None,
        now: datetime,
        *,
        style: RenderStyle,
        updated_at: datetime | None = None,
        tag: str | None = None,
        tomorrow_first: bool = False,
    ) -> str:
        """The schedule message text (`render_schedule_message`); `heading` and `tag` are
        HTML. `tomorrow_first` puts tomorrow (when shown) above today: a tomorrow notice.
        DTEK's line (`power_line` at `now`) goes under the tag, above the heading."""
        return render_schedule_message(
            heading,
            address_label,
            self.today,
            self.tomorrow,
            now,
            style=style,
            planned_today=self.planned_today,
            planned_tomorrow=self.planned_tomorrow,
            updated_at=updated_at,
            tag=tag,
            tomorrow_first=tomorrow_first,
            power_line=self.power_line(now, style.lang),
        )


def address_tag(address: Address, siblings: int, lang: Lang) -> str | None:
    """The name line of a message about `address` in `lang`, or None for none.

    `siblings` counts every address of the chat, muted and pin-off ones included: the
    name is shown only with 2 or more. It is the address's own name, or the default name
    in `lang`, escaped for HTML. Every message about an address builds its tag here (the
    notifier, the «Обновить» reply, the address confirmation and the pins), so a pin
    adopted from any of them hashes the same body as its next refresh. Never stored.
    """
    return address_name_html(address.name, tx(lang)) if siblings > 1 else None


async def shown_days(
    repo: Repo, group_key: str, today: date, *, address_id: int | None = None
) -> ShownDays:
    """What a schedule message of `group_key` shows on `today`, from the stored days.

    With `address_id` (an address of that group) it also carries that address's stored
    DTEK row, so the message shows DTEK's line (`ShownDays.power_line`); without one it
    is the group's days, which any address of the group can show.
    """
    record = await repo.get_schedule_record(group_key, today)
    day = record.day if record is not None else no_data_day(group_key, today)
    tomorrow = await repo.get_schedule_day(group_key, today + timedelta(days=1))
    planned_tomorrow = await _planned(repo, tomorrow)
    unpublished = tomorrow is not None and tomorrow.status not in PUBLISHED_STATUSES
    if unpublished and planned_tomorrow is None:
        tomorrow = None  # waiting, unknown, or an emergency with no plan known
    return ShownDays(
        today=day,
        tomorrow=tomorrow,
        planned_today=await _planned(repo, day),
        planned_tomorrow=planned_tomorrow,
        fetched_at=await _confirmed_at(repo, record),
        dtek=None if address_id is None else await repo.dtek_status(address_id),
    )


async def address_days(repo: Repo, address: Address, today: date) -> ShownDays:
    """What a schedule message about `address` shows on `today`: its group's stored days
    with its DTEK row (`shown_days`), suspended while a channel-announced emergency covers
    it (`under_emergency`). Its pinned message renders, and hashes, from this."""
    days = await shown_days(repo, address.group_key, today, address_id=address.id)
    return under_emergency(days, address.bank, await repo.all_emergency_states())


def as_emergency(days: ShownDays) -> ShownDays:
    """`days` with today shown as suspended by emergency shutdowns, for a start the DTEK
    channel announces, whether or not YASNO reports it yet.

    A day YASNO reports as an emergency already keeps its stored plan; a published day
    becomes the planned schedule under the emergency status line; any other day shows
    the status line only.
    """
    today = days.today
    if today.status is DayStatus.EMERGENCY:
        return days
    planned = today if today.status in PUBLISHED_STATUSES else None
    return replace(days, today=replace(today, status=DayStatus.EMERGENCY), planned_today=planned)


def emergency_covers(emergencies: Iterable[EmergencyRecord], bank: Bank | None) -> bool:
    """Whether a channel-announced emergency in force covers an address on `bank` (None:
    unknown): an active stored emergency (`Repo.all_emergency_states`) of all Kyiv, of that
    bank, or of either bank while the address's bank is unknown. These are the addresses
    `Notifier.emergency` tells of its start (one of unknown bank with a condition)."""
    return any(
        record.active
        and record.scope in _SCOPES
        and (record.scope == Scope.KYIV or bank is None or record.scope == bank)
        for record in emergencies
    )


def under_emergency(
    days: ShownDays, bank: Bank | None, emergencies: Iterable[EmergencyRecord]
) -> ShownDays:
    """`days` as a message about an address on `bank` shows them: suspended (`as_emergency`)
    while a channel-announced emergency covers that address (`emergency_covers`)."""
    return as_emergency(days) if emergency_covers(emergencies, bank) else days


async def _confirmed_at(repo: Repo, record: StoredScheduleDay | None) -> datetime | None:
    """When today's stored schedule was last confirmed: when it was fetched, or a later
    YASNO answer that its data is unchanged (a 304 leaves ``fetched_at`` as it was)."""
    if record is None:
        return None
    if record.day.source != _YASNO:  # a mirror day keeps its own fetch time
        return record.fetched_at
    ok = (await repo.get_source_state(_YASNO)).last_ok_at
    if ok is not None and elapsed(record.fetched_at, ok) > timedelta(0):
        return ok
    return record.fetched_at


async def _planned(repo: Repo, day: ScheduleDay | None) -> ScheduleDay | None:
    """The planned schedule of `day` while it is an emergency, else None."""
    if day is None or day.status is not DayStatus.EMERGENCY:
        return None
    return await repo.get_planned_day(day.group_key, day.day)


class PinnedManager:
    """Keeps the latest schedule message of each address pinned and up to date, and the
    primary address's pin on top.

    Calls for one chat are serialized by a per-chat lock and read the addresses and
    settings inside it, so concurrent jobs and handlers never send two messages for one
    address or pin out of order. `refresh` takes the lock once per address. Share one
    instance.
    """

    def __init__(self, bot: Bot, repo: Repo) -> None:
        self._bot = bot
        self._repo = repo
        self._locks: defaultdict[int, Lock] = defaultdict(Lock)

    async def adopt(
        self,
        chat_id: int,
        message_id: int,
        heading: str | None,
        kind: PinKind,
        now: datetime | None = None,
        *,
        shown: ShownDays | None = None,
        lang: Lang | None = None,
        address_id: int,
    ) -> bool:
        """Pin `message_id`, a schedule message just sent to the chat about its address
        `address_id`, instead of that address's previous pinned message. Returns whether
        it is pinned now.

        `shown` is what the message was rendered from (default: what `refresh` shows now,
        `address_days`). The stored hash describes it, so days stored after the render, or
        left out of the message (such as DTEK's line of a message rendered from its group's
        days), make the next `refresh` edit the message.

        `lang` is the language the message was rendered in (default: the chat's language
        now). The record keeps it, so a switch that lands between the render and this call
        makes the next `refresh` redraw the message in the new language. The name line
        is taken in that language too.

        `heading` is the message's heading (HTML, None for none), in that language:
        later edits keep it until the day ends or the language changes. `kind` says what
        the message was sent as; a TOMORROW message was rendered tomorrow first, and its
        hash and its edits that day keep that order. The pin is silent, the address's
        previous message is unpinned (errors ignored), and the stored hash is that of
        what `refresh` shows now, so an unchanged schedule causes no edit.

        Nothing happens for an address that is not the chat's, while it has the pin off,
        or for a message older than the address's pinned one (a later message was pinned
        meanwhile). Telegram errors are logged; the previous message then stays pinned
        and `refresh` keeps it current. An address deleted meanwhile gets its message
        unpinned again. It never lifts: callers `lift` once per batch.
        """
        now = now or now_kyiv()
        async with self._locks[chat_id]:
            settings = await self._repo.get_user_settings(chat_id)
            address = await self._repo.get_address(chat_id, address_id)
            if address is None or not address.pin:
                return False
            previous = await self._repo.get_pin(address.id)
            if previous is not None and message_id < previous.message_id:
                log.info(
                    "Message %s in chat %s is older than the pinned %s of address %s: not pinned",
                    message_id,
                    chat_id,
                    previous.message_id,
                    address.id,
                )
                return False
            try:
                await self._pin(chat_id, message_id)
            except (TelegramAPIError, ClientDecodeError) as exc:  # the latter: not JSON
                log.warning(
                    "Message %s in chat %s not pinned for address %s: %s",
                    message_id,
                    chat_id,
                    address.id,
                    str(exc)[:MAX_ERROR_CHARS],
                )
                return False
            today = now.astimezone(KYIV).date()
            if shown is None:
                shown = await address_days(self._repo, address, today)
            style = style_for(settings)
            if lang is not None and lang != style.lang:  # what was sent; `refresh` redraws it
                style = replace(style, lang=lang)
            tag = address_tag(address, len(await self._repo.addresses_of(chat_id)), style.lang)
            first = kind is PinKind.TOMORROW  # how its caller rendered it
            body = self._body(shown, heading, address, style, now, tag, tomorrow_first=first)
            record = PinRecord(
                address.id,
                chat_id,
                message_id,
                today,
                _digest(body),
                heading or "",
                kind,
                lang=style.lang,
            )
            if not await self._repo.save_pin(record):
                log.info(
                    "Address %s of chat %s is gone: message %s unpinned again",
                    address.id,
                    chat_id,
                    message_id,
                )
                await self._unpin_quietly(chat_id, message_id)
                return False
            if previous is not None and previous.message_id != message_id:
                await self._unpin_quietly(chat_id, previous.message_id)
            return True

    async def lift(self, chat_id: int, now: datetime | None = None) -> bool:
        """Put the primary address's pin back on top when another address's pin is
        newer. Returns whether it did.

        Telegram shows the most recent pinned message by sending date on top, so pinning
        the primary's message again would change nothing. Instead its current schedule
        is sent again, silently, under the neutral heading and with its name, in the order
        its message had (`_tomorrow_first`); the new message is pinned, recorded, and the
        old one unpinned (it stays in the chat). Call it once per chat at the end of a
        batch of messages. It touches no delivery mark, and afterwards the primary's
        message is the newest, so a repeat does nothing.

        Nothing happens with fewer than 2 addresses, while the primary has the pin off,
        when it has no pinned message or its message is the newest already, or for a
        `now` before its pinned day (a late job). A failed pin is logged and keeps the
        old record, so no untracked message stays pinned; the new message stays in the
        chat unpinned. Other Telegram errors propagate.
        """
        now = now or now_kyiv()
        async with self._locks[chat_id]:
            addresses = await self._repo.addresses_of(chat_id)
            pins = await self._repo.chat_pins(chat_id)
            return await self._lift(chat_id, addresses, pins, now)

    async def refresh(
        self,
        chat_id: int,
        now: datetime | None = None,
        *,
        address_id: int | None = None,
        grace: timedelta | None = None,
    ) -> bool:
        """Bring the chat's pinned messages up to date with the stored days (the
        background path). Returns whether it sent a new message.

        Each shows its heading (the neutral one from the next Kyiv day on, or once the
        chat's language differs from the heading's), its name line with 2 or more
        addresses, DTEK's line while the address has an open accident, today, tomorrow
        once shown and the planned schedule of emergency days, in the user's look and
        language. It is edited silently and only when that changes: the hash leaves out
        the «Обновлено» footer, so a range ending causes no edit. A new day is an edit
        too, never a new message. Only when an address's message is gone, or it has none
        pinned yet, one neutral schedule message is sent silently and pinned. Muted
        addresses are kept current too.

        With `address_id` only that address is handled, and the primary is never
        lifted. Without one, the other addresses go first, the highest position first,
        and the primary last: when another address's pin is newer than the primary's,
        the primary is lifted (`lift`) instead of edited.

        `grace` skips an address added less than that long ago that has no pinned message
        yet: the address flow is pinning its own. A `now` before an address's pinned day
        (a late job) changes nothing. An address with the pin off shows nothing, and a
        record left from before is dropped as by `disable`. Telegram errors propagate at
        once and leave that address's record as it was, so the next call retries.
        """
        now = now or now_kyiv()
        if address_id is not None:
            async with self._locks[chat_id]:
                return await self._refresh_address(chat_id, address_id, now, grace)
        sent = False
        for address in reversed((await self._repo.addresses_of(chat_id))[1:]):
            async with self._locks[chat_id]:
                sent = await self._refresh_address(chat_id, address.id, now, grace) or sent
        async with self._locks[chat_id]:
            addresses = await self._repo.addresses_of(chat_id)
            if not addresses:
                return sent
            if await self._lift(chat_id, addresses, await self._repo.chat_pins(chat_id), now):
                return True
            return await self._refresh_address(chat_id, addresses[0].id, now, grace) or sent

    async def disable(self, chat_id: int, address_id: int | None = None) -> None:
        """Stop showing pinned messages: forget them, then unpin them quietly.

        Without an id every pin of the chat goes; with one only that address's, when it is
        the chat's.
        """
        async with self._locks[chat_id]:
            if address_id is None:
                records = await self._repo.chat_pins(chat_id)
            else:
                record = await self._repo.get_pin(address_id)
                records = [record] if record is not None and record.chat_id == chat_id else []
            for record in records:
                await self._drop(record)

    async def remove_address(
        self, chat_id: int, address_id: int, now: datetime | None = None
    ) -> bool:
        """Delete the chat's address and unpin its pinned message, which stays in the
        chat. False when it is not the chat's address (or is gone).

        The last address may go too. Then the remaining pins are refreshed: the last one
        loses its name line, and when the primary was deleted and an older pin would be
        on top, the new primary is lifted. A failed refresh is only logged: the delete is
        done, the background job catches up the edits, and the next notice or «Обновить»
        lifts the primary.
        """
        now = now or now_kyiv()
        async with self._locks[chat_id]:
            record = await self._repo.get_pin(address_id)
            if not await self._repo.delete_address(chat_id, address_id):
                return False
            log.info("Address %s of chat %s deleted", address_id, chat_id)
            if record is not None and record.chat_id == chat_id:
                await self._unpin_quietly(chat_id, record.message_id)
        try:
            await self.refresh(chat_id, now)  # outside the lock, which is not reentrant
        except (TelegramAPIError, ClientDecodeError) as exc:  # the latter: not JSON
            log.warning(
                "Pins of chat %s not updated after removing address %s: %s",
                chat_id,
                address_id,
                str(exc)[:MAX_ERROR_CHARS],
            )
        return True

    async def _lift(
        self, chat_id: int, addresses: list[Address], pins: list[PinRecord], now: datetime
    ) -> bool:
        """`lift` with the chat's lock held; `addresses` and `pins` are the chat's."""
        if len(addresses) < 2 or not addresses[0].pin:
            return False
        primary = addresses[0]
        record = next((pin for pin in pins if pin.address_id == primary.id), None)
        if record is None or all(
            record.message_id > pin.message_id for pin in pins if pin.address_id != primary.id
        ):
            return False
        today = now.astimezone(KYIV).date()
        if today < record.day:
            log.debug("Chat %s: not lifting address %s on %s", chat_id, primary.id, today)
            return False
        style = style_for(await self._repo.get_user_settings(chat_id))
        tag = address_tag(primary, len(addresses), style.lang)
        days = await address_days(self._repo, primary, today)
        first = _tomorrow_first(record, today)
        body = self._body(days, None, primary, style, now, tag, tomorrow_first=first)
        message = await self._call(
            SendMessage(
                chat_id=chat_id,
                text=with_footer(body, now, style.lang),
                parse_mode=ParseMode.HTML,
                disable_notification=True,
            )
        )
        try:  # pinned before it is stored, so the record never names an unpinned message
            await self._pin(chat_id, message.message_id)
        except (TelegramAPIError, ClientDecodeError) as exc:  # the latter: not JSON
            log.warning(
                "Primary address %s of chat %s not lifted: message %s not pinned: %s",
                primary.id,
                chat_id,
                message.message_id,
                str(exc)[:MAX_ERROR_CHARS],
            )
            return False
        lifted = PinRecord(
            primary.id,
            chat_id,
            message.message_id,
            today,
            _digest(body),
            "",
            PinKind.TOMORROW if first else PinKind.SCHEDULE,  # its edits keep the order
            lang=style.lang,
        )
        if not await self._repo.save_pin(lifted):
            log.info(
                "Primary address %s of chat %s is gone: message %s unpinned again",
                primary.id,
                chat_id,
                message.message_id,
            )
            await self._unpin_quietly(chat_id, message.message_id)
            return False
        await self._unpin_quietly(chat_id, record.message_id)
        log.info(
            "Primary address %s of chat %s lifted on top: message %s replaces %s",
            primary.id,
            chat_id,
            message.message_id,
            record.message_id,
        )
        return True

    async def _refresh_address(
        self, chat_id: int, address_id: int, now: datetime, grace: timedelta | None
    ) -> bool:
        """`refresh` of one address with the chat's lock held; True if it sent a message."""
        address = await self._repo.get_address(chat_id, address_id)
        if address is None:  # deleted meanwhile, or another chat's
            return False
        record = await self._repo.get_pin(address.id)
        if not address.pin:
            if record is not None:
                log.info(
                    "Address %s of chat %s has the pin off: dropping message %s",
                    address.id,
                    chat_id,
                    record.message_id,
                )
                await self._drop(record)
            return False
        if grace is not None and record is None and elapsed(address.resolved_at, now) < grace:
            log.debug("Address %s of chat %s was just added: its flow pins it", address.id, chat_id)
            return False
        today = now.astimezone(KYIV).date()
        if record is not None and today < record.day:
            log.debug(
                "Address %s of chat %s pins %s already; ignoring %s",
                address.id,
                chat_id,
                record.day,
                today,
            )
            return False
        days = await address_days(self._repo, address, today)
        style = style_for(await self._repo.get_user_settings(chat_id))
        same_day = record is not None and record.day == today
        heading = ""  # a new day: neutral
        if record is not None and same_day and record.lang == style.lang:
            heading = record.heading  # a heading in another language turns neutral too
        tag = address_tag(address, len(await self._repo.addresses_of(chat_id)), style.lang)
        first = record is not None and _tomorrow_first(record, today)
        body = self._body(days, heading, address, style, now, tag, tomorrow_first=first)
        digest = _digest(body)
        if record is None:
            await self._send_and_pin(address, today, body, digest, now, style.lang)
            return True
        if same_day and record.content_hash == digest:
            return False
        edited = replace(record, day=today, content_hash=digest, heading=heading, lang=style.lang)
        if not same_day:  # neutral from now on: today first for the rest of the new day
            edited = replace(edited, kind=PinKind.SCHEDULE)
        if await self._edit(edited, body, now):
            return False
        neutral = self._body(days, None, address, style, now, tag)  # the message is gone
        await self._send_and_pin(address, today, neutral, _digest(neutral), now, style.lang)
        return True

    @staticmethod
    def _body(
        days: ShownDays,
        heading: str | None,
        address: Address,
        style: RenderStyle,
        now: datetime,
        tag: str | None,
        *,
        tomorrow_first: bool = False,
    ) -> str:
        """What the pinned message of `address` shows under `heading` (if empty, the
        neutral one of `style.lang`) and its name line `tag` (`address_tag`), tomorrow
        first with `tomorrow_first`."""
        return days.body(
            heading or tx(style.lang).PIN_HEADING_NEUTRAL,
            format_address(address),
            now,
            style=style,
            tag=tag,
            tomorrow_first=tomorrow_first,
        )

    async def _send_and_pin(
        self, address: Address, day: date, body: str, digest: str, now: datetime, lang: Lang
    ) -> None:
        """Send `body`, a neutral schedule message of `address` in `lang`, silently and
        pin it."""
        message = await self._call(
            SendMessage(
                chat_id=address.chat_id,
                text=with_footer(body, now, lang),
                parse_mode=ParseMode.HTML,
                disable_notification=True,
            )
        )
        # Stored before pinning, so a failed pin can never lead to a duplicate message.
        record = PinRecord(
            address.id,
            address.chat_id,
            message.message_id,
            day,
            digest,
            "",
            PinKind.SCHEDULE,
            lang=lang,
        )
        if not await self._repo.save_pin(record):
            log.info(
                "Address %s of chat %s is gone: message %s not pinned",
                address.id,
                address.chat_id,
                message.message_id,
            )
            return
        await self._pin(address.chat_id, message.message_id)

    async def _edit(self, record: PinRecord, body: str, now: datetime) -> bool:
        """Edit the message to `body` (in `record.lang`) and store `record`; False if the
        message is gone. A record whose address is gone meanwhile is not stored."""
        try:
            await self._call(
                EditMessageText(
                    chat_id=record.chat_id,
                    message_id=record.message_id,
                    text=with_footer(body, now, record.lang),
                    parse_mode=ParseMode.HTML,
                )
            )
        except TelegramBadRequest as exc:
            reason = exc.message.lower()
            if any(marker in reason for marker in _MESSAGE_GONE):
                log.info(
                    "Pinned message %s of address %s in chat %s is gone (%s); sending a new one",
                    record.message_id,
                    record.address_id,
                    record.chat_id,
                    exc.message,
                )
                return False
            if _NOT_MODIFIED not in reason:
                raise
        await self._repo.save_pin(record)
        return True

    async def _pin(self, chat_id: int, message_id: int) -> None:
        await self._call(
            PinChatMessage(chat_id=chat_id, message_id=message_id, disable_notification=True)
        )

    async def _drop(self, record: PinRecord) -> None:
        """Forget the record, then unpin its message quietly."""
        await self._repo.delete_pin(record.address_id)
        await self._unpin_quietly(record.chat_id, record.message_id)

    async def _unpin_quietly(self, chat_id: int, message_id: int) -> None:
        try:
            await self._call(UnpinChatMessage(chat_id=chat_id, message_id=message_id))
        except (TelegramAPIError, ClientDecodeError) as exc:  # the latter: not JSON
            error = str(exc)[:MAX_ERROR_CHARS]
            log.info("Could not unpin message %s in chat %s: %s", message_id, chat_id, error)

    async def _call[T](self, method: TelegramMethod[T]) -> T:
        """Send one request, waiting out flood control up to `MAX_ATTEMPTS` times."""
        attempt = 1
        while True:
            try:
                return await self._bot(method)
            except TelegramRetryAfter as exc:
                if attempt >= MAX_ATTEMPTS:
                    raise
                attempt += 1
                log.warning(
                    "Flood control on %s; retrying in %s s", type(method).__name__, exc.retry_after
                )
                await sleep(exc.retry_after)


def _tomorrow_first(record: PinRecord, today: date) -> bool:
    """Whether the pinned message `record` shows tomorrow first on `today`: a tomorrow
    notice keeps the order it was sent in on its own day, and only then."""
    return record.kind == PinKind.TOMORROW and record.day == today


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()
