"""Whether there is power at an address: DTEK's house status read with the schedule.

Pure: no I/O and no clock (``now`` is a parameter). Callers pass the address's stored
`DtekStatus` (the DTEK poller is its only writer) and the stored days as `shown_days`
reads them; `power_status` combines them, `status_line` words it for the «💡» answer and
`pin_line` for the pinned message. The DTEK notices (`svitlo.engine.notifier`) read the plan
with `plan_now`, show times with `clock_text` and start a line with a reason through
`capitalized`.

The rules, as decided on 2026-10-24:
- DTEK's records leave scheduled outages out, so no record means power only together with
  the plan: «🟢 Свет есть» needs fresh data, no record and the plan on right now. With the
  plan off, possible or unknown, or on an emergency day, the line says that instead.
- Data is fresh while the last answer for the street is less than `STALE_AFTER` old. A
  stale row (its line tells the time of the last data), a house DTEK does not know or does
  not watch, or no row at all (also with the kill switch off) give a «❔» line and the plan
  on a line of its own.
- The pin line exists only for an open record that is no stabilization, or for such a
  record whose estimated end passed (``expired_unclear``); it carries no clock.

Every interval is real time (`timeutil.elapsed`); slots are on the Kyiv wall clock, so the
repeated hour of a DST change reads one slot twice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import assert_never

from svitlo.bot.render import utf16_len
from svitlo.bot.texts import Texts
from svitlo.emergency.dtek_house import DtekRecord, OutageClass, Phase
from svitlo.schedule.model import (
    PUBLISHED_STATUSES,
    DayStatus,
    ScheduleDay,
    SlotState,
    first_future_slot,
)
from svitlo.storage.repo import DtekMatch, DtekStatus
from svitlo.timeutil import KYIV, SLOTS_PER_DAY, elapsed, slot_start_dt

STALE_AFTER = timedelta(minutes=30)
"""A street's last DTEK answer this old or older is stale: never «свет есть» from it."""
MAX_PIN_UNITS = 120
"""The longest pin line in UTF-16 units; it sits outside the day body's budget."""
_NO_RECORD = frozenset({Phase.NONE, Phase.CLOSED})
"""Phases in which a house holds no record."""
_NEAR = timedelta(hours=12)
"""A time on another Kyiv day than now still shows as HH:MM when this close."""
_ELLIPSIS = "…"


class PowerKind(StrEnum):
    """What a power status says, one per line of the table in the v9 design."""

    OUTAGE = "outage"  # an open record, not a stabilization one
    STABILIZATION = "stabilization"  # an open stabilization record: a scheduled outage
    EXPIRED = "expired"  # the record vanished near or after its estimated end
    ON = "on"  # no record and the plan on: the only «свет есть»
    PLAN_OFF = "plan_off"  # no record, the plan off
    PLAN_POSSIBLE = "plan_possible"  # no record, a possible outage by the plan
    PLAN_UNKNOWN = "plan_unknown"  # no record, no schedule published for now
    EMERGENCY = "emergency"  # no record on an emergency day
    UNKNOWN_HOUSE = "unknown_house"  # DTEK has no such street or house, or several
    NOT_WATCHED = "not_watched"  # DTEK keeps no status for the house (ОСББ/ЖЕК)
    NO_DATA = "no_data"  # no row: never polled, or the kill switch is off
    STALE = "stale"  # the street's last answer is `STALE_AFTER` old or older


_WITH_PLAN = frozenset(
    {PowerKind.UNKNOWN_HOUSE, PowerKind.NOT_WATCHED, PowerKind.NO_DATA, PowerKind.STALE}
)
"""The kinds without a usable DTEK answer: their line is followed by the plan."""


@dataclass(frozen=True, slots=True)
class PlanNow:
    """The schedule at a moment: the slot state (UNKNOWN when nothing is published for it)
    and when that state ends, None when unknown. On an emergency day ``emergency`` is set
    and the state is the planned schedule's, when known."""

    state: SlotState = SlotState.UNKNOWN
    until: datetime | None = None
    emergency: bool = False


