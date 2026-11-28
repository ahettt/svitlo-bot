"""The admin report (/report): what the history holds about DTEK and the sources' health,
per Kyiv day, and the DTEK totals of the window.

`build_report` is pure: the events the handler read and `now` are its parameters.
`render_report` turns the result into HTML messages of at most `MESSAGE_UNITS` each, split
only between blocks: the title first, one block per Kyiv day, the totals last.

Decision (2026-10-24): the report covers DTEK and source
health only (requests, blocks, records). A day block lists the sources' outages, from
their SOURCE_DOWN/SOURCE_UP pairs, then the DTEK per-house collector's lines
(`svitlo.analytics.dtek`) from the window's first day with DTEK data on. The collector's
own outages are summed up in its lines instead of one downtime line each: an isolated
Imperva stub makes a SOURCE_DOWN/SOURCE_UP pair, and listing each would flood the day
blocks. Schedule versions, air-raid alerts and Ukrenergo or channel posts are not read;
outages of the retired alert and Ukrenergo sources (`RETIRED`) still render by name
(`Texts.SOURCE_NAMES`), except one still open when they were retired, which never ends.

An outage is listed under the Kyiv day it began, or under the first day of the report
when it began before it. Times are compared in UTC, measured with `elapsed` and shown on
the Kyiv wall clock.
"""

from __future__ import annotations

import html
import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from svitlo.analytics.dtek import (
    DTEK_HOUSE_SOURCE,
    DtekCounts,
    DtekDay,
    DtekTotals,
    dtek_days,
    dtek_totals,
)
from svitlo.bot.render import utf16_len
from svitlo.bot.texts import Texts
from svitlo.storage.repo import HistoryEvent, HistoryKind, StoredEvent
from svitlo.timeutil import KYIV, elapsed

MESSAGE_UNITS = 4096
"""Telegram's limit for one message, in UTF-16 units."""
ERROR_CHARS = 100
"""How much of a source's error an outage line shows, «…» included."""
LISTED = 5
"""How many DTEK marker times or unknown record types a line shows before «+N»."""
RETIRED = frozenset({"alerts", "ukrenergo"})
"""Sources collected until 2026-10-24 and polled no more: an outage of theirs that was still
open then never gets its SOURCE_UP, so it is left out rather than shown as going on."""

_DAY = timedelta(days=1)
_MINUTE = timedelta(minutes=1)
_ZERO = timedelta(0)
_DAY_END = "24:00"


@dataclass(frozen=True, slots=True)
class Downtime:
    """A source's outage, from a SOURCE_DOWN/SOURCE_UP pair: from its last success (or its
    first failure) to its recovery, or to `now` while it goes on (``ongoing``)."""

    source: str
    start: datetime
    end: datetime
    ongoing: bool
    error: str | None


@dataclass(frozen=True, slots=True)
class ReportDay:
    """One day's block: the sources' outages that began on it (the DTEK collector's left
    out), and its DTEK entry, None before the window's first day with DTEK data."""

    day: date
    downtime: tuple[Downtime, ...] = ()
    dtek: DtekDay | None = None


@dataclass(frozen=True, slots=True)
class Report:
    """The report of the Kyiv days from `first` to `last`, both included. ``totals`` are
    the DTEK totals over every day of the window, today included; None without DTEK data."""

    first: date
    last: date
    days: tuple[ReportDay, ...]
    totals: DtekTotals | None = None


# --- building ----------------------------------------------------------------------


def build_report(
    events: Iterable[StoredEvent], *, first: date, last: date, now: datetime
) -> Report:
    """The report of the days from `first` to `last` (usually today) at `now`.

    `events` are the events from 00:00 Kyiv of the day before `first` up to `now`, so an
    outage that began the day before still has its SOURCE_DOWN.
    """
    events = list(events)
    downtime = _downtime(events, now)
    # The DTEK collector's outages go into its own lines, not one downtime line each.
    dtek_outages = [(d.start, d.end) for d in downtime if d.source == DTEK_HOUSE_SOURCE]
    by_start: defaultdict[date, list[Downtime]] = defaultdict(list)
    for found in downtime:
        if found.source != DTEK_HOUSE_SOURCE:
            by_start[max(_kyiv_date(found.start), first)].append(found)
    dtek = dtek_days(events, dtek_outages, first=first, last=last)
    days = (first + n * _DAY for n in range((last - first).days + 1))
    return Report(
        first=first,
        last=last,
        days=tuple(
            ReportDay(
                day=day,
                downtime=tuple(sorted(by_start[day], key=lambda found: _utc(found.start))),
                dtek=dtek.get(day),
            )
            for day in days
        ),
        totals=dtek_totals(events, dtek_outages, first=first, last=last),
    )


