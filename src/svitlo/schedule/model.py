"""Source-independent schedule model and normalization of YASNO and the DTEK mirror.

A `ScheduleDay` is one group's schedule for one Kyiv local date: a status plus 48
wall-clock half-hour slots. Group keys are opaque strings such as ``"57.1"``.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from enum import StrEnum
from itertools import groupby
from typing import Any

from svitlo.timeutil import KYIV, MINUTES_PER_DAY, SLOT_MINUTES, SLOTS_PER_DAY

log = logging.getLogger(__name__)


class SlotState(StrEnum):
    ON = "on"
    OFF = "off"
    POSSIBLE = "possible"
    UNKNOWN = "unknown"


class DayStatus(StrEnum):
    SCHEDULE_APPLIES = "schedule_applies"
    NO_OUTAGES = "no_outages"
    EMERGENCY = "emergency"
    WAITING = "waiting"
    UNKNOWN = "unknown"


PUBLISHED_STATUSES = frozenset({DayStatus.SCHEDULE_APPLIES, DayStatus.NO_OUTAGES})
"""Day statuses whose slots are a published schedule (shown for tomorrow, announced once)."""


@dataclass(frozen=True, slots=True)
class ScheduleDay:
    group_key: str
    day: date
    status: DayStatus
    slots: tuple[SlotState, ...]
    source: str

    def __post_init__(self) -> None:
        if len(self.slots) != SLOTS_PER_DAY:
            raise ValueError(f"expected {SLOTS_PER_DAY} slots, got {len(self.slots)}")


# --- YASNO -------------------------------------------------------------------

_YASNO_SLOT = {
    "Definite": SlotState.OFF,
    "NotPlanned": SlotState.ON,
    "Possible": SlotState.POSSIBLE,
    "Unknown": SlotState.UNKNOWN,
}

_YASNO_STATUS = {
    "ScheduleApplies": DayStatus.SCHEDULE_APPLIES,
    "NoOutages": DayStatus.NO_OUTAGES,
    "EmergencyShutdowns": DayStatus.EMERGENCY,
    "WaitingForSchedule": DayStatus.WAITING,
}


def from_yasno(payload: Mapping[str, Any], source: str = "yasno") -> list[ScheduleDay]:
    """Normalize a YASNO ``planned-outages`` response into schedule days.

    Each group holds day objects (currently under ``today``/``tomorrow``); any value
    with a ``date`` field is treated as a day, and the day is keyed by that date (see
    `_yasno_date`). Should two days of one group land on one date, the first is kept and
    the other is logged: a silent overwrite once replaced today by an unpublished
    tomorrow (2026-10-25).
    """
    days: list[ScheduleDay] = []
    for group_key, group in payload.items():
        if not isinstance(group, Mapping):
            continue
        seen: set[date] = set()
        for label, raw_day in group.items():
            if not isinstance(raw_day, Mapping) or "date" not in raw_day:
                continue
            try:
                day = _yasno_day(str(group_key), raw_day, source)
            except (KeyError, TypeError, ValueError, OverflowError):
                log.warning("YASNO: skipping malformed day %s/%s", group_key, label, exc_info=True)
                continue
            if day.day in seen:
                log.warning("YASNO: two days for %s on %s; keeping the first", group_key, day.day)
                continue
            seen.add(day.day)
            days.append(day)
    return days


def yasno_updated_on(payload: Mapping[str, Any]) -> dict[str, datetime]:
    """Each group's ``updatedOn`` stamp from a YASNO ``planned-outages`` response.

    Stamps come back in Kyiv time. A group without a string stamp is left out, and so
    is a stamp that is malformed or has no offset (noted at debug level).
    """
    stamps: dict[str, datetime] = {}
    for group_key, group in payload.items():
        if not isinstance(group, Mapping) or not isinstance(raw := group.get("updatedOn"), str):
            continue
        try:
            stamp = datetime.fromisoformat(raw)
            local = stamp.astimezone(KYIV) if stamp.tzinfo is not None else None
        except (ValueError, OverflowError):  # 9999-12-31T23:59:59+00:00 overflows in Kyiv
            log.debug("YASNO: malformed updatedOn %r for %s", raw, group_key)
            continue
        if local is None:
            log.debug("YASNO: updatedOn %r for %s has no offset", raw, group_key)
            continue
        stamps[str(group_key)] = local
    return stamps


def _yasno_date(raw: str) -> date:
    """The day a YASNO ``date`` names. A midnight is its own calendar date whatever its
    offset: on 2026-10-25 YASNO still wrote the summer offset, and tomorrow's
    2026-10-26T00:00:00+03:00 is 23:00 on 10-25 in Kyiv winter time. Any other time
    is read in Kyiv time."""
    stamp = datetime.fromisoformat(raw)
    if stamp.tzinfo is None or stamp.time() == time(0):
        return stamp.date()
    return stamp.astimezone(KYIV).date()


def _yasno_day(group_key: str, raw: Mapping[str, Any], source: str) -> ScheduleDay:
    day = _yasno_date(raw["date"])
    raw_status = raw.get("status")
    status = _YASNO_STATUS.get(raw_status, DayStatus.UNKNOWN)
    if status is DayStatus.UNKNOWN:
        log.warning("YASNO: unknown day status %r for %s on %s", raw_status, group_key, day)

    raw_slots = raw.get("slots") or []
    if not raw_slots:
        fill = SlotState.ON if status is DayStatus.NO_OUTAGES else SlotState.UNKNOWN
        return ScheduleDay(group_key, day, status, (fill,) * SLOTS_PER_DAY, source)

    slots = [SlotState.UNKNOWN] * SLOTS_PER_DAY
    for raw_slot in raw_slots:
        start, end = int(raw_slot["start"]), int(raw_slot["end"])
        if end > MINUTES_PER_DAY:
            log.warning(
                "YASNO: slot %s-%s beyond %s minutes for %s on %s; clipped",
                start,
                end,
                MINUTES_PER_DAY,
                group_key,
                day,
            )
            end = MINUTES_PER_DAY
        raw_type = raw_slot.get("type")
        state = _YASNO_SLOT.get(raw_type)
        if state is None:
            log.warning("YASNO: unknown slot type %r for %s on %s", raw_type, group_key, day)
            state = SlotState.UNKNOWN
        first = max(start, 0) // SLOT_MINUTES
        last = -(-end // SLOT_MINUTES)  # ceil: a partial slot counts as covered
        for i in range(first, last):
            slots[i] = state
    return ScheduleDay(group_key, day, status, tuple(slots), source)


# --- DTEK mirror -------------------------------------------------------------

_MIRROR_CELL = {
    "yes": (SlotState.ON, SlotState.ON),
    "no": (SlotState.OFF, SlotState.OFF),
    "first": (SlotState.OFF, SlotState.ON),
    "second": (SlotState.ON, SlotState.OFF),
    "maybe": (SlotState.POSSIBLE, SlotState.POSSIBLE),
    "mfirst": (SlotState.POSSIBLE, SlotState.ON),
    "msecond": (SlotState.ON, SlotState.POSSIBLE),
}
_UNKNOWN_CELL = (SlotState.UNKNOWN, SlotState.UNKNOWN)
DTEK_GROUP_PREFIX = "GPV"
"""DTEK's prefix before a group key ("GPV37.1"), in the mirror and in getHomeNum records."""
_HOURS = SLOTS_PER_DAY // 2


