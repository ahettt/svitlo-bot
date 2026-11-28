"""The DTEK per-house block of the admin report (v8): what the poll of DTEK's
per-house records did, per Kyiv day and over the report's window.

Pure: the history events and the source's outages are parameters; nothing is read or
logged. Only rows of source `DTEK_HOUSE_SOURCE` count: the hourly ``dtek_poll``
counters, the ``dtek_outage`` transitions and the daily ``dtek_coverage`` rows. Their
payload keys belong to `svitlo.engine.dtek_history`; analytics never imports the engine,
so the names read here are duplicated and a test pins them. A row belongs to the Kyiv day
of its ``at`` (for a ``dtek_poll`` row, its window's start: a window never spans Kyiv
midnight), and times are compared in UTC. A malformed payload value counts as 0 or is
skipped, and never raises.

The source's outages (its SOURCE_DOWN/SOURCE_UP pairs) come from the caller as (start,
end) pairs, the way `svitlo.analytics.report` pairs them for every source; each counts
under the Kyiv day it began, or under the window's first day when it began before it.

Nothing here says that power is on: a closed record means that DTEK closed it, and
``plan_at_start`` is the planned schedule of the record's group at its start, never the
power.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Any

from svitlo.emergency.dtek_house import MAX_SUB_TYPE_CHARS, Change, OutageClass
from svitlo.schedule.model import DayStatus, SlotState
from svitlo.storage.repo import HistoryEvent, HistoryKind, StoredEvent
from svitlo.timeutil import KYIV, elapsed

DTEK_HOUSE_SOURCE = "dtek_house"
"""The source of every DTEK house row (a test pins it to `svitlo.engine.dtek_history`)."""
POLL_SUMS = (
    "requests",
    "stub",
    "forbidden",
    "bad_request",
    "unknown_street",
    "failed",
    "discarded",
    "unreadable",
    "hot",
    "on_demand",
)
"""``dtek_poll`` counters summed over a day or the window."""
POLL_GAUGES = ("houses", "unmatched", "ambiguous_houses", "never_seen", "group_mismatch")
"""``dtek_poll`` gauges taken from the last row of a day or of the window."""
OUTAGE_FIELDS = ("phase", "class", "start", "plan_at_start", "sub_type_raw")
"""The ``dtek_outage`` payload keys read here."""
PLAN_STATES = (*(state.value for state in SlotState), DayStatus.EMERGENCY.value)
"""The values of ``plan_at_start``: the planned slot state, or an emergency day."""
NO_PLAN = "none"
"""The bucket of opened records with no planned schedule known (``plan_at_start`` None)."""

_KINDS = frozenset({HistoryKind.DTEK_POLL, HistoryKind.DTEK_OUTAGE, HistoryKind.DTEK_COVERAGE})
_PHASE_COUNTS = {
    Change.OPEN: "opened",
    Change.CHANGED: "changed",
    Change.EXPIRED: "expired",
    Change.REOPENED: "reopened",
    Change.CLOSED: "closed",
}
# A record seen with DTEK's emergency-outage marker; an expiry or a close only ends one.
_MARKER_SEEN = frozenset({Change.OPEN, Change.CHANGED, Change.REOPENED})
_ZERO = timedelta(0)


@dataclass(frozen=True, slots=True)
class DtekCounts:
    """What the collector did over a day or the window.

    The `POLL_SUMS` are summed over its ``dtek_poll`` rows; the `POLL_GAUGES` are those of
    its last row (in real time), None without a row. ``opened`` … ``closed`` count its
    ``dtek_outage`` rows by phase. ``outages`` counts the source's outages that began in
    it, ``longest`` is the longest of them (None without one).
    """

    requests: int = 0
    stub: int = 0
    forbidden: int = 0
    bad_request: int = 0
    unknown_street: int = 0
    failed: int = 0
    discarded: int = 0
    unreadable: int = 0
    hot: int = 0
    on_demand: int = 0
    houses: int | None = None
    unmatched: int | None = None
    ambiguous_houses: int | None = None
    never_seen: int | None = None
    group_mismatch: int | None = None
    opened: int = 0
    changed: int = 0
    expired: int = 0
    reopened: int = 0
    closed: int = 0
    outages: int = 0
    longest: timedelta | None = None

    @property
    def stub_share(self) -> float | None:
        """Stubs per 100 requests; None without requests."""
        return 100 * self.stub / self.requests if self.requests else None


@dataclass(frozen=True, slots=True)
class DtekDay:
    """The DTEK entry of one Kyiv day: its counts, how many DTEK rows it has, and the
    starts of the records seen with DTEK's emergency-outage marker (class
    ``emergency_city``), each once, in time order. ``empty`` when it has neither a row nor
    an outage of the source: the collector left no trace that day."""

    day: date
    counts: DtekCounts = field(default_factory=DtekCounts)
    rows: int = 0
    markers: tuple[datetime, ...] = ()

    @property
    def empty(self) -> bool:
        return not self.rows and not self.counts.outages


@dataclass(frozen=True, slots=True)
class DtekTotals:
    """The DTEK block of the window's totals, every day of it, today included (it
    describes the collector, not the schedule, so the YASNO «observed» rule does not
    apply).

    ``by_class`` counts the opened records by class, every class in `OutageClass` order;
    ``by_plan`` by ``plan_at_start``, every value of `PLAN_STATES` and then `NO_PLAN`.
    ``sub_types`` are DTEK's own wordings of class ``other``, whitespace collapsed, cut
    to `MAX_SUB_TYPE_CHARS`, each once, in the order first seen.
    """

    counts: DtekCounts
    by_class: tuple[tuple[OutageClass, int], ...]
    by_plan: tuple[tuple[str, int], ...]
    sub_types: tuple[str, ...] = ()


def dtek_days(
    events: Iterable[StoredEvent],
    outages: Iterable[tuple[datetime, datetime]],
    *,
    first: date,
    last: date,
) -> dict[date, DtekDay]:
    """The DTEK entry of every day from the window's first day with a DTEK row or an
    outage of the source up to `last`; empty without any. Days with no trace after that
    first day are `DtekDay.empty`.

    `events` are the report's events (a day before `first` included, which is left out);
    `outages` the (start, end) of each outage of `DTEK_HOUSE_SOURCE`.
    """
    rows = _rows(events, first, last)
    spans = _spans(outages, first, last)
    seen = {day for day, _ in rows} | {day for day, _ in spans}
    if not seen:
        return {}
    start = min(seen)
    tallies = {start + timedelta(days=n): _Tally() for n in range((last - start).days + 1)}
    for day, event in rows:
        tallies[day].add(event)
    for day, length in spans:
        tallies[day].add_outage(length)
    return {day: tally.day(day) for day, tally in tallies.items()}


def dtek_totals(
    events: Iterable[StoredEvent],
    outages: Iterable[tuple[datetime, datetime]],
    *,
    first: date,
    last: date,
) -> DtekTotals | None:
    """The DTEK totals of the days from `first` to `last`; None without a DTEK row or an
    outage of the source in them (the report then shows no DTEK line at all)."""
    rows = _rows(events, first, last)
    spans = _spans(outages, first, last)
    if not rows and not spans:
        return None
    tally = _Tally()
    for _, event in rows:
        tally.add(event)
    for _, length in spans:
        tally.add_outage(length)
    return tally.totals()


def _rows(
    events: Iterable[StoredEvent], first: date, last: date
) -> list[tuple[date, HistoryEvent]]:
    """The DTEK rows of the days from `first` to `last`, each with its Kyiv day."""
    found: list[tuple[date, HistoryEvent]] = []
    for stored in events:
        event = stored.event
        if event.kind in _KINDS and event.source == DTEK_HOUSE_SOURCE:
            day = _kyiv_date(event.at)
            if first <= day <= last:
                found.append((day, event))
    return found


def _spans(
    outages: Iterable[tuple[datetime, datetime]], first: date, last: date
) -> list[tuple[date, timedelta]]:
    """Each outage's day (the day it began, at the earliest `first`) and length."""
    found: list[tuple[date, timedelta]] = []
    for start, end in outages:
        day = max(_kyiv_date(start), first)
        if day <= last:
            found.append((day, max(elapsed(start, end), _ZERO)))
    return found


