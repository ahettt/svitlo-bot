"""The admin report (/report): the sources' outages and the DTEK per-house collector per
day, and the DTEK totals of the window.

Every event here is synthetic. Expected texts are built through the catalogs; numbers are
written as the report formats them («1,5», «0,4»).
"""

import ast
import html
import sqlite3
import string
from collections.abc import Iterable
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest

from svitlo.analytics.dtek import (
    DTEK_HOUSE_SOURCE,
    NO_PLAN,
    PLAN_STATES,
    DtekCounts,
    DtekDay,
    DtekTotals,
)
from svitlo.analytics.report import (
    ERROR_CHARS,
    MESSAGE_UNITS,
    RETIRED,
    Downtime,
    Report,
    ReportDay,
    build_report,
    render_report,
)
from svitlo.bot.render import utf16_len
from svitlo.bot.texts import RU, UK, Texts
from svitlo.emergency.dtek_house import MAX_SUB_TYPE_CHARS, Change, OutageClass
from svitlo.engine.dtek_history import OUTAGE_KEYS, POLL_KEYS
from svitlo.storage.db import Database
from svitlo.storage.repo import HistoryEvent, HistoryKind, Repo, StoredEvent
from svitlo.timeutil import KYIV

SRC = Path(__file__).resolve().parents[2] / "src"
FIRST, LAST = date(2026, 10, 14), date(2026, 10, 20)  # 7 days, today last
D = date(2026, 10, 18)  # a day in the middle of the window
EVE = D - timedelta(days=1)
NOW = datetime(2026, 10, 20, 13, 3, tzinfo=KYIV)
MIRROR = "mirror"
YASNO = "yasno"
LANGS = pytest.mark.parametrize("t", [UK, RU], ids=["uk", "ru"])


def kyiv(day: date, hour: int, minute: int = 0, *, fold: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=KYIV).replace(fold=fold)


def event(
    kind: HistoryKind,
    at: datetime,
    source: str = "tg",
    *,
    ref: str | None = None,
    scope: str | None = None,
    payload: dict[str, Any] | None = None,
) -> StoredEvent:
    return StoredEvent(HistoryEvent(kind, at, source, scope, ref, payload or {}), at)


def down(at: datetime, source: str, error: str = "x", last_ok: datetime | None = None):
    payload = {"error": error, "last_ok_at": last_ok.isoformat() if last_ok else None}
    return event(HistoryKind.SOURCE_DOWN, at, source, payload=payload)


def up(at: datetime, source: str, last_ok: datetime | None = None, failures: int = 1):
    payload = {"failures": failures, "last_ok_at": last_ok.isoformat() if last_ok else None}
    return event(HistoryKind.SOURCE_UP, at, source, payload=payload)


def dtek_poll(at: datetime, **values: Any) -> StoredEvent:
    """An hourly ``dtek_poll`` row whose window starts at `at`; counters 0 unless given."""
    payload: dict[str, Any] = dict.fromkeys(POLL_KEYS, 0)
    payload["window_end"] = (at + timedelta(hours=1)).isoformat()
    payload.update(values)
    return event(HistoryKind.DTEK_POLL, at, DTEK_HOUSE_SOURCE, payload=payload)


def dtek_outage(
    at: datetime,
    phase: Change,
    outage_class: OutageClass = OutageClass.ACCIDENT,
    *,
    start: datetime | None = None,
    plan: str | None = "off",
    sub_type: str | None = None,
) -> StoredEvent:
    """A ``dtek_outage`` row seen at `at`, built with the history's key names by hand."""
    payload: dict[str, Any] = dict.fromkeys(OUTAGE_KEYS)
    payload.update(
        {
            "phase": phase.value,
            "class": outage_class.value,
            "type": "2",
            "start": (start or at).isoformat(),
            "end_est": ((start or at) + timedelta(hours=4)).isoformat(),
            "groups": ["57.1"],
            "plan_at_start": plan,
            "street_houses": 7,
            "street_houses_with_record": 1,
            "sub_type_raw": sub_type,
        }
    )
    ref = "0123456789abcdef"
    return event(
        HistoryKind.DTEK_OUTAGE, at, DTEK_HOUSE_SOURCE, ref=ref, scope="57.1", payload=payload
    )