def from_mirror(payload: Mapping[str, Any], source: str = "mirror") -> list[ScheduleDay]:
    """Normalize the community mirror's ``kyiv.json`` (``fact.data``) into schedule days.

    Keys of ``fact.data`` are unix timestamps of Kyiv midnight. The mirror has no day
    status, so a published day is reported as ``SCHEDULE_APPLIES`` (as YASNO does).
    """
    data = (payload.get("fact") or {}).get("data") or {}
    days: list[ScheduleDay] = []
    for ts, groups in data.items():
        try:
            day = datetime.fromtimestamp(int(ts), KYIV).date()
        except (TypeError, ValueError, OverflowError):
            log.warning("mirror: skipping bad day key %r", ts)
            continue
        if not isinstance(groups, Mapping):
            continue
        for raw_key, cells in groups.items():
            if not isinstance(cells, Mapping):
                continue
            group_key = str(raw_key).removeprefix(DTEK_GROUP_PREFIX)
            days.append(_mirror_day(group_key, day, cells, source))
    return days


def _mirror_day(group_key: str, day: date, cells: Mapping[str, Any], source: str) -> ScheduleDay:
    extra = [k for k in cells if not (str(k).isdigit() and 1 <= int(k) <= _HOURS)]
    if extra:
        log.warning("mirror: ignoring hour keys %s for %s on %s", extra, group_key, day)
    slots: list[SlotState] = []
    for hour in range(1, _HOURS + 1):
        value = cells.get(str(hour))
        pair = _MIRROR_CELL.get(value) if isinstance(value, str) else None
        if pair is None:
            if value is not None:
                log.warning("mirror: unknown cell %r for %s on %s", value, group_key, day)
            pair = _UNKNOWN_CELL
        slots.extend(pair)
    return ScheduleDay(group_key, day, DayStatus.SCHEDULE_APPLIES, tuple(slots), source)


