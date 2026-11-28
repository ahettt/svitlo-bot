"""Typed repository over the SQLite schema in `svitlo.storage.db`."""

from __future__ import annotations

import json
import logging
import unicodedata
from asyncio import Lock
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import InitVar, dataclass, field, fields, replace
from datetime import date, datetime, time
from enum import StrEnum
from itertools import pairwise
from typing import Any, Literal, Self, get_args

import aiosqlite

from svitlo.emergency.dtek_house import DtekRecord, HouseState, OutageClass, Phase
from svitlo.lang import LANGS, Lang
from svitlo.schedule.model import DayStatus, ScheduleDay, SlotState, day_hash
from svitlo.storage.db import Database
from svitlo.timeutil import KYIV, now_kyiv

log = logging.getLogger(__name__)

Bank = Literal["left", "right"]

# --- user settings -------------------------------------------------------------

REMIND_PRESETS = (5, 10, 15, 30, 60)
"""Reminder minutes offered as buttons. Any value from REMIND_MIN to REMIND_MAX can be
typed instead, and 0 turns the reminder off."""
REMIND_MIN = 3
REMIND_MAX = 240
DEFAULT_REMIND_MINUTES = 30
REMIND_CHOICES = (5, 15, 30, 60)
"""v2's single reminder choices. The v2 menu still offers them, and a stored
legacy ``remind_minutes`` is honoured only when it is one of them."""
MAX_DIGEST_TIMES = 6
MAX_MARK_UNITS = 8
"""The longest custom mark, in UTF-16 code units (what Telegram counts)."""


class ScheduleMode(StrEnum):
    """How schedule messages reach a user."""

    INSTANT = "instant"  # pushed when something changes, as the other settings allow
    SCHEDULED = "scheduled"  # as INSTANT, plus a digest at each of the user's times
    OFF = "off"  # none at all; the pinned message and «Обновить» still work


class TomorrowMode(StrEnum):
    """How tomorrow's schedule reaches a user."""

    INSTANT = "instant"  # as soon as it is published or changes
    DIGEST = "digest"  # inside the scheduled digests
    OFF = "off"


ScheduleView = Literal["day", "outages"]
"""The whole day, or the outage ranges only."""
Durations = Literal["off", "outages", "all"]
"""Which ranges show their length: none, outages only, or all of them."""
SCHEDULE_VIEWS: tuple[ScheduleView, ...] = get_args(ScheduleView)
DURATIONS: tuple[Durations, ...] = get_args(Durations)

_MARK_FIELDS = ("mark_on", "mark_off", "mark_possible")


def valid_mark(value: object) -> bool:
    """Whether `value` can be a custom schedule mark.

    It is 1 to MAX_MARK_UNITS UTF-16 units long and has no whitespace, control or
    surrogate characters, or HTML specials (``<``, ``>``, ``&``), so it never breaks a
    line or the markup.
    """
    return (
        isinstance(value, str)
        and 0 < len(value.encode("utf-16-le", "surrogatepass")) // 2 <= MAX_MARK_UNITS
        and not any(c.isspace() or c in "<>&" or _invisible(c) for c in value)
    )


def _invisible(char: str) -> bool:
    return unicodedata.category(char) in ("Cc", "Cs")


def _parse_hhmm(value: object) -> time | None:
    """A stored "HH:MM" string as a time, or None if it is not one."""
    if not isinstance(value, str):
        return None
    try:
        parsed = time.fromisoformat(value)
    except ValueError:
        return None
    return parsed if value == parsed.strftime("%H:%M") else None


def _is_bool(value: object) -> bool:
    return type(value) is bool


def _valid_remind(value: object) -> bool:
    return type(value) is int and (value == 0 or REMIND_MIN <= value <= REMIND_MAX)


def _valid_clock(value: object) -> bool:
    """A naive time of day on a whole minute, which "HH:MM" stores exactly."""
    return (
        isinstance(value, time)
        and value.tzinfo is None
        and value.second == 0
        and value.microsecond == 0
    )


def _optional_clock(value: object) -> bool:
    return value is None or _valid_clock(value)


def _valid_digest_times(value: object) -> bool:
    """A tuple of at most MAX_DIGEST_TIMES whole-minute times, sorted and unique."""
    return (
        type(value) is tuple
        and len(value) <= MAX_DIGEST_TIMES
        and all(_valid_clock(t) for t in value)
        and all(a < b for a, b in pairwise(value))
    )


def _optional_mark(value: object) -> bool:
    return value is None or valid_mark(value)


def _distinct_marks(marks: Iterable[str | None]) -> bool:
    """Whether the marks a user set (not None) differ from each other."""
    chosen = [m for m in marks if m is not None]
    return len(set(chosen)) == len(chosen)


_FIELD_CHECKS: dict[str, Callable[[object], bool]] = {
    "remind_off": _valid_remind,
    "remind_on": _valid_remind,
    "remind_possible": _is_bool,
    "schedule_mode": lambda value: isinstance(value, ScheduleMode),
    "digest_times": _valid_digest_times,
    "today_changes": _is_bool,
    "tomorrow_mode": lambda value: isinstance(value, TomorrowMode),
    "show_possible": _is_bool,
    "notify_emergency": _is_bool,
    "notify_accident_district": _is_bool,
    "notify_accident_city": _is_bool,
    "quiet_start": _optional_clock,
    "quiet_end": _optional_clock,
    "quiet_emergency_sound": _is_bool,
    "mark_on": _optional_mark,
    "mark_off": _optional_mark,
    "mark_possible": _optional_mark,
    "schedule_view": lambda value: isinstance(value, str) and value in SCHEDULE_VIEWS,
    "durations": lambda value: isinstance(value, str) and value in DURATIONS,
    "language": lambda value: value is None or (isinstance(value, str) and value in LANGS),
}
"""Each UserSettings field's rule; the constructor raises on a value that breaks it, and
from_json falls back to the default."""


def _decode_enum[E: StrEnum](kind: type[E], raw: object) -> E | None:
    if not isinstance(raw, str):
        return None
    try:
        return kind(raw)
    except ValueError:
        return None


def _decode_digest_times(raw: object) -> tuple[time, ...] | None:
    """Stored digest times, deduped, sorted and capped; invalid entries are skipped."""
    if not isinstance(raw, list):
        return None
    times = {t for t in map(_parse_hhmm, raw) if t is not None}
    return tuple(sorted(times))[:MAX_DIGEST_TIMES]


_DECODERS: dict[str, Callable[[object], object]] = {
    "schedule_mode": lambda raw: _decode_enum(ScheduleMode, raw),
    "digest_times": _decode_digest_times,
    "tomorrow_mode": lambda raw: _decode_enum(TomorrowMode, raw),
    "quiet_start": _parse_hhmm,
    "quiet_end": _parse_hhmm,
}
"""How a stored JSON value becomes a field value; other fields are stored as they are."""


def _encode(value: object) -> object:
    if isinstance(value, time):
        return value.strftime("%H:%M")
    if isinstance(value, tuple):
        return [_encode(item) for item in value]
    if isinstance(value, StrEnum):
        return value.value
    return value


class _RemindReadBack(int):
    """A ``remind_minutes`` value read from settings, not passed by a caller."""

    __slots__ = ()