def dtek_line(t: Texts = RU, **values: object) -> str:
    """REPORT_DTEK["day"]: counters 0, gauges and the longest outage REPORT_NONE, unless
    given."""
    template = t.REPORT_DTEK["day"]
    shown: dict[str, object] = {f: 0 for _, f, _, _ in string.Formatter().parse(template) if f}
    gauges = ("houses", "unmatched", "ambiguous_houses", "never_seen", "group_mismatch")
    shown.update(dict.fromkeys((*gauges, "longest"), Texts.REPORT_NONE))
    shown.update(values)
    return template.format(**shown)


def make(
    events: Iterable[StoredEvent] = (),
    *,
    first: date = FIRST,
    last: date = LAST,
    now: datetime = NOW,
) -> Report:
    return build_report(list(events), first=first, last=last, now=now)


def blocks(report: Report, t: Texts = RU) -> list[str]:
    return "\n\n".join(render_report(report, t)).split("\n\n")


def block(report: Report, day: date, t: Texts = RU) -> str:
    """The block of `day` (its first line is its bold date)."""
    (found,) = [b for b in blocks(report, t) if b.split("\n")[0] == head(day)]
    return found


def lines(report: Report, day: date, t: Texts = RU) -> list[str]:
    return block(report, day, t).split("\n")


def head(day: date) -> str:
    return Texts.REPORT_DAY.format(date=f"{day:%d.%m}")


def totals_block(t: Texts, *found: str) -> str:
    """The totals block: its bold heading, then `found` (no DTEK data: say so)."""
    return "\n".join([t.REPORT_TOTALS, *(found or [t.REPORT_DTEK["none"]])])


def hours(text: str, t: Texts = RU) -> str:
    return t.LENGTH_HOURS.format(hours=text)


def minutes(value: int | str, t: Texts = RU) -> str:
    return t.LENGTH_MINUTES.format(minutes=value)


def downtime_line(t: Texts, source: str, start: str, end: str, length: str, error: str) -> str:
    name = html.escape(t.SOURCE_NAMES.get(source, source))
    return t.REPORT_DOWNTIME.format(source=name, start=start, end=end, length=length, error=error)


def test_a_report_fits_telegrams_message_limit() -> None:
    assert MESSAGE_UNITS == 4096


def test_the_dtek_source_matches_the_engine() -> None:
    from svitlo.engine import dtek_history, jobs

    assert DTEK_HOUSE_SOURCE == dtek_history.SOURCE == jobs.DTEK_HOUSE_SOURCE


@LANGS
def test_the_dtek_source_is_named_for_its_stale_alert(t: Texts) -> None:
    """The admin's stale alert names it (v9); its outages still leave the generic lines
    for the DTEK lines, which name it themselves."""
    assert t.SOURCE_NAMES[DTEK_HOUSE_SOURCE]


# --- the analytics package stays pure --------------------------------------------------


FORBIDDEN_IMPORTS = ("svitlo.engine", "svitlo.bot.services")