@dataclass(frozen=True, slots=True)
class PowerStatus:
    """What `power_status` found at ``now``: the kind, the plan, the record of the kinds
    that have one (outage, stabilization, expired) and the time of DTEK's data."""

    kind: PowerKind
    plan: PlanNow
    now: datetime
    record: DtekRecord | None = None
    as_of: datetime | None = None
    """DTEK's update stamp, else the last answer for the street: set for fresh data, and
    for stale data that was answered (the time of the last data)."""


@dataclass(frozen=True, slots=True)
class _Plan:
    """One day of the plan: its slots (None when unknown), and whether it is an emergency
    day (the slots are then the planned schedule's)."""

    day: date
    slots: tuple[SlotState, ...] | None
    emergency: bool


def power_status(
    dtek: DtekStatus | None,
    today: ScheduleDay,
    planned: ScheduleDay | None,
    now: datetime,
    *,
    tomorrow: ScheduleDay | None = None,
    planned_tomorrow: ScheduleDay | None = None,
) -> PowerStatus:
    """The power status of an address at `now`.

    `dtek` is the address's stored row (None without one). `today` and `planned` are the
    stored day and, while it is an emergency, its planned schedule, as `shown_days` reads
    them; `tomorrow` and `planned_tomorrow` let the end of the current run pass midnight.
    """
    plan = plan_now(today, planned, now, tomorrow=tomorrow, planned_tomorrow=planned_tomorrow)
    if dtek is None:
        return PowerStatus(PowerKind.NO_DATA, plan, now)
    if dtek.match is DtekMatch.NOT_WATCHED:
        return PowerStatus(PowerKind.NOT_WATCHED, plan, now)
    if dtek.match is not DtekMatch.OK:
        return PowerStatus(PowerKind.UNKNOWN_HOUSE, plan, now)
    if dtek.checked_at is None:  # never answered with a value the bot could read
        return PowerStatus(PowerKind.STALE, plan, now)
    as_of = dtek.dtek_updated_at or dtek.checked_at
    if elapsed(dtek.checked_at, now) >= STALE_AFTER:
        return PowerStatus(PowerKind.STALE, plan, now, as_of=as_of)
    found = dtek.state.record
    if found is not None and dtek.state.phase is Phase.OPEN:
        stabilization = found.outage_class is OutageClass.STABILIZATION
        kind = PowerKind.STABILIZATION if stabilization else PowerKind.OUTAGE
        return PowerStatus(kind, plan, now, found, as_of)
    if found is not None and dtek.state.phase is Phase.EXPIRED_UNCLEAR:
        return PowerStatus(PowerKind.EXPIRED, plan, now, found, as_of)
    if dtek.state.phase not in _NO_RECORD:  # a held phase without its record: not "no record"
        return PowerStatus(PowerKind.STALE, plan, now, as_of=as_of)
    return PowerStatus(_without_record(plan), plan, now, as_of=as_of)


def plan_now(
    today: ScheduleDay,
    planned: ScheduleDay | None,
    now: datetime,
    *,
    tomorrow: ScheduleDay | None = None,
    planned_tomorrow: ScheduleDay | None = None,
) -> PlanNow:
    """The plan at `now` from the stored days (see `power_status`).

    The day of `now`'s Kyiv date is used, `today` or `tomorrow`; a waiting or unknown day
    has no plan, and an emergency day has its planned schedule when it is known. The end
    is the start of the first slot with another state, into the next day while that one's
    plan is known too (and an emergency day only when both are).
    """
    days = {
        plan.day: plan
        for plan in (_plan(today, planned), _plan(tomorrow, planned_tomorrow))
        if plan is not None
    }
    local = now.astimezone(KYIV).date()
    current = days.get(local)
    if current is None:
        return PlanNow()
    if current.slots is None:
        return PlanNow(emergency=current.emergency)
    index = first_future_slot(current.day, now)
    state = current.slots[index]
    if state is SlotState.UNKNOWN:
        return PlanNow(emergency=current.emergency)
    following = days.get(local + timedelta(days=1))
    return PlanNow(state, _run_end(current, current.slots, index, following), current.emergency)