@dataclass(slots=True)
class _Tally:
    """The counts of a day or the window, row by row."""

    sums: Counter[str] = field(default_factory=Counter)
    gauges: dict[str, int | None] = field(default_factory=lambda: dict.fromkeys(POLL_GAUGES))
    gauges_at: datetime | None = None
    rows: int = 0
    by_class: Counter[OutageClass] = field(default_factory=Counter)
    by_plan: Counter[str] = field(default_factory=Counter)
    sub_types: dict[str, None] = field(default_factory=dict)  # an ordered set
    markers: dict[datetime, datetime] = field(default_factory=dict)  # UTC → Kyiv
    outages: int = 0
    longest: timedelta | None = None

    def add(self, event: HistoryEvent) -> None:
        self.rows += 1
        if event.kind is HistoryKind.DTEK_POLL:
            self._poll(event)
        elif event.kind is HistoryKind.DTEK_OUTAGE:
            self._outage(event)

    def _poll(self, event: HistoryEvent) -> None:
        payload = event.payload
        for key in POLL_SUMS:
            self.sums[key] += _count(payload.get(key))
        at = _utc(event.at)
        if self.gauges_at is None or at >= self.gauges_at:  # a tie: the row written later
            self.gauges = {key: _gauge(payload.get(key)) for key in POLL_GAUGES}
            self.gauges_at = at

    def _outage(self, event: HistoryEvent) -> None:
        payload = event.payload
        phase = _member(Change, payload.get("phase"))
        if phase is None:
            return
        self.sums[_PHASE_COUNTS[phase]] += 1
        outage_class = _member(OutageClass, payload.get("class"))
        if phase is Change.OPEN:
            if outage_class is not None:
                self.by_class[outage_class] += 1
            plan = payload.get("plan_at_start")
            if plan is None:
                self.by_plan[NO_PLAN] += 1
            elif isinstance(plan, str) and plan in PLAN_STATES:
                self.by_plan[plan] += 1
        if outage_class is OutageClass.OTHER:
            raw = payload.get("sub_type_raw")
            if isinstance(raw, str) and (text := " ".join(raw.split())[:MAX_SUB_TYPE_CHARS]):
                self.sub_types.setdefault(text)
        if outage_class is OutageClass.EMERGENCY_CITY and phase in _MARKER_SEEN:
            start = _payload_time(payload.get("start")) or event.at.astimezone(KYIV)
            self.markers.setdefault(_utc(start), start)

    def add_outage(self, length: timedelta) -> None:
        self.outages += 1
        self.longest = length if self.longest is None else max(self.longest, length)

    def counts(self) -> DtekCounts:
        return DtekCounts(
            **{key: self.sums[key] for key in (*POLL_SUMS, *_PHASE_COUNTS.values())},
            **self.gauges,
            outages=self.outages,
            longest=self.longest,
        )

    def day(self, day: date) -> DtekDay:
        markers = tuple(self.markers[at] for at in sorted(self.markers))
        return DtekDay(day, self.counts(), self.rows, markers)

    def totals(self) -> DtekTotals:
        return DtekTotals(
            counts=self.counts(),
            by_class=tuple((c, self.by_class[c]) for c in OutageClass),
            by_plan=tuple((plan, self.by_plan[plan]) for plan in (*PLAN_STATES, NO_PLAN)),
            sub_types=tuple(self.sub_types),
        )


def _member[E: StrEnum](enum: type[E], value: Any) -> E | None:
    """`value` as a member of `enum`; None when it is not one of its values."""
    if not isinstance(value, str):
        return None
    try:
        return enum(value)
    except ValueError:
        return None


def _count(value: Any) -> int:
    """A stored counter; 0 unless a non-negative int (a bool is no count)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _gauge(value: Any) -> int | None:
    """A stored gauge; None unless a non-negative int."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _kyiv_date(value: datetime) -> date:
    return value.astimezone(KYIV).date()


def _payload_time(value: Any) -> datetime | None:
    """A stored ISO time in Kyiv time; None when missing, naive or malformed."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(KYIV) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None