def imported(source: str, package: str = "svitlo.analytics") -> set[str]:
    """Every module (and imported name, as a dotted path) the source imports."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                base = parts[: len(parts) - node.level + 1]
                module = ".".join([*base, node.module] if node.module else base)
            else:
                module = node.module or ""
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
    return names


def forbidden(names: Iterable[str]) -> list[str]:
    return sorted(
        n for n in names if any(n == f or n.startswith(f"{f}.") for f in FORBIDDEN_IMPORTS)
    )


def test_the_import_guard_sees_every_form_of_import() -> None:
    source = (
        "import svitlo.engine.jobs\n"
        "from svitlo import engine\n"
        "from svitlo.bot import services\n"
        "from ..engine.notifier import comparable\n"
        "from svitlo.bot import render\n"
        "from . import dtek\n"
    )
    assert forbidden(imported(source)) == [
        "svitlo.bot.services",
        "svitlo.engine",
        "svitlo.engine.jobs",
        "svitlo.engine.notifier",
        "svitlo.engine.notifier.comparable",
    ]


def test_analytics_never_imports_the_engine_or_the_bot_services() -> None:
    """Analytics stays pure, below the engine and the bot services (conventions.md), so
    that neither can ever form an import cycle with it. Covers every module the package
    holds now or will hold."""
    files = sorted((SRC / "svitlo" / "analytics").glob("*.py"))
    assert {f.name for f in files} >= {"__init__.py", "dtek.py", "report.py"}
    found = {f.name: forbidden(imported(f.read_text(encoding="utf-8"))) for f in files}
    assert found == {f.name: [] for f in files}


# --- the title, the day blocks and the totals ------------------------------------------


@LANGS
def test_one_block_per_day_in_order_between_the_title_and_the_totals(t: Texts) -> None:
    report = make()

    found = blocks(report, t)

    assert found[0] == t.REPORT_TITLE.format(start="14.10", end="20.10", days=7)
    assert found[1:-1] == [head(FIRST + timedelta(days=n)) for n in range(7)]  # nothing yet
    assert found[-1] == totals_block(t)  # no DTEK data: the totals say so
    assert [d.day for d in report.days] == [FIRST + timedelta(days=n) for n in range(7)]
    assert report.totals is None


def legacy_rows() -> list[StoredEvent]:
    """Rows the report no longer reads: a start, Ukrenergo's and DTEK's channel posts, an
    air-raid alert, a channel emergency and YASNO's emergency status."""
    started = {"started_at": kyiv(D, 7, 30).isoformat(), "announced": True}
    alert = {
        "provider": "siren",
        "level": "yellow",
        "threats": ["drones"],
        "started_at": kyiv(D, 9, 59).isoformat(),
        "ended_at": None,
    }
    ukrenergo = {
        "class": "restrictions_tomorrow",
        "target_day": D.isoformat(),
        "queues_min": 0.5,
        "queues_max": 2.0,
        "kyiv_named": False,
    }
    post = {"class": "intraday"}
    return [
        event(HistoryKind.BOT_START, kyiv(EVE, 12), "bot", payload={"alerts_last_ok_at": None}),
        event(HistoryKind.TG_POST, kyiv(EVE, 19, 42), "ukrenergo", payload=ukrenergo),
        event(HistoryKind.TG_POST, kyiv(D, 11, 22), ref="dtek_ua/4600", payload=post),
        event(HistoryKind.AIR_ALERT_ON, kyiv(D, 9, 59), "alerts", ref="a1", payload=alert),
        event(HistoryKind.EMERGENCY_ON, kyiv(D, 7, 30), scope="left", payload=started),
        event(HistoryKind.EMERGENCY_OFF, kyiv(D, 12), scope="left", payload=started),
    ]


@LANGS
def test_schedule_alert_ukrenergo_and_channel_rows_add_no_line(t: Texts) -> None:
    """Decided 2026-10-24: the report is about DTEK and source health only."""
    report = make(legacy_rows())

    assert blocks(report, t) == blocks(make(), t)


# --- the sources' downtime ---------------------------------------------------------------