def status_line(status: PowerStatus, t: Texts) -> str:
    """The «💡» answer for one address, in `t`'s language (HTML-safe, no tag)."""
    line = _line(status, t)
    if status.kind in _WITH_PLAN:
        return f"{line}\n{_plan_line(status, t)}"
    if status.as_of is None:
        return line
    return line + t.POWER_FRESHNESS.format(time=clock_text(status.as_of, status.now, t))


def pin_line(status: PowerStatus, t: Texts) -> str | None:
    """The pinned message's line, or None: only for an open record that is no
    stabilization, or for such a record whose estimated end passed. At most
    `MAX_PIN_UNITS` UTF-16 units, cut with «…»."""
    found = status.record
    if found is None or found.outage_class is OutageClass.STABILIZATION:
        return None
    reason = capitalized(_reason(found, t))
    if status.kind is PowerKind.OUTAGE:
        line = t.POWER_PIN.format(reason=reason, eta=_eta(found, status.now, t))
    elif status.kind is PowerKind.EXPIRED:
        line = t.POWER_PIN_EXPIRED.format(reason=reason, ended=_ended(found, status.now, t))
    else:
        return None
    return _cap(line, MAX_PIN_UNITS)


def clock_text(moment: datetime, now: datetime, t: Texts) -> str:
    """`moment` as HH:MM on the Kyiv clock, with its date when it is on another Kyiv day
    than `now` and more than `_NEAR` away (so a bare HH:MM always means the nearest). The
    DTEK notices (`svitlo.engine.notifier`) show their times the same way."""
    local = moment.astimezone(KYIV)
    clock = f"{local:%H:%M}"
    if not _dated(moment, now):
        return clock
    day = Texts.DATE.format(day=local.day, month=t.MONTHS_GENITIVE[local.month - 1])
    return t.EMERGENCY_WHEN.format(date=day, time=clock)


def _dated(moment: datetime, now: datetime) -> bool:
    """Whether `clock_text` shows `moment` with its date."""
    local = moment.astimezone(KYIV)
    return local.date() != now.astimezone(KYIV).date() and abs(elapsed(now, moment)) > _NEAR


def capitalized(text: str) -> str:
    """`text` with its first letter in upper case, for a reason that starts a line; unlike
    `str.capitalize` it leaves the rest as it is («ДТЕК» stays)."""
    return text[:1].upper() + text[1:]


# --- helpers ---------------------------------------------------------------------------


def _plan(day: ScheduleDay | None, planned: ScheduleDay | None) -> _Plan | None:
    if day is None:
        return None
    if day.status is DayStatus.EMERGENCY:
        known = (
            planned is not None
            and planned.status in PUBLISHED_STATUSES
            and (planned.group_key, planned.day) == (day.group_key, day.day)
        )
        return _Plan(day.day, _slots(planned) if known else None, emergency=True)
    if day.status in PUBLISHED_STATUSES:
        return _Plan(day.day, _slots(day), emergency=False)
    return _Plan(day.day, None, emergency=False)  # waiting or unknown: nothing published


def _slots(day: ScheduleDay | None) -> tuple[SlotState, ...] | None:
    """A published day's slots; NO_OUTAGES is power on all day, whatever its slots say."""
    if day is None:
        return None
    if day.status is DayStatus.NO_OUTAGES:
        return (SlotState.ON,) * SLOTS_PER_DAY
    return day.slots


def _run_end(
    current: _Plan, slots: tuple[SlotState, ...], index: int, following: _Plan | None
) -> datetime | None:
    """The start of the first slot after `index` whose state differs from the slot at
    `index` (`slots` are `current`'s), looking into `following` (the next day) when
    `current` ends in the same state; None when that is unknown."""
    state = slots[index]
    for later in range(index + 1, SLOTS_PER_DAY):
        if slots[later] is not state:
            return slot_start_dt(current.day, later)
    if following is None or following.slots is None or following.emergency != current.emergency:
        return None
    for later, other in enumerate(following.slots):
        if other is not state:
            return slot_start_dt(following.day, later)
    return None