class _LegacyRemindMinutes:
    """``UserSettings.remind_minutes``: v2's single reminder setting.

    It stays until its last callers (the reminder job and the v2 settings menu) use
    the two reminder windows. Reading it gives ``remind_off``; passing it to the
    constructor, ``replace`` or ``Repo.update_user_settings`` sets both windows. It is an
    init-only value, and ``dataclasses.replace`` passes on what it reads back from the
    instance, so the value read is marked and the constructor ignores it.
    """

    def __get__(self, obj: UserSettings | None, objtype: type | None = None) -> int | None:
        if obj is None:
            return None  # the constructor default: no legacy value given
        return _RemindReadBack(obj.remind_off)


_LEGACY_REMIND_MINUTES = _LegacyRemindMinutes()


@dataclass(frozen=True, slots=True, kw_only=True)
class UserSettings:
    """Per-user preferences, stored as JSON in ``users.settings_json``.

    Each field is stored under its own name, and only when it differs from the default,
    so a user who never changed anything stores ``{}``.

    - Reminders: minutes before an outage starts (``remind_off``, also used for possible
      outages when ``remind_possible``) and before power returns (``remind_on``); 0 means
      no reminder.
    - Schedule messages: ``schedule_mode``, the ``digest_times`` of scheduled digests
      (Kyiv wall clock), today's change notices, ``tomorrow_mode`` and whether ❔ ranges
      are shown. Pinned messages are switched per address (``Address.pin``): a
      ``pinned`` key stored before v6 (migration V5 copied it to the address) is
      ignored and dropped on the next write.
    - Alerts: city or bank emergencies, accidents in the user's district, and city-wide
      accidents.
    - Quiet hours run from ``quiet_start`` to ``quiet_end`` (Kyiv wall clock, may wrap
      midnight) and are off when either is None; ``quiet_emergency_sound`` lets urgent
      messages ring through them.
    - Look: custom marks for power on, outages and possible outages (None is the default
      mark), the whole day or outages only, and which ranges show their duration.
    - Language: the stored interface language; None means not known yet (a user from
      before v5, until their next update). ``lang_of`` in the bot's prefs module
      gives the effective one.

    ``remind_minutes`` is v2's single reminder setting; see `_LegacyRemindMinutes`.
    """

    remind_off: int = DEFAULT_REMIND_MINUTES
    remind_on: int = DEFAULT_REMIND_MINUTES
    remind_possible: bool = True
    schedule_mode: ScheduleMode = ScheduleMode.INSTANT
    digest_times: tuple[time, ...] = ()
    today_changes: bool = True
    tomorrow_mode: TomorrowMode = TomorrowMode.INSTANT
    show_possible: bool = True
    notify_emergency: bool = True
    notify_accident_district: bool = True
    notify_accident_city: bool = True
    quiet_start: time | None = None
    quiet_end: time | None = None
    quiet_emergency_sound: bool = False
    mark_on: str | None = None
    mark_off: str | None = None
    mark_possible: str | None = None
    schedule_view: ScheduleView = "day"
    durations: Durations = "off"
    language: Lang | None = None
    remind_minutes: InitVar[int | None] = _LEGACY_REMIND_MINUTES

    def __post_init__(self, remind_minutes: int | None) -> None:
        if remind_minutes is not None and type(remind_minutes) is not _RemindReadBack:
            object.__setattr__(self, "remind_off", remind_minutes)
            object.__setattr__(self, "remind_on", remind_minutes)
        for f in fields(self):
            value = getattr(self, f.name)
            if not _FIELD_CHECKS[f.name](value):
                raise ValueError(f"invalid {f.name}: {value!r}")
        if not _distinct_marks(getattr(self, name) for name in _MARK_FIELDS):
            raise ValueError("custom marks must differ from each other")

    @classmethod
    def from_json(cls, data: object) -> Self:
        """Settings from a stored JSON string or decoded dict; never raises.

        Each field falls back to its default on its own when it is missing or invalid,
        and unknown keys are ignored. A legacy ``remind_minutes`` (one of REMIND_CHOICES)
        stands in for a missing or invalid ``remind_off`` or ``remind_on``. Quiet hours are
        kept only when both ends are valid, and custom marks only when they differ.
        """
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                data = None
        if not isinstance(data, dict):
            return cls()
        values: dict[str, Any] = {}
        for f in fields(cls):
            if f.name in data:
                value = _DECODERS.get(f.name, lambda raw: raw)(data[f.name])
                if _FIELD_CHECKS[f.name](value):
                    values[f.name] = value
        legacy = data.get("remind_minutes")
        if type(legacy) is int and legacy in REMIND_CHOICES:
            values.setdefault("remind_off", legacy)
            values.setdefault("remind_on", legacy)
        if values.get("quiet_start") is None or values.get("quiet_end") is None:
            values.pop("quiet_start", None)
            values.pop("quiet_end", None)
        if not _distinct_marks(values.get(name) for name in _MARK_FIELDS):
            for name in _MARK_FIELDS:
                values.pop(name, None)
        return cls(**values)

    def to_json(self) -> dict[str, Any]:
        """A JSON-ready dict of the values that differ from the defaults.

        Times are "HH:MM" strings and modes their values; ``remind_minutes`` is never
        written, so a legacy value disappears on the next write.
        """
        return {
            f.name: _encode(value)
            for f in fields(self)
            if (value := getattr(self, f.name)) != f.default
        }


# --- addresses -------------------------------------------------------------------

MAX_ADDRESSES = 5
"""How many addresses one chat may keep."""

ADDRESS_KEY_PREFIXES: tuple[str, ...] = (
    "today:",
    "tomorrow:",
    "em:day:",
    "em:left:",
    "em:right:",
    "remind:",
    "digest:",
    "group:",
)
"""Delivery keys that are kept per address (see `address_key`), in the order of the
include-list in migration V5, which must stay equal to it."""


def address_key(key: str, address_id: int) -> str:
    """The per-address form of a delivery key: ``f"{key}:a{address_id}"``."""
    return f"{key}:a{address_id}"


@dataclass(frozen=True, slots=True)
class Location:
    """Where an address is: YASNO labels (house ids get renumbered), group and bank."""

    street_label: str
    house_label: str
    yasno_street_id_hint: int | None
    group_key: str
    bank: Bank | None
    resolved_at: datetime


@dataclass(frozen=True, slots=True)
class Address:
    """One of a chat's addresses, identified by labels (YASNO renumbers house ids).

    ``id`` is the stored id, never reused (0 for an address built but not stored).
    ``position`` is only an order: the chat's primary address has the lowest position,
    then the lowest id, and positions may be zero or below and have gaps. ``name`` None
    is the default name, which the bot layer renders in the reader's language. ``notify``
    and ``pin`` are this address's notifications and pinned-message switches.
    """

    chat_id: int
    street_label: str
    house_label: str
    yasno_street_id_hint: int | None
    group_key: str
    bank: Bank | None
    resolved_at: datetime
    id: int = 0
    position: int = 1
    name: str | None = None
    notify: bool = True
    pin: bool = True

    @property
    def location(self) -> Location:
        return Location(
            self.street_label,
            self.house_label,
            self.yasno_street_id_hint,
            self.group_key,
            self.bank,
            self.resolved_at,
        )


@dataclass(frozen=True, slots=True)
class Recipient:
    """An address with its chat's settings and how many addresses the chat has."""

    address: Address
    settings: UserSettings
    siblings: int  # every address of the chat, this one, muted and other groups included

    @property
    def tagged(self) -> bool:
        """Whether messages about this address carry its name (2 or more addresses)."""
        return self.siblings > 1


# --- schedules, sources and pins -------------------------------------------------


@dataclass(frozen=True, slots=True)
class StoredScheduleDay:
    day: ScheduleDay
    hash: str
    fetched_at: datetime