@LANGS
def test_downtime_from_a_down_up_pair_and_one_still_open(t: Texts) -> None:
    last_ok = kyiv(D, 20, 7)
    error = "<html>422 Marker not found</html>\n\nretry"
    events = [
        down(kyiv(D, 20, 22), MIRROR, error, last_ok),
        up(kyiv(D, 20, 37), MIRROR, last_ok),
        down(kyiv(LAST, 12, 53), YASNO, "ReadTimeout", kyiv(LAST, 12, 51)),
    ]

    report = make(events)

    escaped = "&lt;html&gt;422 Marker not found&lt;/html&gt; retry"
    mirror = downtime_line(t, MIRROR, "20:07", "20:37", minutes(30, t), escaped)
    assert lines(report, D, t) == [head(D), mirror]
    assert "<html>" not in block(report, D, t)
    yasno = downtime_line(t, YASNO, "12:51", t.REPORT_NOW, minutes(12, t), "ReadTimeout")
    assert lines(report, LAST, t) == [head(LAST), yasno]
    assert blocks(report, t)[-1] == totals_block(t)


def test_an_outage_that_began_before_the_window_is_listed_under_its_first_day() -> None:
    before = kyiv(FIRST - timedelta(days=1), 22, 0)
    events = [down(kyiv(FIRST - timedelta(days=1), 22, 5), MIRROR, "422", before)]
    events.append(up(kyiv(FIRST, 1, 0), MIRROR, before))

    shown = lines(make(events), FIRST)

    start = f"{FIRST - timedelta(days=1):%d.%m} 22:00"
    assert shown == [head(FIRST), downtime_line(RU, MIRROR, start, "01:00", hours("3,0"), "422")]


def test_a_long_error_is_cut() -> None:
    shown = block(make([down(kyiv(D, 10), MIRROR, "x" * 150)]), D)

    assert ("x" * (ERROR_CHARS - 1) + "…") in shown
    assert "x" * ERROR_CHARS not in shown


@LANGS
def test_old_alert_and_ukrenergo_outages_keep_their_names_and_an_unknown_source_its_key(
    t: Texts,
) -> None:
    """Their collection stopped on 2026-10-24, but their SOURCE_DOWN/UP rows stay readable
    within the 31-day window."""
    at, back = kyiv(D, 10), kyiv(D, 10, 30)
    events = [row for s in ("alerts", "ukrenergo") for row in (down(at, s), up(back, s, at))]
    events.append(down(at, "zz"))

    shown = lines(make(events), D, t)

    still = hours("51,1", t)  # still down at now, two days later: 51 h 3 min
    assert shown == [
        head(D),
        *(downtime_line(t, s, "10:00", "10:30", minutes(30, t), "x") for s in RETIRED_SOURCES),
        downtime_line(t, "zz", "10:00", t.REPORT_NOW, still, "x"),
    ]
    assert {"alerts", "ukrenergo"} <= t.SOURCE_NAMES.keys()


RETIRED_SOURCES = ("alerts", "ukrenergo")


def test_an_open_outage_of_a_retired_source_never_reads_as_going_on() -> None:
    """Release gate S6: alerts and Ukrenergo are not polled since 2026-10-24, so a SOURCE_DOWN
    of theirs left open at the deploy never gets its SOURCE_UP: no «…–сейчас» for it, while
    an open outage of a polled source still runs until now."""
    at = kyiv(D, 10)
    events = [down(at, source, last_ok=at) for source in (*RETIRED_SOURCES, YASNO)]

    shown = lines(make(events), D)

    assert shown == [head(D), downtime_line(RU, YASNO, "10:00", RU.REPORT_NOW, hours("51,1"), "x")]
    assert RETIRED == frozenset(RETIRED_SOURCES)


@pytest.mark.parametrize(
    ("length", "shown"),
    [
        # 4.646 h: never 279 min first and then 4,65 h → 4,7
        (timedelta(minutes=278, seconds=45), hours("4,6")),
        (timedelta(minutes=279), hours("4,7")),  # 4.65 h: half up
        (timedelta(minutes=59, seconds=40), hours("1,0")),  # 60 min once rounded
        (timedelta(minutes=59, seconds=20), minutes(59)),
    ],
)
def test_lengths_are_rounded_once_half_up(length: timedelta, shown: str) -> None:
    last_ok = kyiv(D, 10, 0)
    events = [down(kyiv(D, 10, 2), MIRROR, "422", last_ok), up(last_ok + length, MIRROR, last_ok)]

    line = downtime_line(RU, MIRROR, "10:00", f"{last_ok + length:%H:%M}", shown, "422")
    assert line in lines(make(events), D)