def _downtime(events: Iterable[StoredEvent], now: datetime) -> list[Downtime]:
    """Each source's outages, from its SOURCE_DOWN/SOURCE_UP pairs; an outage with no
    recovery yet runs until `now`, except one of a `RETIRED` source, which never recovers:
    it is left out."""
    found: list[Downtime] = []
    down: dict[str, HistoryEvent] = {}
    for stored in events:
        event = stored.event
        if event.kind is HistoryKind.SOURCE_DOWN:
            down.setdefault(event.source, event)
        elif event.kind is HistoryKind.SOURCE_UP:
            opened = down.pop(event.source, None)
            start = _payload_time(event.payload.get("last_ok_at"))
            if start is None and opened is not None:
                start = opened.at
            if start is not None:
                found.append(Downtime(event.source, start, event.at, False, _error(opened)))
    for source, event in down.items():
        if source in RETIRED:  # no longer polled: never «…–now»
            continue
        start = _payload_time(event.payload.get("last_ok_at")) or event.at
        found.append(Downtime(source, start, now, True, _error(event)))
    return found


def _error(event: HistoryEvent | None) -> str | None:
    error = event.payload.get("error") if event is not None else None
    return " ".join(error.split()) if isinstance(error, str) and error.strip() else None


# --- rendering ---------------------------------------------------------------------


def render_report(report: Report, t: Texts) -> list[str]:
    """The report as HTML messages of at most `MESSAGE_UNITS` each, split between blocks
    (a block longer than a message between its lines): the title in the first, the
    totals in the last."""
    blocks = [
        t.REPORT_TITLE.format(
            start=_date(report.first),
            end=_date(report.last),
            days=(report.last - report.first).days + 1,
        ),
        *(_day_block(day, t) for day in report.days),
        _totals_block(report.totals, t),
    ]
    return _messages(blocks)


def _day_block(day: ReportDay, t: Texts) -> str:
    lines = [Texts.REPORT_DAY.format(date=_date(day.day))]
    lines += [_downtime_line(downtime, day.day, t) for downtime in day.downtime]
    lines += _dtek_lines(day.dtek, day.day, t)
    return "\n".join(lines)


def _downtime_line(downtime: Downtime, day: date, t: Texts) -> str:
    error = _cut(downtime.error) if downtime.error else Texts.REPORT_NONE
    return t.REPORT_DOWNTIME.format(
        source=html.escape(t.SOURCE_NAMES.get(downtime.source, downtime.source)),
        start=_when(downtime.start, day),
        end=t.REPORT_NOW if downtime.ongoing else _when(downtime.end, day),
        length=_length(max(elapsed(downtime.start, downtime.end), _ZERO) / _MINUTE, t),
        error=html.escape(error, quote=False),
    )


def _dtek_lines(dtek: DtekDay | None, day: date, t: Texts) -> list[str]:
    """A day's DTEK lines: none before the window's first DTEK day, REPORT_DTEK["none"]
    on a later day with no trace, else the day's counts and, when DTEK's emergency-outage
    marker was seen, the starts of those records."""
    if dtek is None:
        return []
    if dtek.empty:
        return [t.REPORT_DTEK["none"]]
    found = [_dtek_counts(dtek.counts, t)]
    if dtek.markers:
        times = _listed([_when(start, day) for start in dtek.markers], ", ")
        found.append(t.REPORT_DTEK["marker"].format(times=times))
    return found


def _dtek_counts(counts: DtekCounts, t: Texts) -> str:
    def gauge(value: int | None) -> int | str:
        return Texts.REPORT_NONE if value is None else value

    longest = counts.longest
    return t.REPORT_DTEK["day"].format(
        requests=counts.requests,
        stub=counts.stub,
        forbidden=counts.forbidden,
        bad_request=counts.bad_request,
        unknown_street=counts.unknown_street,
        failed=counts.failed,
        outages=counts.outages,
        longest=_length(longest / _MINUTE, t) if longest is not None else Texts.REPORT_NONE,
        opened=counts.opened,
        changed=counts.changed,
        expired=counts.expired,
        reopened=counts.reopened,
        closed=counts.closed,
        discarded=counts.discarded,
        unreadable=counts.unreadable,
        houses=gauge(counts.houses),
        unmatched=gauge(counts.unmatched),
        ambiguous_houses=gauge(counts.ambiguous_houses),
        never_seen=gauge(counts.never_seen),
        group_mismatch=gauge(counts.group_mismatch),
    )