def _without_record(plan: PlanNow) -> PowerKind:
    if plan.emergency:
        return PowerKind.EMERGENCY
    match plan.state:
        case SlotState.ON:
            return PowerKind.ON
        case SlotState.OFF:
            return PowerKind.PLAN_OFF
        case SlotState.POSSIBLE:
            return PowerKind.PLAN_POSSIBLE
    return PowerKind.PLAN_UNKNOWN


def _line(status: PowerStatus, t: Texts) -> str:
    """The line of `status` without the freshness and the plan line."""
    now = status.now
    match status.kind:
        case PowerKind.OUTAGE:
            found = _record(status)
            return t.POWER_OUTAGE.format(
                reason=_reason(found, t),
                start=clock_text(found.start, now, t),
                eta=_eta(found, now, t),
            )
        case PowerKind.STABILIZATION:
            return t.POWER_STABILIZATION.format(eta=_eta(_record(status), now, t))
        case PowerKind.EXPIRED:
            return t.POWER_EXPIRED.format(ended=capitalized(_ended(_record(status), now, t)))
        case PowerKind.ON:
            return t.POWER_ON
        case PowerKind.PLAN_OFF:
            return t.POWER_PLAN_OFF.format(until=_until(status.plan, now, t))
        case PowerKind.PLAN_POSSIBLE:
            return t.POWER_PLAN_POSSIBLE.format(until=_until(status.plan, now, t))
        case PowerKind.PLAN_UNKNOWN:
            return t.POWER_PLAN_UNKNOWN
        case PowerKind.EMERGENCY:
            return t.POWER_EMERGENCY
        case PowerKind.UNKNOWN_HOUSE:
            return t.POWER_UNKNOWN_HOUSE
        case PowerKind.NOT_WATCHED:
            return t.POWER_NOT_WATCHED
        case PowerKind.NO_DATA:
            return t.POWER_NO_DATA
        case PowerKind.STALE:
            return _stale(status, t)
        case _:
            assert_never(status.kind)


def _stale(status: PowerStatus, t: Texts) -> str:
    """POWER_STALE with the time of the last data, when there was an answer."""
    if status.as_of is None:
        return t.POWER_STALE["never"]
    key = "date" if _dated(status.as_of, status.now) else "time"
    return t.POWER_STALE[key].format(time=clock_text(status.as_of, status.now, t))


def _plan_line(status: PowerStatus, t: Texts) -> str:
    plan = status.plan
    if plan.emergency:
        return t.POWER_PLAN["emergency"]
    if plan.state is SlotState.UNKNOWN:
        return t.POWER_PLAN["unknown"]
    return t.POWER_PLAN[plan.state.value].format(until=_until(plan, status.now, t))


def _record(status: PowerStatus) -> DtekRecord:
    if status.record is None:
        raise ValueError(f"a {status.kind.value} status needs its record")
    return status.record


def _reason(found: DtekRecord, t: Texts) -> str:
    reasons = t.POWER_REASONS
    return reasons.get(found.outage_class.value, reasons[OutageClass.OTHER.value])


def _eta(found: DtekRecord, now: datetime, t: Texts) -> str:
    if found.end_est is None:
        return ""
    return t.POWER_ETA.format(time=clock_text(found.end_est, now, t))


def _ended(found: DtekRecord, now: datetime, t: Texts) -> str:
    if found.end_est is None:
        return t.POWER_ENDED["gone"]
    return t.POWER_ENDED["eta"].format(time=clock_text(found.end_est, now, t))


def _until(plan: PlanNow, now: datetime, t: Texts) -> str:
    if plan.until is None:
        return ""
    return Texts.POWER_UNTIL.format(time=clock_text(plan.until, now, t))


def _cap(text: str, limit: int) -> str:
    """`text`, cut to at most `limit` UTF-16 units with «…» when longer."""
    if utf16_len(text) <= limit:
        return text
    cut = text
    while cut and utf16_len(cut + _ELLIPSIS) > limit:
        cut = cut[:-1]
    return cut.rstrip() + _ELLIPSIS