def test_an_outage_over_the_clock_change_has_its_real_length() -> None:
    """2026-10-25: 03:00–03:59 comes twice; 02:30 to the second 03:30 is two real hours."""
    day = date(2026, 10, 25)
    last_ok, back = kyiv(day, 2, 30), kyiv(day, 3, 30, fold=1)
    events = [down(kyiv(day, 2, 45), MIRROR, "422", last_ok), up(back, MIRROR, last_ok)]
    now = kyiv(day, 12)

    shown = lines(make(events, first=day, last=day, now=now), day)

    assert shown == [head(day), downtime_line(RU, MIRROR, "02:30", "03:30", hours("2,0"), "422")]


# --- the DTEK per-house collection ---------------------------------------------------------


def dtek_prefix(t: Texts) -> str:
    """What every DTEK day line starts with: the source's own name."""
    return t.REPORT_DTEK["none"].split(":")[0]


@LANGS
def test_the_dtek_lines_close_each_day_block_from_the_first_dtek_day(t: Texts) -> None:
    events = [
        down(kyiv(D, 9), MIRROR, "422", kyiv(D, 8, 55)),
        up(kyiv(D, 9, 30), MIRROR, kyiv(D, 8, 55)),
        dtek_poll(kyiv(D, 10), requests=12, stub=1, houses=3, unmatched=1),
        dtek_outage(kyiv(D, 10, 20), Change.OPEN),
        dtek_poll(kyiv(D, 11), requests=8, bad_request=1, houses=4),
    ]

    report = make(events)

    day = dtek_line(
        t,
        requests=20,
        stub=1,
        bad_request=1,
        opened=1,
        houses=4,
        unmatched=0,
        ambiguous_houses=0,
        never_seen=0,
        group_mismatch=0,
    )
    mirror = downtime_line(t, MIRROR, "08:55", "09:30", minutes(35, t), "422")
    assert block(report, D, t) == "\n".join([head(D), mirror, day])
    for later in (D + timedelta(days=1), LAST):  # after the first DTEK day, no rows
        assert lines(report, later, t) == [head(later), t.REPORT_DTEK["none"]]
    for quiet in (FIRST, EVE):  # before it
        assert lines(report, quiet, t) == [head(quiet)]


def test_a_window_without_dtek_rows_has_no_dtek_data() -> None:
    report = make([down(kyiv(D, 10), MIRROR)])

    assert all(day.dtek is None for day in report.days)
    assert report.totals is None
    shown = blocks(report)
    assert all(dtek_prefix(RU) not in b for b in shown[:-1])
    assert shown[-1] == totals_block(RU)


@LANGS
def test_the_marker_line_lists_the_starts_of_records_with_the_emergency_marker(
    t: Texts,
) -> None:
    city = OutageClass.EMERGENCY_CITY
    events = [
        dtek_outage(kyiv(D, 14, 2), Change.OPEN, city, start=kyiv(D, 13, 40)),
        dtek_outage(kyiv(D, 14, 6), Change.OPEN, city, start=kyiv(D, 13, 40)),  # 2nd house
        dtek_outage(kyiv(D, 0, 10), Change.REOPENED, city, start=kyiv(EVE, 23, 50)),
    ]

    shown = block(make(events), D, t)

    marker = t.REPORT_DTEK["marker"].format(times=f"{EVE:%d.%m} 23:50, 13:40")
    assert shown == "\n".join([head(D), dtek_line(t, opened=2, reopened=1), marker])