def _totals_block(totals: DtekTotals | None, t: Texts) -> str:
    """The totals: their heading, then the window's DTEK counts, the stub share, the
    opened records by class and by the plan at their start, and the unknown record types;
    without DTEK data, REPORT_DTEK["none"]."""
    if totals is None:
        return "\n".join([t.REPORT_TOTALS, t.REPORT_DTEK["none"]])
    classes = ", ".join(f"{t.REPORT_DTEK_CLASSES[c]}: {n}" for c, n in totals.by_class)
    plans = ", ".join(f"{t.REPORT_DTEK_PLAN[plan]}: {n}" for plan, n in totals.by_plan)
    types = _listed([html.escape(text, quote=False) for text in totals.sub_types], "; ")
    return "\n".join(
        [
            t.REPORT_TOTALS,
            _dtek_counts(totals.counts, t),
            t.REPORT_DTEK_TOTALS.format(
                share=_share(totals.counts.stub_share), classes=classes, plans=plans
            ),
            t.REPORT_DTEK_TYPES.format(types=types),
        ]
    )


def _messages(blocks: Iterable[str]) -> list[str]:
    """`blocks` joined by blank lines into messages of at most `MESSAGE_UNITS`."""
    messages: list[str] = []
    current = ""
    for block in blocks:
        for piece in _pieces(block):
            joined = f"{current}\n\n{piece}" if current else piece
            if utf16_len(joined) <= MESSAGE_UNITS:
                current = joined
                continue
            if current:
                messages.append(current)
            current = piece
    if current:
        messages.append(current)
    return messages


def _pieces(block: str) -> list[str]:
    """`block` whole when it fits in a message, else its lines in runs that fit (a line
    longer than a message is cut)."""
    if utf16_len(block) <= MESSAGE_UNITS:
        return [block]
    pieces: list[str] = []
    current = ""
    for line in block.split("\n"):
        while utf16_len(line) > MESSAGE_UNITS:
            cut = MESSAGE_UNITS // 2  # any character takes at most 2 units
            pieces.append(line[:cut])
            line = line[cut:]
        joined = f"{current}\n{line}" if current else line
        if utf16_len(joined) <= MESSAGE_UNITS:
            current = joined
        else:
            pieces.append(current)
            current = line
    if current:
        pieces.append(current)
    return pieces


# --- formatting ----------------------------------------------------------------------


def _round(value: float) -> int:
    """Half away from zero: 95.5 → 96, −28.5 → −29."""
    return int(math.copysign(math.floor(abs(value) + 0.5), value))


def _length(minutes: float, t: Texts) -> str:
    """Whole minutes under an hour, else hours with one decimal and a comma: «30 хв»,
    «2,2 год» (130 min). One rounding, half up: 278.75 min is «4,6 год», never 279 min
    and then 4.65 h."""
    whole = _round(minutes)
    if whole < 60:
        return t.LENGTH_MINUTES.format(minutes=whole)
    # Float noise first: a mean of 122.99999999999999 min is 123 min and must read as 2,1 h.
    exact = Decimal(str(round(minutes, 6)))
    hours = (exact / 60).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return t.LENGTH_HOURS.format(hours=str(hours).replace(".", ","))


def _cut(text: str) -> str:
    return text if len(text) <= ERROR_CHARS else text[: ERROR_CHARS - 1] + "…"


def _share(percent: float | None) -> str:
    """A share in percent with one decimal and a comma, rounded half up: «0,4», «6,3»
    (6.25); none: REPORT_NONE."""
    if percent is None:
        return Texts.REPORT_NONE
    exact = Decimal(str(round(percent, 6)))  # float noise first, as in `_length`
    return str(exact.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)).replace(".", ",")


def _listed(items: Sequence[str], separator: str) -> str:
    """At most `LISTED` items, then «+N» for the rest; none: REPORT_NONE."""
    if not items:
        return Texts.REPORT_NONE
    shown = list(items[:LISTED])
    if len(items) > LISTED:
        shown.append(f"+{len(items) - LISTED}")
    return separator.join(shown)


def _date(day: date) -> str:
    return Texts.REPORT_DATE.format(day=day.day, month=day.month)


def _hhmm(at: datetime) -> str:
    return f"{at.astimezone(KYIV):%H:%M}"


def _when(at: datetime, day: date) -> str:
    """`at` on the Kyiv wall clock: HH:MM on `day`, 24:00 at its end, else with the date."""
    local = at.astimezone(KYIV)
    if local.date() == day:
        return _hhmm(local)
    if _utc(at) == _utc(_midnight(day + _DAY)):
        return _DAY_END
    return f"{_date(local.date())} {_hhmm(local)}"


# --- time helpers --------------------------------------------------------------------


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _kyiv_date(value: datetime) -> date:
    return value.astimezone(KYIV).date()


def _midnight(day: date) -> datetime:
    """00:00 Kyiv of `day`; Kyiv midnight is never ambiguous."""
    return datetime.combine(day, time(), tzinfo=KYIV)


def _payload_time(value: Any) -> datetime | None:
    """A stored ISO time in Kyiv time; None when missing, naive or malformed."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(KYIV) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None