@dataclass(frozen=True, slots=True)
class StoredPlannedDay:
    """The last planned schedule seen for a group's day, and when it was captured."""

    day: ScheduleDay
    hash: str
    captured_at: datetime


@dataclass(frozen=True, slots=True)
class SourceState:
    source: str
    etag: str | None = None
    last_ok_at: datetime | None = None
    last_attempt_at: datetime | None = None
    consecutive_failures: int = 0
    last_error: str | None = None
    stale_alert_sent: bool = False


@dataclass(frozen=True, slots=True)
class EmergencyRecord:
    scope: str
    active: bool
    kind: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    evidence: str | None = None


@dataclass(frozen=True, slots=True)
class PinRecord:
    """An address's pinned message; ``chat_id`` is the address's chat.

    ``heading`` and ``kind`` describe the message it pins, and ``lang`` is the language
    its ``heading`` was rendered in: a heading is reused only on its day and in its
    language.
    """

    address_id: int
    chat_id: int
    message_id: int
    day: date
    content_hash: str
    heading: str = ""
    kind: str = "schedule"
    lang: Lang = "ru"


class DtekMatch(StrEnum):
    """How an address's house matched DTEK's answer (``dtek_status.match``)."""

    OK = "ok"
    NO_STREET = "no_street"  # the address's street matched no DTEK street label
    NO_HOUSE = "no_house"  # DTEK's answer for the street does not list the house
    AMBIGUOUS = "ambiguous"  # several DTEK labels or houses match
    NOT_WATCHED = "not_watched"  # DTEK keeps no status for the house (voluntarily, cek)


@dataclass(frozen=True, slots=True)
class DtekStatus:
    """An address's DTEK house status, as the DTEK poller last stored it.

    ``state`` is the house's record state (Phase.NONE with no record when the house was
    never matched or observed). ``checked_at`` is the last successful DTEK answer for its
    street, ``dtek_updated_at`` that answer's update stamp, and ``updated_at`` when the
    row was written. Holds no street or house label.
    """

    address_id: int
    match: DtekMatch
    updated_at: datetime
    state: HouseState = field(default_factory=HouseState)
    checked_at: datetime | None = None
    dtek_updated_at: datetime | None = None


# --- history -------------------------------------------------------------------

HISTORY_ERROR_CHARS = 200
"""How much of a source error a SOURCE_DOWN event keeps."""


class HistoryKind(StrEnum):
    """What a history event records."""

    TG_POST = "tg_post"  # a recognised Kyiv channel post: metadata only, never its text
    EMERGENCY_ON = "emergency_on"
    EMERGENCY_OFF = "emergency_off"
    EMERGENCY_UNCLEAR = "emergency_unclear"
    SOURCE_DOWN = "source_down"  # the first failure after a success
    SOURCE_UP = "source_up"  # the first success after failures
    BOT_START = "bot_start"
    # Kyiv air-raid alerts, history only; collected until 2026-10-24, old rows stay readable.
    AIR_ALERT_ON = "air_alert_on"
    AIR_ALERT_OFF = "air_alert_off"
    AIR_ALERT_CHANGE = "air_alert_change"  # the level or the threats changed
    # DTEK's per-house status (v8): its records, the daily coverage and the hourly poll
    # counters (payload keys: `engine.dtek_history`). Rows only: users hear of the records
    # through the poller's change queue (v9), never from these rows.
    DTEK_OUTAGE = "dtek_outage"
    DTEK_COVERAGE = "dtek_coverage"
    DTEK_POLL = "dtek_poll"


@dataclass(frozen=True, slots=True)
class HistoryEvent:
    """One derived event for the append-only history.

    ``at`` is when it happened (a post's time, a fetch's time). ``payload`` carries only
    allowlisted metadata, never user data or post text. ``key`` dedupes: an event whose
    key is already stored is skipped, and None always inserts.
    """

    kind: HistoryKind
    at: datetime
    source: str
    scope: str | None = None
    ref: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
    key: str | None = None


@dataclass(frozen=True, slots=True)
class ScheduleVersion:
    """One stored version of a schedule stream; ``day.source`` names the stream.

    ``origin`` is 'live', or 'seed' for rows copied in by migration V3, whose
    ``seen_at`` is the last fetch before it rather than the first sighting.
    """

    day: ScheduleDay
    hash: str
    seen_at: datetime
    source_updated_at: datetime | None
    origin: str


@dataclass(frozen=True, slots=True)
class StoredEvent:
    """A history event and when the bot recorded it."""

    event: HistoryEvent
    seen_at: datetime