@LANGS
def test_dtek_house_outages_leave_the_downtime_lines_for_the_dtek_line(t: Texts) -> None:
    last_ok = kyiv(D, 10, 0)
    events = [
        down(kyiv(D, 10, 5), DTEK_HOUSE_SOURCE, "DTEK answered with an Imperva stub", last_ok),
        up(kyiv(D, 10, 45), DTEK_HOUSE_SOURCE, last_ok, failures=3),
        down(kyiv(D, 12), MIRROR, "422"),
    ]

    report = make(events)

    text = "\n\n".join(render_report(report, t))
    assert DTEK_HOUSE_SOURCE not in text
    assert t.SOURCE_NAMES[DTEK_HOUSE_SOURCE] not in text  # no downtime line of its own
    assert "Imperva" not in text
    mirror = downtime_line(t, MIRROR, "12:00", t.REPORT_NOW, hours("49,1", t), "422")
    day = dtek_line(t, outages=1, longest=minutes(45, t))
    assert block(report, D, t) == "\n".join([head(D), mirror, day])


def dtek_week() -> list[StoredEvent]:
    """A busy week of the DTEK collector: 250 requests with one stub, five opened records
    and a 30-min outage of the source."""
    last_ok = kyiv(LAST, 9, 0)
    return [
        dtek_poll(kyiv(D, 10), requests=100, stub=1, unknown_street=1, houses=4, never_seen=1),
        dtek_outage(kyiv(D, 10, 20), Change.OPEN),
        dtek_outage(kyiv(D, 11), Change.CHANGED),
        dtek_outage(kyiv(D, 14, 2), Change.OPEN, OutageClass.EMERGENCY_CITY, plan="emergency"),
        dtek_outage(kyiv(D, 15), Change.OPEN, OutageClass.OTHER, plan=None, sub_type="Нове"),
        dtek_outage(kyiv(D, 18), Change.EXPIRED, OutageClass.OTHER, sub_type="Нове"),
        dtek_outage(kyiv(D, 20), Change.CLOSED, OutageClass.OTHER, sub_type="Нове"),
        dtek_poll(kyiv(LAST, 12), requests=150, discarded=2, houses=5, unmatched=1),
        dtek_outage(kyiv(LAST, 12, 10), Change.OPEN, OutageClass.PLANNED, plan="on"),
        dtek_outage(kyiv(LAST, 12, 20), Change.OPEN, OutageClass.OTHER, sub_type="Інше"),
        down(kyiv(LAST, 9, 5), DTEK_HOUSE_SOURCE, "stub", last_ok),
        up(kyiv(LAST, 9, 30), DTEK_HOUSE_SOURCE, last_ok, failures=2),
    ]


def dtek_totals_lines(t: Texts, *, share: str, types: str) -> list[str]:
    """The DTEK lines of the totals of `dtek_week`."""
    by_class = {"accident": 1, "planned": 1, "emergency_city": 1, "stabilization": 0, "other": 2}
    by_plan = {"on": 1, "off": 2, "possible": 0, "unknown": 0, "emergency": 1, NO_PLAN: 1}
    classes = ", ".join(f"{t.REPORT_DTEK_CLASSES[c]}: {n}" for c, n in by_class.items())
    plans = ", ".join(f"{t.REPORT_DTEK_PLAN[p]}: {n}" for p, n in by_plan.items())
    return [
        dtek_line(
            t,
            requests=250,
            stub=1,
            unknown_street=1,
            discarded=2,
            opened=5,
            changed=1,
            expired=1,
            closed=1,
            outages=1,
            longest=minutes(30, t),
            houses=5,
            unmatched=1,
            ambiguous_houses=0,
            never_seen=0,
            group_mismatch=0,
        ),
        t.REPORT_DTEK_TOTALS.format(share=share, classes=classes, plans=plans),
        t.REPORT_DTEK_TYPES.format(types=types),
    ]