# --- Helpers -----------------------------------------------------------------


def day_hash(day: ScheduleDay) -> str:
    """Stable content hash over status and slots (not group, date or source)."""
    content = day.status.value + ":" + ",".join(s.value for s in day.slots)
    return hashlib.sha256(content.encode()).hexdigest()


def slot_ranges(slots: Iterable[SlotState]) -> list[tuple[SlotState, int, int]]:
    """Every merged run of equal slots in time order, as ``(state, start_minute, end_minute)``.

    Minutes count from the start of the first slot, so joined days run past 1440. The
    ranges cover every slot without gaps; the end is exclusive.
    """
    ranges: list[tuple[SlotState, int, int]] = []
    start = 0
    for state, run in groupby(slots):
        end = start + sum(1 for _ in run)
        ranges.append((state, start * SLOT_MINUTES, end * SLOT_MINUTES))
        start = end
    return ranges


def day_ranges(day: ScheduleDay) -> list[tuple[SlotState, int, int]]:
    """`slot_ranges` of one day: its runs from 0 to 1440 minutes."""
    return slot_ranges(day.slots)


def comparable(day: ScheduleDay) -> ScheduleDay:
    """`day` with NO_OUTAGES read as SCHEDULE_APPLIES.

    The mirror has no day status and reports such a day as an all-ON schedule, so a
    switch between YASNO and the mirror must not look like a schedule change.
    """
    if day.status is DayStatus.NO_OUTAGES:
        return replace(day, status=DayStatus.SCHEDULE_APPLIES)
    return day


def without_possible(day: ScheduleDay) -> ScheduleDay:
    """`day` with possible outages read as power on, as a user who hides ❔ ranges sees it."""
    if SlotState.POSSIBLE not in day.slots:
        return day
    slots = tuple(SlotState.ON if s is SlotState.POSSIBLE else s for s in day.slots)
    return replace(day, slots=slots)


def no_data_day(group_key: str, day: date) -> ScheduleDay:
    """Placeholder for a group and day with nothing stored yet."""
    return ScheduleDay(
        group_key, day, DayStatus.UNKNOWN, (SlotState.UNKNOWN,) * SLOTS_PER_DAY, "none"
    )


def outage_windows(day: ScheduleDay) -> list[tuple[int, int]]:
    """Merged OFF runs as ``(start_minute, end_minute)``, end exclusive."""
    return [(start, end) for state, start, end in day_ranges(day) if state is SlotState.OFF]


def first_future_slot(day: date, now: datetime) -> int:
    """Index of the first slot of `day` that ends after `now`, on the Kyiv wall clock.

    0 for a day after `now`'s Kyiv date, SLOTS_PER_DAY for a day before it. Slot i ends
    at (i + 1) * SLOT_MINUTES minutes, so a slot ending exactly at `now` is past.
    """
    local = now.astimezone(KYIV)
    today = local.date()
    if day > today:
        return 0
    if day < today:
        return SLOTS_PER_DAY
    return (local.hour * 60 + local.minute) // SLOT_MINUTES


def future_changed(old: ScheduleDay | None, new: ScheduleDay, now: datetime) -> bool:
    """Whether `new` differs from `old` in a way that still matters at `now`.

    A status change always counts. For today only slots that end after `now` are
    compared; for future days every slot is. Days already over never count.
    """
    if old is None:
        return True
    if old.status != new.status:
        return True
    first = first_future_slot(new.day, now)
    return old.slots[first:] != new.slots[first:]
