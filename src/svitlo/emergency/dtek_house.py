"""DTEK per-house outage records (``getHomeNum``) read as outage episodes.

Pure: no I/O, no clock (``now`` is a parameter) and no logging. Every interval goes
through ``timeutil.elapsed()``, and times are compared in UTC: two Kyiv datetimes are
never subtracted. This is the only parser of DTEK records; the client
(``sources/dtek.py``) passes the raw values through.

DTEK's answer maps each house label to a dict ``{sub_type, start_date, end_date, type,
sub_type_reason, voluntarily, cek}``; another client reports a list of them, so both
shapes are read. The page JS treats a house as having no outage when ``sub_type``,
``start_date`` and ``end_date`` are all empty. ``type`` "1" is planned works; with "2",
``sub_type`` names the reason. Times are ``"HH:MM DD.MM.YYYY"`` on the Kyiv wall clock,
and the groups come as ``["GPV37.1"]``. Schedule outages are not in these records, so
no record (or a vanished one) never means that power is on.

Records vanish at their ``end_date``, not when power returns, and DTEK's
``updateTimestamp`` does not change when they do; two of three came back at the next
refresh (about every 15 min) with a new end. So a record gone near or after its ETA only
expires (``expired_unclear``) and is closed after two more DTEK refreshes (or 30 min when
the answers carry no stamp), while a record gone well before its ETA is closed at once.
A closed record means that DTEK closed it, never that power returned.

Callers must:
- never observe the houses of a street whose request failed (a stub, a 400, a transport
  error) or whose ``data`` is empty: no data never closes or expires anything;
- never observe an ambiguous house: ``read_house(None)`` would expire or close a record;
- never log a street or house label.

The poller keeps every house's state in a `HouseBook` and stores it per address (v9,
``dtek_status``); after a restart it seeds the book from those rows (`HouseBook.restore`),
so a record still there opens nothing, and one gone while the bot was down expires or
closes on the first poll. The poller asks once at a record's ETA (v8); a
vanish found late still expires (see ``step``).
"""

import re
from collections.abc import Collection, Hashable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType

from svitlo.schedule.model import DTEK_GROUP_PREFIX
from svitlo.timeutil import KYIV, elapsed

DTEK_TIME_FORMAT = "%H:%M %d.%m.%Y"
MAX_SUB_TYPE_CHARS = 80
"""DTEK's own wording is kept only for class ``other``, cut to this length."""
MAX_RECORD_AGE = timedelta(days=7)
"""Older starts are stale: another client was served a record of 02.07.2025 in 10.2026."""
EXPIRY_WINDOW = timedelta(minutes=10)
"""A record gone at most this long before its ETA (or after it) only expires."""
UNCLEAR_REFRESHES = 2
"""New DTEK stamps without the record that close an expired one."""
UNCLEAR_FALLBACK = timedelta(minutes=30)
"""Without stamps, an expired record closes this long after it vanished."""
PLANNED_TYPE = "1"
ACTIVE_TYPES = frozenset({PLANNED_TYPE, "2"})
_RECORD_TEXTS = ("sub_type", "start_date", "end_date")


class OutageClass(StrEnum):
    ACCIDENT = "accident"
    PLANNED = "planned"
    EMERGENCY_CITY = "emergency_city"
    """The page JS's city-wide marker; first seen live on 2026-10-23."""
    STABILIZATION = "stabilization"
    OTHER = "other"


# Matched in this order against the casefolded sub_type. The city marker «Екстренні
# відключення (Аварійне без застосування графіку погодинних відключень)» also says
# «Аварійне», so it goes first; the word start keeps «Позапланові» out of planned.
_SUB_TYPE_CLASSES: tuple[tuple[re.Pattern[str], OutageClass], ...] = (
    (re.compile(r"\bекстрен"), OutageClass.EMERGENCY_CITY),
    (re.compile(r"\bстабіліз"), OutageClass.STABILIZATION),
    (re.compile(r"\bпланов"), OutageClass.PLANNED),
    (re.compile(r"\bаварій"), OutageClass.ACCIDENT),
)