@LANGS
def test_the_dtek_totals_end_the_report(t: Texts) -> None:
    report = make(dtek_week())

    found = blocks(report, t)

    dtek = dtek_totals_lines(t, share="0,4", types="Нове; Інше")
    assert found[-1] == totals_block(t, *dtek)
    assert len(found) == len(blocks(make(), t))  # no block of its own


def test_the_dtek_plan_words_cover_every_plan_value() -> None:
    for t in (UK, RU):
        assert t.REPORT_DTEK_PLAN.keys() == {*PLAN_STATES, NO_PLAN}
        assert t.REPORT_DTEK_CLASSES.keys() == {c.value for c in OutageClass}


@pytest.mark.parametrize(
    ("requests", "stub", "share"),
    [
        (250, 1, "0,4"),
        (8, 1, "12,5"),
        (16, 1, "6,3"),  # 6.25: half up
        (3, 1, "33,3"),
        (40, 0, "0,0"),
        (0, 0, Texts.REPORT_NONE),
    ],
)
def test_the_stub_share_has_one_decimal_and_a_comma(requests: int, stub: int, share: str) -> None:
    report = make([dtek_poll(kyiv(D, 10), requests=requests, stub=stub)])

    prefix = RU.REPORT_DTEK_TOTALS.split("{share}")[0]
    assert f"{prefix}{share}\n" in blocks(report)[-1]


def test_unknown_sub_types_are_escaped_cut_and_at_most_five() -> None:
    other = OutageClass.OTHER
    texts = ["<b>A</b> & B", "Щ" * 200, "T3", "T4", "T5", "T6", "T7"]
    events = [
        dtek_outage(kyiv(D, 10 + n), Change.OPEN, other, sub_type=text)
        for n, text in enumerate(texts)
    ]

    shown = blocks(make(events))[-1]

    types = "; ".join(["&lt;b&gt;A&lt;/b&gt; &amp; B", "Щ" * MAX_SUB_TYPE_CHARS, "T3", "T4", "T5"])
    assert RU.REPORT_DTEK_TYPES.format(types=f"{types}; +2") in shown.split("\n")
    assert "<b>A" not in shown


# --- the history through the Repo ------------------------------------------------------


async def test_an_unknown_event_kind_is_skipped(tmp_path: Path) -> None:
    db_path = tmp_path / "svitlo.db"
    async with Database(db_path) as db:
        repo = Repo(db)
        at = kyiv(D, 10)
        with closing(sqlite3.connect(db_path)) as raw:  # a kind no code knows
            raw.execute(
                "INSERT INTO history_events (kind, at, day, seen_at, source) "
                "VALUES ('zz_retired_kind', ?, ?, ?, 'zz')",
                (at.isoformat(), D.isoformat(), at.isoformat()),
            )
            raw.commit()
        events = await repo.history_events_between(kyiv(FIRST, 0), NOW)

    report = make(events)

    assert events == []  # the unknown row is skipped
    assert lines(report, D) == [head(D)]


# --- both languages and splitting ----------------------------------------------------


def busy_report() -> Report:
    """Every kind of line, through `build_report`."""
    events = [
        *legacy_rows(),
        down(kyiv(D, 20, 22), MIRROR, "<b>422</b>", kyiv(D, 20, 7)),
        up(kyiv(D, 20, 37), MIRROR, kyiv(D, 20, 7)),
        down(kyiv(LAST, 9, 50), "alerts", "503"),  # a retired source: its name still shows
        up(kyiv(LAST, 9, 55), "alerts", kyiv(LAST, 9, 40)),
        down(kyiv(LAST, 12, 50), "tg", "503"),  # still down now
        *dtek_week(),  # nothing on D + 1: its DTEK line says so
    ]
    return make(events)