def _dt(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse_dt(value: str | None) -> datetime | None:
    return _from_iso(value) if value is not None else None


def _from_iso(value: str) -> datetime:
    """Parse a stored ISO datetime; aware values come back in Kyiv time."""
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(KYIV) if parsed.tzinfo is not None else parsed


def _address(row: aiosqlite.Row) -> Address:
    return Address(
        chat_id=row["chat_id"],
        street_label=row["street_label"],
        house_label=row["house_label"],
        yasno_street_id_hint=row["yasno_street_id_hint"],
        group_key=row["group_key"],
        bank=row["bank"],
        resolved_at=_from_iso(row["resolved_at"]),
        id=row["id"],
        position=row["position"],
        name=row["name"],
        notify=bool(row["notify"]),
        pin=bool(row["pin"]),
    )


def _recipient(row: aiosqlite.Row) -> Recipient:
    """A `_RECIPIENTS` row: the address, its chat's settings and the sibling count."""
    return Recipient(_address(row), UserSettings.from_json(row["settings_json"]), row["siblings"])


def _location_params(location: Location) -> tuple[Any, ...]:
    """`location` as the values of `_LOCATION_COLUMNS`, in that order."""
    return (
        location.street_label,
        location.house_label,
        location.yasno_street_id_hint,
        location.group_key,
        location.bank,
        location.resolved_at.isoformat(),
    )


def _check_name(name: object) -> None:
    """Raise ValueError unless `name` can be stored: None (the default name) or a
    non-empty str. The bot layer checks the name rules; the table CHECK is the backstop."""
    if name is not None and not (isinstance(name, str) and name):
        raise ValueError(f"invalid address name: {name!r}")


def _encode_slots(slots: Iterable[SlotState]) -> str:
    return ",".join(s.value for s in slots)


def _decode_slots(text: str) -> tuple[SlotState, ...]:
    return tuple(SlotState(s) for s in text.split(","))


def _schedule_record(row: aiosqlite.Row) -> StoredScheduleDay:
    day = ScheduleDay(
        group_key=row["group_key"],
        day=date.fromisoformat(row["day"]),
        status=DayStatus(row["status"]),
        slots=_decode_slots(row["slots"]),
        source=row["source"],
    )
    return StoredScheduleDay(day, row["hash"], _from_iso(row["fetched_at"]))


def _planned_record(row: aiosqlite.Row) -> StoredPlannedDay:
    day = ScheduleDay(
        group_key=row["group_key"],
        day=date.fromisoformat(row["day"]),
        status=DayStatus.SCHEDULE_APPLIES,
        slots=_decode_slots(row["slots"]),
        source=row["source"],
    )
    return StoredPlannedDay(day, row["hash"], _from_iso(row["captured_at"]))


def _version_record(row: aiosqlite.Row) -> ScheduleVersion:
    day = ScheduleDay(
        group_key=row["group_key"],
        day=date.fromisoformat(row["day"]),
        status=DayStatus(row["status"]),
        slots=_decode_slots(row["slots"]),
        source=row["source"],
    )
    return ScheduleVersion(
        day,
        row["hash"],
        _from_iso(row["seen_at"]),
        _parse_dt(row["source_updated_at"]),
        row["origin"],
    )


def _version_row(
    day: ScheduleDay, seen_at: datetime, updated_at: Mapping[str, datetime] | datetime | None
) -> tuple[Any, ...]:
    """Parameters of `_INSERT_VERSION` for `day`: the row, then its stream and hash."""
    stamp = updated_at.get(day.group_key) if isinstance(updated_at, Mapping) else updated_at
    new_hash = day_hash(day)
    on = day.day.isoformat()
    row = (day.source, day.group_key, on, day.status.value, _encode_slots(day.slots), new_hash)
    return (*row, _dt(stamp), seen_at.isoformat(), day.group_key, on, day.source, new_hash)


def _stored_event(row: aiosqlite.Row) -> StoredEvent | None:
    """The stored event of `row`, or None for a kind this code does not know.

    Such rows come from a newer release, left behind by a rollback; readers skip them.
    """
    try:
        kind = HistoryKind(row["kind"])
    except ValueError:
        log.debug("History event %s of unknown kind %r skipped", row["id"], row["kind"])
        return None
    event = HistoryEvent(
        kind=kind,
        at=_from_iso(row["at"]),
        source=row["source"],
        scope=row["scope"],
        ref=row["ref"],
        payload=json.loads(row["payload"]),
        key=row["dedupe_key"],
    )
    return StoredEvent(event, _from_iso(row["seen_at"]))


def _event_row(event: HistoryEvent, seen_at: datetime) -> tuple[Any, ...]:
    """Parameters of `_INSERT_EVENT` for `event`; ``day`` is the Kyiv date of ``at``."""
    return (
        event.kind.value,
        event.at.isoformat(),
        event.at.astimezone(KYIV).date().isoformat(),
        seen_at.isoformat(),
        event.source,
        event.scope,
        event.ref,
        json.dumps(dict(event.payload), ensure_ascii=False, sort_keys=True),
        event.key,
    )


def _source_state(row: aiosqlite.Row) -> SourceState:
    return SourceState(
        source=row["source"],
        etag=row["etag"],
        last_ok_at=_parse_dt(row["last_ok_at"]),
        last_attempt_at=_parse_dt(row["last_attempt_at"]),
        consecutive_failures=row["consecutive_failures"],
        last_error=row["last_error"],
        stale_alert_sent=bool(row["stale_alert_sent"]),
    )


def _emergency(row: aiosqlite.Row) -> EmergencyRecord:
    return EmergencyRecord(
        scope=row["scope"],
        active=bool(row["active"]),
        kind=row["kind"],
        started_at=_parse_dt(row["started_at"]),
        ended_at=_parse_dt(row["ended_at"]),
        evidence=row["evidence"],
    )


def _pin_record(row: aiosqlite.Row) -> PinRecord:
    """A `_PIN_SELECT` row: the pinned row plus its address's chat_id."""
    return PinRecord(
        address_id=row["address_id"],
        chat_id=row["chat_id"],
        message_id=row["message_id"],
        day=date.fromisoformat(row["day"]),
        content_hash=row["content_hash"],
        heading=row["heading"],
        kind=row["kind"],
        lang=row["lang"],
    )


def _outage_class(value: str | None) -> OutageClass:
    """A stored class; one this code does not know (from a newer release) reads as other."""
    try:
        return OutageClass(value)
    except ValueError:
        return OutageClass.OTHER


def _dtek_status(row: aiosqlite.Row) -> DtekStatus:
    start = _parse_dt(row["start"])
    record = None
    if start is not None:
        record = DtekRecord(
            start=start,
            end_est=_parse_dt(row["end_est"]),
            type=row["outage_type"] or "",
            outage_class=_outage_class(row["outage_class"]),
            sub_type_raw=row["sub_type_raw"],
        )
    state = HouseState(
        phase=Phase(row["phase"]),
        record=record,
        groups=tuple(json.loads(row["groups"])) if row["groups"] else (),
        first_seen=_parse_dt(row["first_seen"]),
        last_seen=_parse_dt(row["last_seen"]),
        vanished_at=_parse_dt(row["vanished_at"]),
        stamp=row["stamp"],
        missing_refreshes=row["missing_refreshes"],
    )
    return DtekStatus(
        address_id=row["address_id"],
        match=DtekMatch(row["match"]),
        updated_at=_from_iso(row["updated_at"]),
        state=state,
        checked_at=_parse_dt(row["checked_at"]),
        dtek_updated_at=_parse_dt(row["dtek_updated_at"]),
    )


def _dtek_status_params(status: DtekStatus) -> tuple[Any, ...]:
    """Parameters of `_SAVE_DTEK_STATUS`: `_DTEK_STATUS_COLUMNS` in order, then the id."""
    state, record = status.state, status.state.record
    return (
        status.match.value,
        state.phase.value,
        record.outage_class.value if record else None,
        record.type if record else None,
        record.sub_type_raw if record else None,
        _dt(record.start) if record else None,
        _dt(record.end_est) if record else None,
        json.dumps(list(state.groups), ensure_ascii=False),
        _dt(state.first_seen),
        _dt(state.last_seen),
        _dt(state.vanished_at),
        state.stamp,
        state.missing_refreshes,
        _dt(status.checked_at),
        _dt(status.dtek_updated_at),
        status.updated_at.isoformat(),
        status.address_id,
    )


_LOCATION_COLUMNS = "street_label, house_label, yasno_street_id_hint, group_key, bank, resolved_at"
_ADDRESS_COLUMNS = f"id, chat_id, position, name, {_LOCATION_COLUMNS}, notify, pin"
_ADDRESS_COLUMNS_A = ", ".join(f"a.{c.strip()}" for c in _ADDRESS_COLUMNS.split(","))
_SET_LOCATION = "UPDATE addresses SET " + ", ".join(
    f"{c.strip()} = ?" for c in _LOCATION_COLUMNS.split(",")
)
# One statement, so concurrent adds never pass the limit: HAVING (without GROUP BY, so
# SQLite 3.39+) leaves no row to insert once the chat has MAX_ADDRESSES addresses.
_INSERT_ADDRESS = (
    f"INSERT INTO addresses (chat_id, position, name, {_LOCATION_COLUMNS}, notify, pin) "
    "SELECT ?, COALESCE(MAX(position), 0) + 1, ?, ?, ?, ?, ?, ?, ?, ?, ? "
    f"FROM addresses WHERE chat_id = ? HAVING COUNT(*) < ? RETURNING {_ADDRESS_COLUMNS}"
)
_RECIPIENTS = (
    f"SELECT {_ADDRESS_COLUMNS_A}, u.settings_json, "
    "(SELECT COUNT(*) FROM addresses s WHERE s.chat_id = a.chat_id) AS siblings "
    "FROM addresses a JOIN users u ON u.chat_id = a.chat_id "
)
_PIN_SELECT = "SELECT p.*, a.chat_id FROM pinned p JOIN addresses a ON a.id = p.address_id "
_DTEK_STATUS_COLUMNS = (
    "match",
    "phase",
    "outage_class",
    "outage_type",
    "sub_type_raw",
    "start",
    "end_est",
    "groups",
    "first_seen",
    "last_seen",
    "vanished_at",
    "stamp",
    "missing_refreshes",
    "checked_at",
    "dtek_updated_at",
    "updated_at",
)
# An upsert that inserts nothing for a deleted address (never an IntegrityError) and
# overwrites every column of an existing row; never a REPLACE. The SELECT's WHERE also
# keeps SQLite from reading ON CONFLICT as a join constraint.
_SAVE_DTEK_STATUS = (
    f"INSERT INTO dtek_status (address_id, {', '.join(_DTEK_STATUS_COLUMNS)}) "
    f"SELECT id, {', '.join('?' * len(_DTEK_STATUS_COLUMNS))} FROM addresses WHERE id = ? "
    "ON CONFLICT(address_id) DO UPDATE SET "
    + ", ".join(f"{column} = excluded.{column}" for column in _DTEK_STATUS_COLUMNS)
)

# Appends a version unless it equals the head of its (group_key, day, source) stream.
# Check and insert are one statement, so concurrent writers need no lock.
_INSERT_VERSION = (
    "INSERT INTO schedule_versions "
    "(source, group_key, day, status, slots, hash, source_updated_at, seen_at) "
    "SELECT ?, ?, ?, ?, ?, ?, ?, ? WHERE ("
    "SELECT hash FROM schedule_versions WHERE group_key = ? AND day = ? AND source = ? "
    "ORDER BY id DESC LIMIT 1) IS NOT ?"
)
_INSERT_EVENT = (
    "INSERT OR IGNORE INTO history_events "
    "(kind, at, day, seen_at, source, scope, ref, payload, dedupe_key) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


class Repo:
    """All reads and writes; every write commits immediately.

    History writes (`record_versions`, `record_events`) are the exception: they commit
    once per batch and never raise. Share one instance: settings writes are serialized
    per chat by locks it holds.

    A chat has up to MAX_ADDRESSES addresses, each with at most one pin. Every write that
    a user's button or message can reach is scoped by both the address id and the chat
    (``WHERE id = ? AND chat_id = ?``) and returns a bool or None, so a forged or stale id
    of another chat, or of a deleted address, changes nothing. Deleting a user cascades to
    its addresses, and deleting an address to its pin, so rows of `users` and `addresses`
    are never REPLACEd (REPLACE deletes first, which would cascade).
    """

    def __init__(self, db: Database) -> None:
        self._db = db
        self._settings_locks: defaultdict[int, Lock] = defaultdict(Lock)
        self._address_locks: defaultdict[int, Lock] = defaultdict(Lock)

    def address_lock(self, chat_id: int) -> Lock:
        """Held by callers while they check a chat's addresses and then change them.

        Checks that span rows (the same building, a name already taken) cannot be one
        statement, so a double-tapped button would otherwise add one building twice.
        """
        return self._address_locks[chat_id]

    @property
    def _conn(self) -> aiosqlite.Connection:
        return self._db.conn

    async def _write(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Execute one statement, commit, and return the affected row count."""
        async with self._conn.execute(sql, tuple(params)) as cur:
            count = cur.rowcount
        await self._conn.commit()
        return count

    async def _write_row(self, sql: str, params: Iterable[Any] = ()) -> aiosqlite.Row | None:
        """Execute one statement with RETURNING, commit, and return its first row.

        Like `_write` it never rolls back: the connection is shared, and a rollback would
        undo another coroutine's executed but uncommitted write.
        """
        async with self._conn.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()  # RETURNING rows are produced while stepping
        await self._conn.commit()
        return rows[0] if rows else None

    async def _one(self, sql: str, params: Iterable[Any] = ()) -> aiosqlite.Row | None:
        async with self._conn.execute(sql, tuple(params)) as cur:
            return await cur.fetchone()

    async def _all(self, sql: str, params: Iterable[Any] = ()) -> list[aiosqlite.Row]:
        async with self._conn.execute(sql, tuple(params)) as cur:
            return list(await cur.fetchall())

    # --- users ----------------------------------------------------------------

    async def add_user(
        self, chat_id: int, now: datetime | None = None, *, language: Lang | None = None
    ) -> bool:
        """Register a user; returns False if they already exist.

        ``language`` is stored only when this call inserts the row; an existing row is
        never changed. An invalid language raises ValueError before anything is written.
        """
        settings = json.dumps(UserSettings(language=language).to_json(), ensure_ascii=False)
        created = (now or now_kyiv()).isoformat()
        return (
            await self._write(
                "INSERT OR IGNORE INTO users (chat_id, created_at, settings_json) VALUES (?, ?, ?)",
                (chat_id, created, settings),
            )
            == 1
        )

    async def all_users(self) -> list[tuple[int, datetime]]:
        """Every registered user, with or without an address, as ``(chat_id, created_at)``.

        Ordered by chat id; ``created_at`` comes back in Kyiv time.
        """
        rows = await self._all("SELECT chat_id, created_at FROM users ORDER BY chat_id")
        return [(r["chat_id"], _from_iso(r["created_at"])) for r in rows]

    async def get_settings(self, chat_id: int) -> dict[str, Any] | None:
        """The user's settings dict, or None if the user does not exist."""
        row = await self._one("SELECT settings_json FROM users WHERE chat_id = ?", (chat_id,))
        return json.loads(row["settings_json"]) if row else None

    async def set_settings(self, chat_id: int, settings: dict[str, Any]) -> None:
        """Replace the settings dict; a silent no-op if the user does not exist."""
        await self._write(
            "UPDATE users SET settings_json = ? WHERE chat_id = ?",
            (json.dumps(settings, ensure_ascii=False), chat_id),
        )

    async def get_user_settings(self, chat_id: int) -> UserSettings:
        """Typed settings; defaults if the user does not exist or nothing valid is stored."""
        return UserSettings.from_json(await self.get_settings(chat_id))

    async def set_language_if_unset(self, chat_id: int, lang: Lang) -> bool:
        """Store `lang` as the user's language unless one is stored; True if it was stored.

        The language middleware uses it. It never creates a row (a missing user gives
        False), because on_start's new/known log and announce_update's ``created_at``
        filter depend on that. An invalid stored language counts as unset. It shares the
        chat's lock with `modify_user_settings`, so neither overwrites the other. An
        invalid `lang` raises ValueError when it would be stored.
        """
        async with self._settings_locks[chat_id]:
            raw = await self.get_settings(chat_id)
            if raw is None:
                return False
            settings = UserSettings.from_json(raw)
            if settings.language is not None:
                return False
            await self._write(
                "UPDATE users SET settings_json = ? WHERE chat_id = ?",
                (
                    json.dumps(replace(settings, language=lang).to_json(), ensure_ascii=False),
                    chat_id,
                ),
            )
            return True

    async def update_user_settings(self, chat_id: int, **changes: Any) -> UserSettings:
        """Apply ``changes`` (UserSettings field names) and store; creates the user if missing.

        Raises TypeError for an unknown field and ValueError for an invalid value.
        Returns the stored settings.
        """
        return await self.modify_user_settings(
            chat_id, lambda settings: replace(settings, **changes)
        )

    async def modify_user_settings(
        self, chat_id: int, fn: Callable[[UserSettings], UserSettings]
    ) -> UserSettings:
        """Store ``fn(current settings)``; creates the user if missing.

        Read and write happen under the chat's lock, so concurrent changes to one chat
        never overwrite each other. Nothing is stored if `fn` raises. Returns the stored
        settings.
        """
        async with self._settings_locks[chat_id]:
            settings = fn(await self.get_user_settings(chat_id))
            await self._write(
                "INSERT INTO users (chat_id, created_at, settings_json) VALUES (?, ?, ?) "
                "ON CONFLICT(chat_id) DO UPDATE SET settings_json = excluded.settings_json",
                (
                    chat_id,
                    now_kyiv().isoformat(),
                    json.dumps(settings.to_json(), ensure_ascii=False),
                ),
            )
            return settings

    # --- addresses ------------------------------------------------------------

    async def add_address(
        self,
        chat_id: int,
        location: Location,
        *,
        name: str | None = None,
        notify: bool = True,
        pin: bool = True,
    ) -> Address | None:
        """Add an address after the chat's others; None when it has MAX_ADDRESSES already.

        ``name`` None stores the default name; anything else must be a non-empty str
        (ValueError before any write). The user must exist (IntegrityError otherwise),
        and a bad bank raises IntegrityError too.
        """
        _check_name(name)
        row = await self._write_row(
            _INSERT_ADDRESS,
            (
                chat_id,
                name,
                *_location_params(location),
                int(notify),
                int(pin),
                chat_id,
                MAX_ADDRESSES,
            ),
        )
        return _address(row) if row else None

    async def get_address(self, chat_id: int, address_id: int) -> Address | None:
        """The chat's address with that id; None if it is another chat's or gone."""
        row = await self._one(
            f"SELECT {_ADDRESS_COLUMNS} FROM addresses WHERE id = ? AND chat_id = ?",
            (address_id, chat_id),
        )
        return _address(row) if row else None

    async def addresses_of(self, chat_id: int) -> list[Address]:
        """The chat's addresses, the primary first (by position, then id)."""
        rows = await self._all(
            f"SELECT {_ADDRESS_COLUMNS} FROM addresses WHERE chat_id = ? ORDER BY position, id",
            (chat_id,),
        )
        return [_address(r) for r in rows]

    async def all_addresses(self) -> list[Address]:
        """Every address, by position, then chat and id: each chat's primary comes in
        the first round, so jobs that walk the list reach every chat early."""
        rows = await self._all(
            f"SELECT {_ADDRESS_COLUMNS} FROM addresses ORDER BY position, chat_id, id"
        )
        return [_address(r) for r in rows]

    async def groups_in_use(self) -> list[str]:
        """The groups of every stored address, each once, sorted."""
        rows = await self._all("SELECT DISTINCT group_key FROM addresses ORDER BY group_key")
        return [r["group_key"] for r in rows]

    async def update_location(
        self, chat_id: int, address_id: int, location: Location
    ) -> Address | None:
        """Move the chat's address to `location`; None if it is another chat's or gone.

        Its id, position, name, switches and pin row stay (an UPDATE, never a REPLACE,
        which would cascade-delete the pin).
        """
        row = await self._write_row(
            f"{_SET_LOCATION} WHERE id = ? AND chat_id = ? RETURNING {_ADDRESS_COLUMNS}",
            (*_location_params(location), address_id, chat_id),
        )
        return _address(row) if row else None

    async def update_group(self, address_id: int, group_key: str, resolved_at: datetime) -> bool:
        """Store a re-resolved group (background jobs, by id only); False if it is gone."""
        return (
            await self._write(
                "UPDATE addresses SET group_key = ?, resolved_at = ? WHERE id = ?",
                (group_key, resolved_at.isoformat(), address_id),
            )
            == 1
        )

    async def set_bank(self, chat_id: int, address_id: int, bank: Bank | None) -> bool:
        return await self._set_column(chat_id, address_id, "bank", bank)

    async def rename_address(self, chat_id: int, address_id: int, name: str) -> bool:
        """Store a custom name as given; an empty name raises ValueError before any write."""
        _check_name(name)
        return await self._set_column(chat_id, address_id, "name", name)

    async def set_address_notify(self, chat_id: int, address_id: int, notify: bool) -> bool:
        return await self._set_column(chat_id, address_id, "notify", int(notify))

    async def set_address_pin(self, chat_id: int, address_id: int, pin: bool) -> bool:
        return await self._set_column(chat_id, address_id, "pin", int(pin))

    async def _set_column(
        self,
        chat_id: int,
        address_id: int,
        column: Literal["bank", "name", "notify", "pin"],
        value: object,
    ) -> bool:
        """Set one column of the chat's address; False if it is another chat's or gone."""
        return (
            await self._write(
                f"UPDATE addresses SET {column} = ? WHERE id = ? AND chat_id = ?",
                (value, address_id, chat_id),
            )
            == 1
        )

    async def make_primary(self, chat_id: int, address_id: int) -> bool:
        """Make the chat's address its primary by moving it before the others.

        False when it is not this chat's, is gone or is primary already; the caller tells
        these apart by its address list. One statement that sets MIN(position) - 1:
        SQLite checks UNIQUE (chat_id, position) row by row, so renumbering every position
        in one UPDATE would fail, and this needs no transaction.
        """
        return (
            await self._write(
                "UPDATE addresses SET position = "
                "(SELECT MIN(position) FROM addresses m WHERE m.chat_id = ?1) - 1 "
                "WHERE id = ?2 AND chat_id = ?1 "
                "AND position > (SELECT MIN(position) FROM addresses m WHERE m.chat_id = ?1)",
                (chat_id, address_id),
            )
            == 1
        )

    async def delete_address(self, chat_id: int, address_id: int) -> bool:
        """Delete the chat's address and, by cascade, its pin row; False if not found.

        The last address may go too: the chat then has none. The next address by
        position becomes the primary with no write.
        """
        return (
            await self._write(
                "DELETE FROM addresses WHERE id = ? AND chat_id = ?", (address_id, chat_id)
            )
            == 1
        )

    async def recipients(self, group_key: str | None = None) -> list[Recipient]:
        """Every address (optionally of one group) with its chat's settings.

        Ordered by chat, then highest position first, so each chat's primary comes last.
        ``siblings`` counts every address of the chat, other groups' included.
        """
        where, params = ("WHERE a.group_key = ? ", (group_key,)) if group_key else ("", ())
        rows = await self._all(
            f"{_RECIPIENTS}{where}ORDER BY a.chat_id, a.position DESC, a.id DESC", params
        )
        return [_recipient(r) for r in rows]

    async def get_recipient(self, address_id: int) -> Recipient | None:
        row = await self._one(f"{_RECIPIENTS}WHERE a.id = ?", (address_id,))
        return _recipient(row) if row else None

    # --- schedule days --------------------------------------------------------

    async def upsert_schedule_day(self, day: ScheduleDay, fetched_at: datetime) -> bool:
        """Store `day`; returns True if it is new or its hash changed.

        ``fetched_at`` is updated even when the content is unchanged.
        """
        new_hash = day_hash(day)
        row = await self._one(
            "SELECT hash FROM schedule_days WHERE group_key = ? AND day = ?",
            (day.group_key, day.day.isoformat()),
        )
        await self._write(
            "INSERT OR REPLACE INTO schedule_days "
            "(group_key, day, status, slots, hash, source, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                day.group_key,
                day.day.isoformat(),
                day.status.value,
                _encode_slots(day.slots),
                new_hash,
                day.source,
                fetched_at.isoformat(),
            ),
        )
        return row is None or row["hash"] != new_hash

    async def get_schedule_record(self, group_key: str, day: date) -> StoredScheduleDay | None:
        row = await self._one(
            "SELECT * FROM schedule_days WHERE group_key = ? AND day = ?",
            (group_key, day.isoformat()),
        )
        return _schedule_record(row) if row else None

    async def get_schedule_day(self, group_key: str, day: date) -> ScheduleDay | None:
        record = await self.get_schedule_record(group_key, day)
        return record.day if record else None

    async def prune_schedule_days(self, before: date) -> int:
        """Delete days strictly before `before`; returns the number deleted."""
        return await self._write("DELETE FROM schedule_days WHERE day < ?", (before.isoformat(),))

    # --- planned days ---------------------------------------------------------

    async def upsert_planned_day(
        self, day: ScheduleDay, source: str, captured_at: datetime
    ) -> bool:
        """Keep `day`'s slots as the planned schedule of its group and date.

        Only a SCHEDULE_APPLIES day is a planned schedule; any other status raises
        ValueError. Returns True if the copy is new or its slots changed; ``source`` and
        ``captured_at`` are updated either way.
        """
        if day.status is not DayStatus.SCHEDULE_APPLIES:
            raise ValueError(
                f"a planned day must be {DayStatus.SCHEDULE_APPLIES.value}, got {day.status.value}"
            )
        new_hash = day_hash(day)
        row = await self._one(
            "SELECT hash FROM planned_days WHERE group_key = ? AND day = ?",
            (day.group_key, day.day.isoformat()),
        )
        await self._write(
            "INSERT OR REPLACE INTO planned_days "
            "(group_key, day, slots, hash, source, captured_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                day.group_key,
                day.day.isoformat(),
                _encode_slots(day.slots),
                new_hash,
                source,
                captured_at.isoformat(),
            ),
        )
        return row is None or row["hash"] != new_hash

    async def get_planned_record(self, group_key: str, day: date) -> StoredPlannedDay | None:
        row = await self._one(
            "SELECT * FROM planned_days WHERE group_key = ? AND day = ?",
            (group_key, day.isoformat()),
        )
        return _planned_record(row) if row else None

    async def get_planned_day(self, group_key: str, day: date) -> ScheduleDay | None:
        """The planned schedule (status SCHEDULE_APPLIES, the stored source), or None."""
        record = await self.get_planned_record(group_key, day)
        return record.day if record else None

    # --- source state ---------------------------------------------------------

    async def get_source_state(self, source: str) -> SourceState:
        """Stored state, or a fresh default state if the source was never seen."""
        row = await self._one("SELECT * FROM source_state WHERE source = ?", (source,))
        return _source_state(row) if row else SourceState(source)

    async def set_source_state(self, state: SourceState) -> None:
        await self._write(
            "INSERT OR REPLACE INTO source_state (source, etag, last_ok_at, last_attempt_at, "
            "consecutive_failures, last_error, stale_alert_sent) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                state.source,
                state.etag,
                _dt(state.last_ok_at),
                _dt(state.last_attempt_at),
                state.consecutive_failures,
                state.last_error,
                int(state.stale_alert_sent),
            ),
        )

    async def record_source_ok(self, source: str, now: datetime, etag: str | None = None) -> None:
        """Mark a successful fetch: reset failures and the stale alert; keep the ETag if None.

        The first success after failures is recorded in the history as SOURCE_UP.
        """
        before = await self.get_source_state(source)
        await self._write(
            "INSERT INTO source_state (source, etag, last_ok_at, last_attempt_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(source) DO UPDATE SET "
            "etag = COALESCE(excluded.etag, etag), last_ok_at = excluded.last_ok_at, "
            "last_attempt_at = excluded.last_attempt_at, consecutive_failures = 0, "
            "last_error = NULL, stale_alert_sent = 0",
            (source, etag, now.isoformat(), now.isoformat()),
        )
        if before.consecutive_failures > 0:
            payload = {
                "failures": before.consecutive_failures,
                "last_ok_at": _dt(before.last_ok_at),
            }
            await self.record_events(
                [HistoryEvent(HistoryKind.SOURCE_UP, now, source, payload=payload)], now
            )

    async def record_source_failure(self, source: str, now: datetime, error: str) -> None:
        """Count a failed fetch; the first failure after a success is recorded as SOURCE_DOWN."""
        before = await self.get_source_state(source)
        await self._write(
            "INSERT INTO source_state (source, last_attempt_at, consecutive_failures, last_error) "
            "VALUES (?, ?, 1, ?) ON CONFLICT(source) DO UPDATE SET "
            "last_attempt_at = excluded.last_attempt_at, "
            "consecutive_failures = consecutive_failures + 1, last_error = excluded.last_error",
            (source, now.isoformat(), error),
        )
        if before.consecutive_failures == 0:
            payload = {"error": error[:HISTORY_ERROR_CHARS], "last_ok_at": _dt(before.last_ok_at)}
            await self.record_events(
                [HistoryEvent(HistoryKind.SOURCE_DOWN, now, source, payload=payload)], now
            )

    # --- emergency state ------------------------------------------------------

    async def get_emergency_state(self, scope: str) -> EmergencyRecord | None:
        row = await self._one("SELECT * FROM emergency_state WHERE scope = ?", (scope,))
        return _emergency(row) if row else None

    async def all_emergency_states(self) -> list[EmergencyRecord]:
        rows = await self._all("SELECT * FROM emergency_state ORDER BY scope")
        return [_emergency(r) for r in rows]

    async def set_emergency_state(self, record: EmergencyRecord) -> None:
        await self._write(
            "INSERT OR REPLACE INTO emergency_state "
            "(scope, active, kind, started_at, ended_at, evidence) VALUES (?, ?, ?, ?, ?, ?)",
            (
                record.scope,
                int(record.active),
                record.kind,
                _dt(record.started_at),
                _dt(record.ended_at),
                record.evidence,
            ),
        )

    # --- Telegram feed --------------------------------------------------------

    async def get_last_post_id(self, channel: str) -> int | None:
        row = await self._one("SELECT last_post_id FROM tg_feed WHERE channel = ?", (channel,))
        return row["last_post_id"] if row else None

    async def set_last_post_id(self, channel: str, post_id: int) -> None:
        await self._write(
            "INSERT OR REPLACE INTO tg_feed (channel, last_post_id) VALUES (?, ?)",
            (channel, post_id),
        )

    # --- pinned messages (one per address) -------------------------------------

    async def get_pin(self, address_id: int) -> PinRecord | None:
        row = await self._one(f"{_PIN_SELECT}WHERE p.address_id = ?", (address_id,))
        return _pin_record(row) if row else None

    async def chat_pins(self, chat_id: int) -> list[PinRecord]:
        """The pins of the chat's addresses, the primary's first (by position, then id)."""
        rows = await self._all(
            f"{_PIN_SELECT}WHERE a.chat_id = ? ORDER BY a.position, a.id", (chat_id,)
        )
        return [_pin_record(r) for r in rows]

    async def save_pin(self, record: PinRecord) -> bool:
        """Store the address's pin, replacing its previous one.

        False when the address is gone or is not `record.chat_id`'s; never an
        IntegrityError. The SELECT's WHERE also keeps SQLite from reading ON CONFLICT
        as a join constraint.
        """
        return (
            await self._write(
                "INSERT INTO pinned (address_id, message_id, day, content_hash, heading, "
                "kind, lang) SELECT id, ?, ?, ?, ?, ?, ? FROM addresses "
                "WHERE id = ? AND chat_id = ? "
                "ON CONFLICT(address_id) DO UPDATE SET message_id = excluded.message_id, "
                "day = excluded.day, content_hash = excluded.content_hash, "
                "heading = excluded.heading, kind = excluded.kind, lang = excluded.lang",
                (
                    record.message_id,
                    record.day.isoformat(),
                    record.content_hash,
                    record.heading,
                    record.kind,
                    record.lang,
                    record.address_id,
                    record.chat_id,
                ),
            )
            == 1
        )

    async def delete_pin(self, address_id: int) -> bool:
        return await self._write("DELETE FROM pinned WHERE address_id = ?", (address_id,)) == 1

    # --- DTEK house status (one row per address; the DTEK poller writes it) ---------

    async def save_dtek_statuses(self, statuses: Iterable[DtekStatus]) -> int:
        """Store each address's status, replacing its previous one, in one transaction.

        A status of a deleted address is skipped (never an IntegrityError). Returns the
        number of rows written. Like `_write` it never rolls back.
        """
        params = [_dtek_status_params(status) for status in statuses]
        if not params:
            return 0
        async with self._conn.executemany(_SAVE_DTEK_STATUS, params) as cur:
            count = cur.rowcount
        await self._conn.commit()
        return count

    async def dtek_status(self, address_id: int) -> DtekStatus | None:
        row = await self._one("SELECT * FROM dtek_status WHERE address_id = ?", (address_id,))
        return _dtek_status(row) if row else None

    async def dtek_statuses(self, address_ids: Iterable[int]) -> dict[int, DtekStatus]:
        """The stored statuses of those addresses, by address id; ids without one are
        left out."""
        ids = sorted(set(address_ids))
        if not ids:
            return {}
        marks = ", ".join("?" * len(ids))
        rows = await self._all(
            f"SELECT * FROM dtek_status WHERE address_id IN ({marks}) ORDER BY address_id", ids
        )
        return {row["address_id"]: _dtek_status(row) for row in rows}

    async def all_dtek_statuses(self) -> dict[int, DtekStatus]:
        """Every stored status, by address id (in id order)."""
        rows = await self._all("SELECT * FROM dtek_status ORDER BY address_id")
        return {row["address_id"]: _dtek_status(row) for row in rows}

    async def delete_dtek_status(self, address_id: int) -> bool:
        """Forget an address's status, e.g. once it moved to another house, which the row
        does not describe; False when it had none. The poller writes a new one."""
        sql = "DELETE FROM dtek_status WHERE address_id = ?"
        return await self._write(sql, (address_id,)) == 1

    # --- deliveries -----------------------------------------------------------

    async def mark_delivered(
        self, event_key: str, chat_id: int, now: datetime | None = None
    ) -> bool:
        """Record a delivery; returns False if this event already reached this chat."""
        sent_at = (now or now_kyiv()).isoformat()
        return (
            await self._write(
                "INSERT OR IGNORE INTO deliveries (event_key, chat_id, sent_at) VALUES (?, ?, ?)",
                (event_key, chat_id, sent_at),
            )
            == 1
        )

    async def unmark_delivered(self, event_key: str, chat_id: int) -> bool:
        """Forget a delivery so it can be sent again; returns False if none was recorded."""
        return (
            await self._write(
                "DELETE FROM deliveries WHERE event_key = ? AND chat_id = ?",
                (event_key, chat_id),
            )
            == 1
        )

    async def prune_deliveries(self, before: datetime) -> int:
        """Delete deliveries sent strictly before `before`; returns the number deleted.

        Compares moments, not strings: stored offsets differ across a DST change.
        """
        return await self._write(
            "DELETE FROM deliveries WHERE julianday(sent_at) < julianday(?)",
            (before.isoformat(),),
        )

    # --- history (append-only) ------------------------------------------------

    async def record_versions(
        self,
        days: Iterable[ScheduleDay],
        seen_at: datetime,
        updated_at: Mapping[str, datetime] | datetime | None = None,
    ) -> int:
        """Append each day that differs from the head of its (group, day, source) stream.

        ``updated_at`` is the source's own update time: per group (a missing group gets
        none) or one time for every day. Returns the number of versions added;
        best-effort, see `_append_history`.
        """
        rows = (_version_row(day, seen_at, updated_at) for day in days)
        return await self._append_history("schedule versions", _INSERT_VERSION, rows)

    async def record_events(self, events: Iterable[HistoryEvent], seen_at: datetime) -> int:
        """Append `events`, skipping any whose key is already stored.

        Returns the number added; best-effort, see `_append_history`.
        """
        rows = (_event_row(event, seen_at) for event in events)
        return await self._append_history("events", _INSERT_EVENT, rows)

    async def _append_history(self, what: str, sql: str, rows: Iterable[tuple[Any, ...]]) -> int:
        """Run `sql` once per row, commit once, and return the number of rows inserted.

        Never raises (CancelledError aside): a failure is logged as a warning and gives 0.
        Never rolls back either: the connection is shared, and a rollback would undo
        another coroutine's executed but uncommitted write. SQLite has already undone the
        failed statement, and rows inserted before it are valid; the next commit keeps them.
        """
        try:
            params = list(rows)
            if not params:
                return 0
            async with self._conn.executemany(sql, params) as cur:
                count = cur.rowcount
            await self._conn.commit()
        except Exception as exc:
            log.warning("History not recorded (%s): %s", what, exc)
            return 0
        return count

    async def schedule_versions(
        self,
        group_key: str | None = None,
        day: date | None = None,
        source: str | None = None,
        *,
        since: date | None = None,
        until: date | None = None,
    ) -> list[ScheduleVersion]:
        """Stored versions in insertion (id) order, optionally of one group, day or source,
        and of the days from `since` to `until` (both included)."""
        conditions = [
            (sql, value.isoformat() if isinstance(value, date) else value)
            for sql, value in (
                ("group_key = ?", group_key),
                ("day = ?", day),
                ("source = ?", source),
                ("day >= ?", since),  # ISO dates compare correctly as strings
                ("day <= ?", until),
            )
            if value is not None
        ]
        where = f"WHERE {' AND '.join(sql for sql, _ in conditions)} " if conditions else ""
        rows = await self._all(
            f"SELECT * FROM schedule_versions {where}ORDER BY id", [v for _, v in conditions]
        )
        return [_version_record(r) for r in rows]

    async def history_events(self, kind: HistoryKind | None = None) -> list[StoredEvent]:
        """Stored events in insertion (id) order, optionally of one kind.

        Events of a kind this code does not know are skipped.
        """
        where, params = ("WHERE kind = ? ", (kind.value,)) if kind else ("", ())
        rows = await self._all(f"SELECT * FROM history_events {where}ORDER BY id", params)
        return [e for r in rows if (e := _stored_event(r)) is not None]

    async def history_events_between(
        self, start: datetime, end: datetime, kind: HistoryKind | None = None
    ) -> list[StoredEvent]:
        """Stored events that happened (``at``) from `start` up to but not including `end`,
        in insertion (id) order, optionally of one kind.

        Compares moments, not strings: stored offsets differ across a DST change. Events
        of a kind this code does not know are skipped.
        """
        sql = (
            "SELECT * FROM history_events "
            "WHERE julianday(at) >= julianday(?) AND julianday(at) < julianday(?)"
        )
        params = [start.isoformat(), end.isoformat()]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind.value)
        rows = await self._all(f"{sql} ORDER BY id", params)
        return [e for r in rows if (e := _stored_event(r)) is not None]

    async def history_counts(self) -> tuple[int, int]:
        """How many schedule versions and history events are stored."""
        row = await self._one(
            "SELECT (SELECT COUNT(*) FROM schedule_versions), (SELECT COUNT(*) FROM history_events)"
        )
        return (row[0], row[1]) if row else (0, 0)