def parse_dtek_time(raw: object) -> datetime | None:
    """A DTEK time (``"HH:MM DD.MM.YYYY"``, naive Kyiv wall clock) as an aware Kyiv
    datetime with ``fold=0``; None for a non-string, an empty string or a bad value.

    In the repeated hour of 2026-10-25 this takes the first occurrence, so such times
    carry a one-hour ambiguity. Compare DTEK's raw stamps as strings, never as times.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.strptime(raw.strip(), DTEK_TIME_FORMAT).replace(tzinfo=KYIV)
    except (ValueError, OverflowError):
        return None


def classify(type_: str, sub_type: str) -> OutageClass:
    """The class of a record from DTEK's ``type`` and ``sub_type`` wording."""
    text = " ".join(sub_type.split()).casefold()
    for pattern, outage_class in _SUB_TYPE_CLASSES:
        if pattern.search(text):
            return outage_class
    return OutageClass.PLANNED if type_ == PLANNED_TYPE else OutageClass.OTHER


# --- Reading one house ----------------------------------------------------------------


class Skip(StrEnum):
    """Why a house value gave no usable record; the tracker ignores such a read."""

    UNREADABLE = "unreadable"
    """Not a dict or a list of dicts (a stub's page, a scalar)."""
    CEK = "cek"
    """Served by ЦЕК, not DTEK: out of scope."""
    VOLUNTARILY = "voluntarily"
    """DTEK keeps no status for the house and sends users to its ОСББ/ЖЕК."""
    STALE = "stale"
    """Every active record started more than ``MAX_RECORD_AGE`` ago."""
    UNPARSED = "unparsed"
    """An active record without a readable start."""


@dataclass(frozen=True, slots=True)
class DtekRecord:
    start: datetime
    end_est: datetime | None
    """DTEK's estimated end, often a placeholder (start + 4 h): only ever an estimate."""
    type: str
    """DTEK's ``type`` as text: "1" planned works, "2" an accident or another reason."""
    outage_class: OutageClass
    sub_type_raw: str | None = None
    """DTEK's ``sub_type``, whitespace collapsed and cut, only for class ``other``."""


@dataclass(frozen=True, slots=True)
class HouseRead:
    """One house value of one answer, read."""

    groups: tuple[str, ...] = ()
    """Group keys from ``sub_type_reason``, without DTEK's prefix, in order, once each."""
    record: DtekRecord | None = None
    skip: Skip | None = None
    """Set only when the value gave no usable record; never together with ``record``."""
    entries: int = 0
    """How many usable records the value held (the latest start is ``record``)."""


NO_RECORD = HouseRead()
"""A house absent from ``data``: no record, which is not an error."""


def read_house(raw: object, now: datetime) -> HouseRead:
    """Read a house's raw value (``StreetHouses.houses[label]``, or None when the house
    is absent from ``data``) at `now`."""
    if raw is None:
        return NO_RECORD
    if isinstance(raw, Mapping):
        entries: list[Mapping[str, object]] = [raw]
    elif isinstance(raw, list) and all(isinstance(item, Mapping) for item in raw):
        entries = raw
    else:
        return HouseRead(skip=Skip.UNREADABLE)
    groups = _groups(entries)
    if any(entry.get("cek") for entry in entries):
        return HouseRead(groups, skip=Skip.CEK)
    if any(entry.get("voluntarily") for entry in entries):
        return HouseRead(groups, skip=Skip.VOLUNTARILY)
    records: list[DtekRecord] = []
    skipped: set[Skip] = set()
    for entry in entries:
        if not _active(entry):
            continue
        start = parse_dtek_time(entry.get("start_date"))
        if start is None:
            skipped.add(Skip.UNPARSED)
        elif elapsed(start, now) > MAX_RECORD_AGE:
            skipped.add(Skip.STALE)
        else:
            records.append(_record(entry, start))
    if records:
        latest = max(records, key=lambda found: found.start.astimezone(UTC))
        return HouseRead(groups, latest, entries=len(records))
    if skipped:
        # A record DTEK serves in a form we cannot read matters more than an old one.
        return HouseRead(groups, skip=Skip.UNPARSED if Skip.UNPARSED in skipped else Skip.STALE)
    return HouseRead(groups)


def street_counts(reads: Mapping[str, HouseRead]) -> tuple[int, int]:
    """(houses with a record, houses) of one street's answer."""
    return sum(read.record is not None for read in reads.values()), len(reads)