@LANGS
def test_every_line_renders(t: Texts) -> None:
    text = "\n\n".join(render_report(busy_report(), t))

    assert "{" not in text and "}" not in text
    for piece in (
        t.REPORT_TITLE.split(" · ")[0],
        t.REPORT_NOW,
        t.REPORT_DOWNTIME.split(":")[0],
        t.SOURCE_NAMES["alerts"],
        t.REPORT_DTEK["day"].split("\n")[1].split(" · ")[0],
        t.REPORT_DTEK["none"],
        t.REPORT_DTEK["marker"].split(":")[0],
        t.REPORT_TOTALS,
        t.REPORT_DTEK_TOTALS.split(" · ")[0],
        t.REPORT_DTEK_TYPES.split(":")[0],
        t.REPORT_DTEK_CLASSES["emergency_city"],
        t.REPORT_DTEK_PLAN["emergency"],
    ):
        assert piece in text, piece


def test_the_two_languages_differ() -> None:
    report = busy_report()

    assert render_report(report, UK) != render_report(report, RU)


def busy_day(day: date) -> ReportDay:
    """A day with 16 source outages and the DTEK collector's lines, marker included."""
    at = datetime.combine(day, time(6), tzinfo=KYIV)
    downtime = tuple(
        Downtime(
            ("yasno", "mirror", "tg", "alerts")[n % 4],
            at + timedelta(minutes=50 * n),
            at + timedelta(minutes=50 * n + 35),
            False,
            "Client error '422 Unprocessable Entity' for url 'https://example.invalid/x'",
        )
        for n in range(16)
    )
    counts = DtekCounts(requests=96, stub=2, houses=14, unmatched=1, opened=6, outages=2)
    markers = tuple(at + timedelta(hours=n) for n in range(7))
    return ReportDay(day, downtime, DtekDay(day, counts, rows=30, markers=markers))


def busy_totals() -> DtekTotals:
    counts = DtekCounts(requests=2976, stub=62, houses=15, unmatched=1, opened=186, outages=62)
    return DtekTotals(
        counts,
        by_class=tuple(zip(OutageClass, (62, 31, 31, 31, 31), strict=True)),
        by_plan=tuple(zip((*PLAN_STATES, NO_PLAN), (31, 31, 31, 31, 31, 31), strict=True)),
        sub_types=tuple("Щ" * MAX_SUB_TYPE_CHARS for _ in range(6)),
    )


def test_31_busy_days_split_between_blocks_title_first_and_totals_last() -> None:
    last = date(2026, 10, 20)
    days = tuple(busy_day(last - timedelta(days=n)) for n in range(30, -1, -1))
    report = Report(days[0].day, last, days, busy_totals())

    for t in (UK, RU):
        chunks = render_report(report, t)
        assert len(chunks) > 3
        assert all(utf16_len(chunk) <= MESSAGE_UNITS for chunk in chunks)
        assert chunks[0].startswith(t.REPORT_TITLE.format(start="20.09", end="20.10", days=31))
        assert chunks[-1].endswith(blocks(report, t)[-1])
        assert chunks[-1].split("\n\n")[-1].startswith(t.REPORT_TOTALS + "\n")
        # Each message starts with a whole block: the title or a day's bold date.
        assert all(chunk.startswith("<b>") for chunk in chunks[1:])
        heads = [b.split("\n")[0] for chunk in chunks for b in chunk.split("\n\n")]
        assert heads[1:-1] == [head(d.day) for d in days]  # every day once, in order


def test_a_block_longer_than_a_message_is_split_between_its_lines() -> None:
    day = busy_day(date(2026, 10, 20))
    long_day = ReportDay(day.day, day.downtime * 30)  # 480 downtime lines
    report = Report(day.day, day.day, (long_day,), None)

    chunks = render_report(report, RU)

    assert len(chunks) > 2
    assert all(utf16_len(chunk) <= MESSAGE_UNITS for chunk in chunks)
    joined = [line for chunk in chunks for line in chunk.split("\n") if line]
    assert joined == [line for line in "\n\n".join(blocks(report)).split("\n") if line]
