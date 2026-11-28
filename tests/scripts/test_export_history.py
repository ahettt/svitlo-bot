"""scripts/export_history.py on a small schema-V3 database built through Repo (no network)."""

import asyncio
import csv
import importlib.util
import json
import shutil
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest

from svitlo.emergency.dtek_house import Change, DtekRecord, OutageClass, Transition
from svitlo.engine.dtek_history import POLL_KEYS, coverage_event, house_ref, outage_event
from svitlo.engine.dtek_poll import DtekPollStats
from svitlo.geo.dtek_address import AddressMap, StreetMatch, TrackedHouse
from svitlo.schedule.model import DayStatus, ScheduleDay, SlotState
from svitlo.storage.db import MIGRATIONS, Database
from svitlo.storage.repo import HistoryEvent, HistoryKind, Repo
from svitlo.timeutil import KYIV, SLOT_MINUTES, SLOTS_PER_DAY

EXPORT_PY = Path(__file__).resolve().parents[2] / "scripts" / "export_history.py"


def _load_export() -> ModuleType:
    spec = importlib.util.spec_from_file_location("export_history", EXPORT_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


export = _load_export()

VERSIONS = "schedule_versions.csv"
EVENTS = "history_events.csv"
VERSION_HEADER = [
    "id",
    "origin",
    "source",
    "group_key",
    "day",
    "weekday",
    "status",
    "prev_id",
    "prev_status",
    "seen_at",
    "seen_at_utc",
    "source_updated_at",
    "lead_min",
    "off_slots",
    "possible_slots",
    "unknown_slots",
    "off_ranges",
    "future_off_to_on",
    "future_on_to_off",
    "past_changed",
    "slot_code",
]
EVENT_HEADER = [
    "id",
    "kind",
    "at",
    "at_utc",
    "seen_at",
    "day",
    "source",
    "scope",
    "ref",
    "class",
    "districts",
    "partial",
    "stale",
    "started_at",
    "announced",
    "failures",
    "error",
    "last_ok_at",
    "provider",
    "level",
    "threats",
    "ended_at",
    "target_day",
    "queues_min",
    "queues_max",
    "kyiv_named",
    "phase",
    "type",
    "start",
    "end_est",
    "end_prev",
    "groups",
    "plan_at_start",
    "street_houses",
    "street_houses_with_record",
    "dtek_updated_at",
    "sub_type_raw",
    "houses_by_group",
    "houses",
    "streets",
    "unmatched",
    "payload_json",
]

DAY = date(2026, 10, 17)  # a Saturday
EVE = DAY - timedelta(days=1)
DST_DAY = date(2026, 10, 25)  # clocks go back at 04:00 EEST, so 03:00-04:00 happens twice
MORNING = range(18, 25)  # 09:00-12:30
EVENING = range(36, 43)  # 18:00-21:30


def at(day: date, hour: int, minute: int = 0, fold: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=KYIV, fold=fold)


def make_day(
    group: str,
    day: date,
    status: DayStatus = DayStatus.SCHEDULE_APPLIES,
    off: range | list[int] = range(0),
    possible: range = range(0),
    fill: SlotState = SlotState.ON,
) -> ScheduleDay:
    slots = tuple(
        SlotState.OFF if i in off else SlotState.POSSIBLE if i in possible else fill
        for i in range(SLOTS_PER_DAY)
    )
    return ScheduleDay(group, day, status, slots, "yasno")


WAITING_57 = make_day("57.1", DAY, DayStatus.WAITING, fill=SlotState.UNKNOWN)
PLAN_57 = make_day("57.1", DAY, off=[*MORNING, *EVENING], possible=range(30, 32))
# Seen at 10:15: the rest of the morning and the evening are cancelled, and 08:30 (past) is
# changed after the fact.
CANCELLED_57 = make_day("57.1", DAY, off=range(17, 21))
PLAN_58 = make_day("58.2", DAY, off=EVENING)
EMERGENCY_58 = make_day("58.2", DAY, DayStatus.EMERGENCY, fill=SlotState.UNKNOWN)
DST_A = make_day("57.1", DST_DAY, off=MORNING)
DST_B = make_day("57.1", DST_DAY, off=EVENING)

DISTRICTS = ["Дарницький", "Дніпровський"]
STARTED = at(DAY, 7, 50).isoformat()
ACCIDENT = {"class": "district_accident", "districts": DISTRICTS, "partial": False, "stale": False}
HISTORY = [
    HistoryEvent(
        HistoryKind.BOT_START,
        at(EVE, 17, 59),
        "bot",
        payload={"yasno_last_ok_at": at(EVE, 17).isoformat(), "mirror_last_ok_at": None},
    ),
    HistoryEvent(
        HistoryKind.EMERGENCY_ON,
        at(DAY, 7, 50),
        "tg",
        scope="kyiv",
        ref="dtek_ua/1230",
        payload={"started_at": STARTED, "announced": True},
        key=f"em:kyiv:{STARTED}:on",
    ),
    HistoryEvent(
        HistoryKind.TG_POST,
        at(DAY, 9, 5),
        "tg",
        scope="kyiv",
        ref="dtek_ua/1234",
        payload=ACCIDENT,
        key="tg:dtek_ua/1234",
    ),
    HistoryEvent(
        HistoryKind.SOURCE_DOWN,
        at(DAY, 11),
        "yasno",
        payload={"error": '=HYPERLINK("http://example.invalid")', "last_ok_at": STARTED},
    ),
    HistoryEvent(HistoryKind.SOURCE_DOWN, at(DAY, 11, 5), "mirror", payload={"error": "@SUM(A1)"}),
    HistoryEvent(HistoryKind.SOURCE_DOWN, at(DAY, 11, 10), "tg", payload={"error": "+1 -2"}),
    HistoryEvent(
        HistoryKind.SOURCE_UP,
        at(DAY, 11, 20),
        "yasno",
        payload={"failures": 2, "last_ok_at": STARTED},
    ),
    HistoryEvent(
        HistoryKind.EMERGENCY_OFF,
        at(DAY, 13, 40),
        "tg",
        scope="kyiv",
        ref="dtek_ua/1240",
        payload={"started_at": STARTED, "announced": True},
        key=f"em:kyiv:{STARTED}:off",
    ),
    HistoryEvent(HistoryKind.BOT_START, at(DST_DAY, 3, 30, fold=1), "bot"),
]


async def build_history(path: Path) -> None:
    """Versions 1-9 (see the ids in the tests) and the HISTORY events 1-9."""
    async with Database(path) as db:
        repo = Repo(db)
        await repo.record_versions([WAITING_57, PLAN_58], at(EVE, 18), {"57.1": at(EVE, 17, 48)})
        await repo.record_versions([PLAN_57, PLAN_58], at(EVE, 20, 30), {"57.1": at(EVE, 20, 25)})
        await repo.record_versions(
            [replace(PLAN_57, source="mirror")], at(EVE, 20, 35), at(EVE, 20, 31)
        )
        await repo.record_versions([PLAN_57, EMERGENCY_58], at(DAY, 8))
        await repo.record_versions([CANCELLED_57, EMERGENCY_58], at(DAY, 10, 15))
        await repo.record_versions([CANCELLED_57, PLAN_58], at(DAY, 14))
        await repo.record_versions([DST_A], at(DST_DAY, 3, 45))
        await repo.record_versions([DST_B], at(DST_DAY, 3, 15, fold=1))
        await repo.record_events(HISTORY, at(DST_DAY, 4))
        assert await repo.history_counts() == (9, len(HISTORY))


@pytest.fixture(scope="module")
def history_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("history") / "svitlo.db"
    asyncio.run(build_history(path))
    return path


def run(db: Path, out: Path, *extra: str) -> int:
    return export.main(["--db", str(db), "--out", str(out), *extra])


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def by_id(rows: list[dict[str, str]]) -> dict[int, dict[str, str]]:
    return {int(row["id"]): row for row in rows}


@pytest.fixture(scope="module")
def exported(history_db: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("exports")
    assert run(history_db, out) == 0
    return out


def test_writes_both_files_in_id_order_and_reports_counts(
    history_db: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "missing" / "exports"

    assert run(history_db, out) == 0

    with (out / VERSIONS).open(encoding="utf-8", newline="") as f:
        assert next(csv.reader(f)) == VERSION_HEADER
    with (out / EVENTS).open(encoding="utf-8", newline="") as f:
        assert next(csv.reader(f)) == EVENT_HEADER
    assert [row["id"] for row in read_csv(out / VERSIONS)] == [str(i) for i in range(1, 10)]
    assert [row["id"] for row in read_csv(out / EVENTS)] == [str(i) for i in range(1, 10)]
    err = capsys.readouterr().err
    assert f"{out / VERSIONS}: 9 rows" in err
    assert f"{out / EVENTS}: 9 rows" in err


def test_prev_columns_follow_each_stream(exported: Path) -> None:
    rows = by_id(read_csv(exported / VERSIONS))

    assert {i: (r["prev_id"], r["prev_status"]) for i, r in rows.items()} == {
        1: ("", ""),
        2: ("", ""),
        3: ("1", "waiting"),
        4: ("", ""),  # the mirror is its own stream
        5: ("2", "schedule_applies"),
        6: ("3", "schedule_applies"),
        7: ("5", "emergency"),
        8: ("", ""),
        9: ("8", "schedule_applies"),
    }


def test_future_and_past_changes_against_prev(exported: Path) -> None:
    rows = by_id(read_csv(exported / VERSIONS))

    def changes(i: int) -> tuple[str, str, str]:
        row = rows[i]
        return row["future_off_to_on"], row["future_on_to_off"], row["past_changed"]

    assert changes(1) == ("", "", "")  # no prev
    assert changes(3) == ("0", "0", "0")  # D-1: every slot is future, prev was unknown
    # 10:15: slots 21-24 and 36-42 cancelled; slot 17 (08:30, past) became an outage.
    assert changes(6) == ("11", "0", "1")
    assert rows[6]["off_ranges"] == "08:30-10:30"
    assert changes(5) == ("0", "0", "16")  # 08:00: the 16 past slots went unknown
    assert changes(9) == ("7", "7", "0")  # 03:15 on the DST day: the plan moved to the evening


def test_ranges_counts_codes_and_lead(exported: Path) -> None:
    rows = by_id(read_csv(exported / VERSIONS))

    plan = rows[3]
    assert plan["weekday"] == "6"
    assert plan["status"] == "schedule_applies"
    assert plan["off_ranges"] == "09:00-12:30 18:00-21:30"
    assert (plan["off_slots"], plan["possible_slots"], plan["unknown_slots"]) == ("14", "2", "0")
    assert plan["slot_code"] == "Y" * 18 + "N" * 7 + "Y" * 5 + "MM" + "Y" * 4 + "N" * 7 + "Y" * 5
    assert plan["lead_min"] == "-210"  # published at 20:30 the day before
    assert plan["seen_at"] == "2026-10-16T20:30:00+03:00"
    assert plan["seen_at_utc"] == "2026-10-16 17:30:00"
    assert plan["source_updated_at"] == "2026-10-16T20:25:00+03:00"

    waiting = rows[1]
    assert (waiting["origin"], waiting["source"], waiting["group_key"]) == ("live", "yasno", "57.1")
    assert waiting["lead_min"] == "-360"
    assert (waiting["off_slots"], waiting["unknown_slots"]) == ("0", "48")
    assert waiting["off_ranges"] == ""
    assert waiting["slot_code"] == "U" * 48

    assert rows[2]["source_updated_at"] == ""  # 58.2 had no stamp in that payload
    assert rows[4]["source"] == "mirror"
    assert rows[4]["source_updated_at"] == "2026-10-16T20:31:00+03:00"
    assert rows[6]["lead_min"] == "615"
    assert rows[7]["off_ranges"] == "18:00-21:30"


def test_utc_columns_order_rows_across_the_repeated_hour(exported: Path) -> None:
    rows = by_id(read_csv(exported / VERSIONS))
    first, second = rows[8], rows[9]  # 03:45 EEST, then 03:15 EET half an hour later

    assert (first["seen_at"], second["seen_at"]) == (
        "2026-10-25T03:45:00+03:00",
        "2026-10-25T03:15:00+02:00",
    )
    assert second["seen_at"] < first["seen_at"]  # the raw strings sort the wrong way
    assert (first["seen_at_utc"], second["seen_at_utc"]) == (
        "2026-10-25 00:45:00",
        "2026-10-25 01:15:00",
    )
    assert (first["lead_min"], second["lead_min"]) == ("225", "255")  # real minutes


def test_day_and_source_filters(history_db: Path, tmp_path: Path) -> None:
    def ids(out: Path, name: str) -> list[int]:
        return [int(row["id"]) for row in read_csv(out / name)]

    assert run(history_db, tmp_path / "dst", "--since", "2026-10-25") == 0
    assert ids(tmp_path / "dst", VERSIONS) == [8, 9]
    assert ids(tmp_path / "dst", EVENTS) == [9]

    day = ("--since", "2026-10-17", "--until", "2026-10-17")
    assert run(history_db, tmp_path / "day", *day) == 0
    assert ids(tmp_path / "day", VERSIONS) == [1, 2, 3, 4, 5, 6, 7]
    assert ids(tmp_path / "day", EVENTS) == [2, 3, 4, 5, 6, 7, 8]

    assert run(history_db, tmp_path / "until", "--until", "2026-10-16") == 0
    assert ids(tmp_path / "until", VERSIONS) == []
    assert ids(tmp_path / "until", EVENTS) == [1]

    assert run(history_db, tmp_path / "mirror", "--source", "mirror") == 0
    assert ids(tmp_path / "mirror", VERSIONS) == [4]
    assert ids(tmp_path / "mirror", EVENTS) == list(range(1, 10))  # events are not filtered

    assert run(history_db, tmp_path / "yasno", "--source", "yasno", *day) == 0
    yasno = by_id(read_csv(tmp_path / "yasno" / VERSIONS))
    assert sorted(yasno) == [1, 2, 3, 5, 6, 7]
    assert yasno[6]["prev_id"] == "3"


def test_wide_adds_one_column_per_slot(history_db: Path, tmp_path: Path) -> None:
    assert run(history_db, tmp_path, "--wide") == 0

    slot_columns = [f"s{i:02d}" for i in range(SLOTS_PER_DAY)]
    with (tmp_path / VERSIONS).open(encoding="utf-8", newline="") as f:
        assert next(csv.reader(f)) == VERSION_HEADER + slot_columns
    for row in read_csv(tmp_path / VERSIONS):
        assert "".join(row[c] for c in slot_columns) == row["slot_code"]
    plan = by_id(read_csv(tmp_path / VERSIONS))[3]
    assert (plan["s00"], plan["s18"], plan["s30"], plan["s47"]) == ("Y", "N", "M", "Y")


def test_bom_only_on_request(history_db: Path, tmp_path: Path) -> None:
    assert run(history_db, tmp_path / "plain") == 0
    assert run(history_db, tmp_path / "excel", "--bom") == 0

    for name in (VERSIONS, EVENTS):
        assert not (tmp_path / "plain" / name).read_bytes().startswith(b"\xef\xbb\xbf")
        assert (tmp_path / "excel" / name).read_bytes().startswith(b"\xef\xbb\xbfid,")


def test_events_flatten_the_payload(exported: Path) -> None:
    rows = by_id(read_csv(exported / EVENTS))

    post = rows[3]
    assert (post["kind"], post["source"], post["scope"], post["ref"]) == (
        "tg_post",
        "tg",
        "kyiv",
        "dtek_ua/1234",
    )
    assert (post["at"], post["at_utc"], post["day"]) == (
        "2026-10-17T09:05:00+03:00",
        "2026-10-17 06:05:00",
        "2026-10-17",
    )
    assert post["seen_at"] == "2026-10-25T04:00:00+02:00"
    assert post["class"] == "district_accident"
    assert post["districts"] == "Дарницький|Дніпровський"
    assert (post["partial"], post["stale"]) == ("false", "false")
    assert post["payload_json"] == json.dumps(ACCIDENT, ensure_ascii=False, sort_keys=True)
    assert "Дарницький|Дніпровський" in (exported / EVENTS).read_text("utf-8")

    on = rows[2]
    assert (on["kind"], on["started_at"], on["announced"]) == ("emergency_on", STARTED, "true")
    assert on["error"] == on["failures"] == on["districts"] == ""
    up = rows[7]
    assert (up["kind"], up["failures"], up["last_ok_at"]) == ("source_up", "2", STARTED)
    start = rows[1]
    assert start["last_ok_at"] == ""  # bot_start keeps per-source stamps in payload_json only
    assert json.loads(start["payload_json"])["yasno_last_ok_at"] == "2026-10-16T17:00:00+03:00"
    restart = rows[9]
    assert (restart["at"], restart["at_utc"], restart["day"]) == (
        "2026-10-25T03:30:00+02:00",
        "2026-10-25 01:30:00",
        "2026-10-25",
    )
    assert restart["payload_json"] == "{}"


# Rows of the air-raid alert and Ukrenergo collection, which stopped on 2026-10-24: written
# with the payloads those polls wrote, as plain dicts. Old rows keep exporting.
ALERT_ID = "2026-10-17T00:10:00.120000Z"  # siren has no id: the raw start stamp of its alert
ALERT_START = at(DAY, 3, 10)
ALERT_END = at(DAY, 4, 25)
RESTRICTIONS = {
    "class": "restrictions_tomorrow",
    "target_day": DAY.isoformat(),
    "queues_min": 0.5,
    "queues_max": 2.0,
    "kyiv_named": False,
}


def alert_event(
    kind: HistoryKind, when: datetime, level: str, key_end: str, ended_at: datetime | None = None
) -> HistoryEvent:
    payload = {
        "provider": "siren",
        "level": level,
        "threats": ["ballistic", "drones"],
        "started_at": ALERT_START.isoformat(),
        "ended_at": ended_at.isoformat() if ended_at is not None else None,
    }
    key = f"alert:siren:{ALERT_ID}:{key_end}"
    return HistoryEvent(kind, when, "alerts", "kyiv_city", ALERT_ID, payload, key)


SIGNALS = [
    HistoryEvent(
        HistoryKind.TG_POST,
        at(EVE, 19, 40),
        "ukrenergo",
        scope="national",
        ref="Ukrenergo/5123",
        payload=RESTRICTIONS,
        key="tg:Ukrenergo/5123",
    ),
    alert_event(HistoryKind.AIR_ALERT_ON, ALERT_START, "yellow", "on"),
    alert_event(HistoryKind.AIR_ALERT_CHANGE, at(DAY, 3, 40), "red", "red"),
    alert_event(HistoryKind.AIR_ALERT_OFF, ALERT_END, "red", "off", ended_at=ALERT_END),
]


async def test_alert_and_ukrenergo_payloads_fill_their_columns(tmp_path: Path) -> None:
    db = tmp_path / "signals.db"
    async with Database(db) as database:
        assert await Repo(database).record_events(SIGNALS, at(DAY, 23)) == len(SIGNALS)

    assert run(db, tmp_path / "out") == 0

    post, on, change, off = by_id(read_csv(tmp_path / "out" / EVENTS)).values()
    assert (post["kind"], post["source"], post["scope"], post["ref"]) == (
        "tg_post",
        "ukrenergo",
        "national",
        "Ukrenergo/5123",
    )
    assert (post["class"], post["target_day"], post["kyiv_named"]) == (
        "restrictions_tomorrow",
        "2026-10-17",
        "false",
    )
    assert (post["queues_min"], post["queues_max"]) == ("0.5", "2.0")
    assert post["provider"] == post["threats"] == post["districts"] == ""
    alerts = (on, change, off)
    assert [r["kind"] for r in alerts] == ["air_alert_on", "air_alert_change", "air_alert_off"]
    for row in alerts:
        assert (row["source"], row["scope"], row["ref"]) == ("alerts", "kyiv_city", ALERT_ID)
        assert (row["provider"], row["threats"]) == ("siren", "ballistic|drones")
        assert row["started_at"] == "2026-10-17T03:10:00+03:00"
        assert row["target_day"] == row["kyiv_named"] == row["class"] == ""
    assert [r["level"] for r in alerts] == ["yellow", "red", "red"]
    # Until the off the alert is still going on, so the on and the change have no end.
    assert [r["ended_at"] for r in alerts] == ["", "", "2026-10-17T04:25:00+03:00"]
    assert set(RESTRICTIONS) <= set(export.PAYLOAD_COLUMNS)  # every key has a column


DTEK_HOUSE = TrackedHouse("вул. Зqтестова", "21А", "37.1", "21/А")
DTEK_REF = house_ref(b"zq-export-key", DTEK_HOUSE)
DTEK_START = at(DAY, 10, 46)
DTEK_RECORD = DtekRecord(
    DTEK_START, at(DAY, 14, 46), "2", OutageClass.OTHER, sub_type_raw="Зqнова категорія"
)
DTEK_OUTAGE = outage_event(
    Transition(Change.REOPENED, DTEK_RECORD, at(DAY, 15, 5), at(DAY, 14, 0), ("38.1", "37.1")),
    DTEK_HOUSE,
    DTEK_REF,
    street_houses=7,
    street_houses_with_record=1,
    stamp="15:01 17.10.2026",
    plan_at_start="off",
)
DTEK_MAP = AddressMap(
    {
        DTEK_HOUSE: (1, 2),
        TrackedHouse("вул. Зqтестова", "3", "37.1", "3"): (3,),
        TrackedHouse("вул. Зqінша", "1", "38.1", "1"): (4,),
    },
    {StreetMatch.UNMATCHED: 2},
)
DTEK_COVERAGE = coverage_event(DTEK_MAP, at(DAY, 9, 0))


async def test_dtek_outage_and_coverage_payloads_fill_their_columns(tmp_path: Path) -> None:
    db = tmp_path / "dtek.db"
    async with Database(db) as database:
        assert await Repo(database).record_events([DTEK_OUTAGE, DTEK_COVERAGE], at(DAY, 23)) == 2

    assert run(db, tmp_path / "out") == 0

    with (tmp_path / "out" / EVENTS).open(encoding="utf-8", newline="") as f:
        assert next(csv.reader(f)) == EVENT_HEADER
    outage, coverage = by_id(read_csv(tmp_path / "out" / EVENTS)).values()
    assert (outage["kind"], outage["source"], outage["scope"], outage["ref"]) == (
        "dtek_outage",
        "dtek_house",
        "37.1",
        DTEK_REF,
    )
    assert (outage["at"], outage["day"]) == ("2026-10-17T15:05:00+03:00", "2026-10-17")
    assert {key: outage[key] for key in (*DTEK_OUTAGE.payload, "houses_by_group")} == {
        "phase": "reopened",
        "class": "other",
        "type": "2",
        "start": "2026-10-17T10:46:00+03:00",
        "end_est": "2026-10-17T14:46:00+03:00",
        "end_prev": "2026-10-17T14:00:00+03:00",
        "groups": "37.1|38.1",
        "plan_at_start": "off",
        "street_houses": "7",
        "street_houses_with_record": "1",
        "dtek_updated_at": "2026-10-17T15:01:00+03:00",
        "sub_type_raw": "Зqнова категорія",
        "houses_by_group": "",
    }
    assert (coverage["kind"], coverage["scope"], coverage["ref"]) == ("dtek_coverage", "", "")
    assert json.loads(coverage["houses_by_group"]) == {"37.1": 2, "38.1": 1}
    assert coverage["houses_by_group"] == '{"37.1": 2, "38.1": 1}'
    assert (coverage["houses"], coverage["streets"], coverage["unmatched"]) == ("3", "2", "2")
    assert coverage["phase"] == coverage["groups"] == coverage["start"] == ""
    assert set(DTEK_OUTAGE.payload) <= set(export.PAYLOAD_COLUMNS)  # every key has a column
    assert set(DTEK_COVERAGE.payload) <= set(export.PAYLOAD_COLUMNS)


async def test_a_dtek_poll_row_keeps_its_counters_in_payload_json(tmp_path: Path) -> None:
    stats = DtekPollStats(at(DAY, 9, 12))
    stats.requests, stats.bootstraps, stats.rounds, stats.expiry = 9, 1, 2, 1
    stats.hot, stats.on_demand = 3, 2
    row = stats.event(
        at(DAY, 10, 0),
        streets=3,
        houses=4,
        unmatched=1,
        records=1,
        ambiguous_houses=0,
        never_seen=1,
        group_mismatch=0,
        streets_skipped=0,
    )
    db = tmp_path / "poll.db"
    async with Database(db) as database:
        assert await Repo(database).record_events([row], at(DAY, 10, 0)) == 1

    assert run(db, tmp_path / "out") == 0

    with (tmp_path / "out" / EVENTS).open(encoding="utf-8", newline="") as f:
        assert next(csv.reader(f)) == EVENT_HEADER  # no column of its own
    (poll,) = read_csv(tmp_path / "out" / EVENTS)
    assert (poll["kind"], poll["source"], poll["at"]) == (
        "dtek_poll",
        "dtek_house",
        "2026-10-17T09:12:00+03:00",  # the window start
    )
    assert (poll["houses"], poll["streets"], poll["unmatched"]) == ("4", "3", "1")
    assert set(POLL_KEYS) & set(export.PAYLOAD_COLUMNS) == {"houses", "streets", "unmatched"}
    payload = json.loads(poll["payload_json"])
    assert payload == dict(row.payload)
    assert (payload["requests"], payload["bootstraps"], payload["rounds"]) == (9, 1, 2)
    assert payload["expiry"] == 1  # the ETA asks: payload_json only, like every counter
    assert (payload["hot"], payload["on_demand"]) == (3, 2)  # hot and on-demand asks too
    assert payload["window_end"] == "2026-10-17T10:00:00+03:00"


def test_no_cell_starts_a_spreadsheet_formula(history_db: Path, tmp_path: Path) -> None:
    assert run(history_db, tmp_path, "--wide") == 0

    for name in (VERSIONS, EVENTS):
        with (tmp_path / name).open(encoding="utf-8", newline="") as f:
            for row in csv.reader(f):
                assert not [cell for cell in row if cell.startswith(("=", "+", "@"))]
    errors = [row["error"] for row in read_csv(tmp_path / EVENTS) if row["error"]]
    assert errors == ['\'=HYPERLINK("http://example.invalid")', "'@SUM(A1)", "'+1 -2"]


def test_the_database_file_is_left_unchanged(history_db: Path, tmp_path: Path) -> None:
    before = history_db.read_bytes()

    assert run(history_db, tmp_path) == 0

    assert history_db.read_bytes() == before


def test_reads_rows_still_in_the_wal_of_a_running_writer(history_db: Path, tmp_path: Path) -> None:
    db = tmp_path / "live.db"
    shutil.copyfile(history_db, db)
    with closing(sqlite3.connect(db)) as writer:
        assert writer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        writer.execute(
            "INSERT INTO history_events (kind, at, day, seen_at, source) "
            "VALUES ('bot_start', '2026-10-26T08:00:00+02:00', '2026-10-26', "
            "'2026-10-26T08:00:00+02:00', 'bot')"
        )
        writer.commit()

        assert run(db, tmp_path / "out") == 0

    assert [row["id"] for row in read_csv(tmp_path / "out" / EVENTS)][-1] == "10"


def test_missing_file_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "nope.db"

    assert run(missing, tmp_path / "out") == 2

    assert "nope.db" in capsys.readouterr().err
    assert not missing.exists()
    assert not (tmp_path / "out").exists()


def test_schema_before_history_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "v2.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(MIGRATIONS[1] + MIGRATIONS[2] + "PRAGMA user_version = 2;")

    assert run(db, tmp_path / "out") == 2

    assert "schema version 2" in capsys.readouterr().err
    assert not (tmp_path / "out" / VERSIONS).exists()


def test_slot_code_covers_every_slot_state() -> None:
    assert set(export.SLOT_CODE) == {s.value for s in SlotState}
    assert len(set(export.SLOT_CODE.values())) == len(export.SLOT_CODE)


def test_time_constants_match_the_package() -> None:
    assert (export.SLOT_MINUTES, export.SLOTS_PER_DAY) == (SLOT_MINUTES, SLOTS_PER_DAY)
    assert export.KYIV.key == KYIV.key


def test_script_runs_without_the_svitlo_package() -> None:
    source = EXPORT_PY.read_text("utf-8")

    assert "import svitlo" not in source
    assert "from svitlo" not in source