def _text(value: object) -> str:
    """A record field as text; a missing field reads as empty, an int ``type`` as text."""
    return "" if value is None else str(value).strip()


def _active(entry: Mapping[str, object]) -> bool:
    return _text(entry.get("type")) in ACTIVE_TYPES or any(
        _text(entry.get(field)) for field in _RECORD_TEXTS
    )


def _record(entry: Mapping[str, object], start: datetime) -> DtekRecord:
    type_ = _text(entry.get("type"))
    sub_type = " ".join(_text(entry.get("sub_type")).split())
    outage_class = classify(type_, sub_type)
    raw = (sub_type[:MAX_SUB_TYPE_CHARS] or None) if outage_class is OutageClass.OTHER else None
    return DtekRecord(start, parse_dtek_time(entry.get("end_date")), type_, outage_class, raw)


def _groups(entries: list[Mapping[str, object]]) -> tuple[str, ...]:
    found: dict[str, None] = {}
    for entry in entries:
        reason = entry.get("sub_type_reason")
        if not isinstance(reason, list):
            continue
        for item in reason:
            if isinstance(item, str) and (key := item.strip().removeprefix(DTEK_GROUP_PREFIX)):
                found[key] = None
    return tuple(found)


# --- State machine ----------------------------------------------------------------------


class Phase(StrEnum):
    NONE = "none"
    OPEN = "open"
    EXPIRED_UNCLEAR = "expired_unclear"
    """The record vanished near or after its ETA; it may come back with a new end."""
    CLOSED = "closed"
    """DTEK closed the record (never «power returned»); the record is kept."""


class Change(StrEnum):
    """A transition of a house's record; the history stores it as the ``phase``."""

    OPEN = "open"
    CHANGED = "changed"
    EXPIRED = "expired"
    REOPENED = "reopened"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class HouseState:
    phase: Phase = Phase.NONE
    record: DtekRecord | None = None
    """The held record; a closed state keeps it, so its start seen again reopens it."""
    groups: tuple[str, ...] = ()
    """The groups of the last read with the record."""
    first_seen: datetime | None = None
    """When the held record was first seen."""
    last_seen: datetime | None = None
    """When the held record was last seen."""
    vanished_at: datetime | None = None
    stamp: str | None = None
    """DTEK's raw ``updateTimestamp`` of the last observation that moved the state; while
    expired, the stamp new refreshes are counted against."""
    missing_refreshes: int = 0
    """New DTEK stamps without the record since it expired."""


@dataclass(frozen=True, slots=True)
class Transition:
    change: Change
    record: DtekRecord
    """The new record for open, changed and reopened; the held one for expired and
    closed."""
    at: datetime
    """The observation time (the poll), not the record's start."""
    end_prev: datetime | None = None
    """The held ETA, for changed and reopened."""
    groups: tuple[str, ...] = ()


def step(
    state: HouseState, seen: HouseRead, now: datetime, stamp: str | None
) -> tuple[HouseState, list[Transition]]:
    """The next state of a house that was read as `seen` at `now`, and its transitions.

    `stamp` is the answer's raw ``updateTimestamp`` (None when missing). Rules:
    - a skipped read (``seen.skip``) changes nothing;
    - a record on a house without one opens it; the held start again updates it (a new
      ETA or class is ``changed``, after an expiry or a close it is ``reopened``); another
      start closes the held record (when open or expired) and opens the new one;
    - no record while open: gone more than ``EXPIRY_WINDOW`` before the ETA closes it,
      otherwise (also with no ETA, or long after it) it expires;
    - no record while expired: each new stamp counts as a refresh, compared as a string
      (on 2026-10-25 DTEK's naive 03:02 comes after 03:47), and ``UNCLEAR_REFRESHES``
      close it; the first stamp after a vanish without one is only the baseline. Without
      a stamp it closes ``UNCLEAR_FALLBACK`` after it vanished.
    """
    if seen.skip is not None:
        return state, []
    if seen.record is None:
        return _missing(state, now, stamp)
    return _sighted(state, seen.record, seen.groups, now, stamp)


def _sighted(
    state: HouseState,
    record: DtekRecord,
    groups: tuple[str, ...],
    now: datetime,
    stamp: str | None,
) -> tuple[HouseState, list[Transition]]:
    held = state.record
    opened = HouseState(Phase.OPEN, record, groups, first_seen=now, last_seen=now, stamp=stamp)
    if held is None or state.phase is Phase.NONE:
        return opened, [Transition(Change.OPEN, record, now, groups=groups)]
    if not _same_time(held.start, record.start):
        transitions = []
        if state.phase in (Phase.OPEN, Phase.EXPIRED_UNCLEAR):
            transitions.append(Transition(Change.CLOSED, held, now, groups=state.groups))
        transitions.append(Transition(Change.OPEN, record, now, groups=groups))
        return opened, transitions
    if state.phase is not Phase.OPEN:
        reopened = replace(opened, first_seen=state.first_seen)
        return reopened, [
            Transition(Change.REOPENED, record, now, end_prev=held.end_est, groups=groups)
        ]
    if _same_time(held.end_est, record.end_est) and held.outage_class is record.outage_class:
        return replace(state, last_seen=now), []
    changed = replace(state, record=record, groups=groups, last_seen=now, stamp=stamp)
    return changed, [Transition(Change.CHANGED, record, now, end_prev=held.end_est, groups=groups)]


def _missing(
    state: HouseState, now: datetime, stamp: str | None
) -> tuple[HouseState, list[Transition]]:
    held = state.record
    if held is None:
        return state, []
    if state.phase is Phase.OPEN:
        if held.end_est is None or elapsed(now, held.end_est) <= EXPIRY_WINDOW:
            expired = replace(
                state,
                phase=Phase.EXPIRED_UNCLEAR,
                vanished_at=now,
                stamp=stamp,
                missing_refreshes=0,
            )
            return expired, [Transition(Change.EXPIRED, held, now, groups=state.groups)]
        return _closed(replace(state, vanished_at=now, stamp=stamp), held, now)
    if state.phase is not Phase.EXPIRED_UNCLEAR:
        return state, []
    if stamp is None:
        vanished_at = state.vanished_at or now
        if elapsed(vanished_at, now) >= UNCLEAR_FALLBACK:
            return _closed(state, held, now)
        return state, []
    if state.stamp is None:
        return replace(state, stamp=stamp), []
    if stamp == state.stamp:
        return state, []
    refreshed = replace(state, stamp=stamp, missing_refreshes=state.missing_refreshes + 1)
    if refreshed.missing_refreshes >= UNCLEAR_REFRESHES:
        return _closed(refreshed, held, now)
    return refreshed, []


def _closed(
    state: HouseState, held: DtekRecord, now: datetime
) -> tuple[HouseState, list[Transition]]:
    return replace(state, phase=Phase.CLOSED), [
        Transition(Change.CLOSED, held, now, groups=state.groups)
    ]


def _same_time(a: datetime | None, b: datetime | None) -> bool:
    """Whether two optional times are the same instant, compared in UTC."""
    if a is None or b is None:
        return a is b
    return a.astimezone(UTC) == b.astimezone(UTC)


class HouseBook[K: Hashable]:
    """The record state of every tracked house, keyed by the caller's house identity
    (the poll keys it by ``TrackedHouse``). Transitions are pure: time is passed in."""

    def __init__(self) -> None:
        self._states: dict[K, HouseState] = {}

    @property
    def states(self) -> Mapping[K, HouseState]:
        """A read-only snapshot of every observed house's state."""
        return MappingProxyType(dict(self._states))

    def observe(
        self, key: K, seen: HouseRead, now: datetime, stamp: str | None
    ) -> list[Transition]:
        """Apply one read of the house `key` (see ``step``) and return its transitions."""
        state, transitions = step(self._states.get(key, HouseState()), seen, now, stamp)
        self._states[key] = state
        return transitions

    def restore(self, key: K, state: HouseState, now: datetime) -> bool:
        """Seed the house `key` with a state stored before a restart, with no transition.

        A house already tracked keeps its state, and a state whose record started more
        than ``MAX_RECORD_AGE`` before `now` is dropped (DTEK no longer serves such a
        record). Returns whether the state was taken.
        """
        if key in self._states:
            return False
        if state.record is not None and elapsed(state.record.start, now) > MAX_RECORD_AGE:
            return False
        self._states[key] = state
        return True

    def forget(self, keep: Collection[K]) -> None:
        """Silently drop the houses that are no longer tracked."""
        for key in [key for key in self._states if key not in keep]:
            del self._states[key]
