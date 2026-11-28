import json
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import pytest

from svitlo.emergency.dtek_house import DtekRecord, HouseState, OutageClass, Phase
from svitlo.storage import db as db_module
from svitlo.storage.db import MIGRATIONS, SCHEMA_VERSION, Database
from svitlo.storage.repo import (
    ADDRESS_KEY_PREFIXES,
    DtekMatch,
    DtekStatus,
    Location,
    PinRecord,
    Repo,
    UserSettings,
    address_key,
)
from svitlo.timeutil import KYIV

DAY = date(2026, 10, 13)
NOW = datetime(2026, 10, 13, 12, 30, tzinfo=KYIV)
STAMP = NOW.isoformat()

# One row in every schema v1 table, in v1 column order.
V1_ROWS: dict[str, list[tuple]] = {
    "users": [(1, STAMP, '{"remind_minutes": 15}'), (2, STAMP, "{}")],
    "addresses": [(1, "вул. Пчілки Олени", "1", 450, "57.1", "right", STAMP)],
    "schedule_days": [
        ("57.1", "2026-10-13", "schedule_applies", ",".join(["on"] * 48), "h", "yasno", STAMP)
    ],
    "source_state": [("yasno", 'W/"abc"', STAMP, STAMP, 0, None, 0)],
    "emergency_state": [("kyiv", 1, "tg", STAMP, None, "dtek_ua/4600")],
    "tg_feed": [("dtek_ua", 4601)],
    "pinned": [(1, 100, "2026-10-13", "h1")],
    "deliveries": [
        ("remind:57.1:2026-10-13:18:off", 1, STAMP),
        ("today:57.1:2026-10-13:abc", 1, STAMP),
    ],
}


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "svitlo.db"


@pytest.fixture
def at_v4(monkeypatch: pytest.MonkeyPatch) -> None:
    """Migrate only up to schema v4, so the frozen steps keep their own tests.

    `Database.migrate` reads the module's SCHEMA_VERSION when it runs; inside such a test
    this module's SCHEMA_VERSION (imported before) still names the latest one.
    """
    monkeypatch.setattr(db_module, "SCHEMA_VERSION", 4)


@pytest.fixture
def at_v5(monkeypatch: pytest.MonkeyPatch) -> None:
    """Migrate only up to schema v5 (see `at_v4`)."""
    monkeypatch.setattr(db_module, "SCHEMA_VERSION", 5)


def make_v1_db(path: Path) -> None:
    """A schema v1 file as the previous release left it (WAL mode, rows in every table)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as raw:
        raw.execute("PRAGMA journal_mode=WAL")
        raw.executescript(MIGRATIONS[1])
        for table, rows in V1_ROWS.items():
            marks = ", ".join("?" * len(rows[0]))
            raw.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
        raw.execute("PRAGMA user_version = 1")
        raw.commit()


def query(path: Path, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(path)) as raw:
        return raw.execute(sql).fetchall()


def user_version(path: Path) -> int:
    return query(path, "PRAGMA user_version")[0][0]


def tables(path: Path) -> set[str]:
    return {name for (name,) in query(path, "SELECT name FROM sqlite_master WHERE type='table'")}


def table_info(path: Path, table: str) -> list[tuple]:
    return query(path, f"PRAGMA table_info({table})")


def table_rows(path: Path) -> dict[str, list[tuple]]:
    return {table: query(path, f"SELECT * FROM {table} ORDER BY 1, 2") for table in V1_ROWS}


def backups(path: Path) -> list[str]:
    return sorted(p.name for p in path.parent.glob("*.bak"))


async def test_fresh_database_reaches_the_latest_schema(db_path: Path) -> None:
    assert SCHEMA_VERSION == 6
    assert sorted(MIGRATIONS) == [1, 2, 3, 4, 5, 6] == list(range(1, SCHEMA_VERSION + 1))
    async with Database(db_path) as db:
        assert await db.user_version() == SCHEMA_VERSION
    assert tables(db_path) >= {*V1_ROWS, "planned_days"}
    # (name, type, notnull, pk position)
    assert [(c[1], c[2], c[3], c[5]) for c in table_info(db_path, "planned_days")] == [
        ("group_key", "TEXT", 1, 1),
        ("day", "TEXT", 1, 2),
        ("slots", "TEXT", 1, 0),
        ("hash", "TEXT", 1, 0),
        ("source", "TEXT", 1, 0),
        ("captured_at", "TEXT", 1, 0),
    ]
    # (name, type, notnull, default, pk position)
    assert [tuple(c[1:]) for c in table_info(db_path, "addresses")] == [
        ("id", "INTEGER", 0, None, 1),
        ("chat_id", "INTEGER", 1, None, 0),
        ("position", "INTEGER", 1, None, 0),
        ("name", "TEXT", 0, None, 0),
        ("street_label", "TEXT", 1, None, 0),
        ("house_label", "TEXT", 1, None, 0),
        ("yasno_street_id_hint", "INTEGER", 0, None, 0),
        ("group_key", "TEXT", 1, None, 0),
        ("bank", "TEXT", 0, None, 0),
        ("resolved_at", "TEXT", 1, None, 0),
        ("notify", "INTEGER", 1, "1", 0),
        ("pin", "INTEGER", 1, "1", 0),
    ]
    assert [tuple(c[1:]) for c in table_info(db_path, "pinned")] == [
        ("address_id", "INTEGER", 0, None, 1),
        ("message_id", "INTEGER", 1, None, 0),
        ("day", "TEXT", 1, None, 0),
        ("content_hash", "TEXT", 1, None, 0),
        ("heading", "TEXT", 1, "''", 0),
        ("kind", "TEXT", 1, "'schedule'", 0),
        ("lang", "TEXT", 1, "'ru'", 0),
    ]
    # the group lookup is indexed, and (chat_id, position) is unique
    assert {r[1] for r in query(db_path, "PRAGMA index_list(addresses)")} == {
        "addresses_group_key",
        "sqlite_autoindex_addresses_1",
    }
    assert [r[2] for r in query(db_path, "PRAGMA index_info(addresses_group_key)")] == ["group_key"]
    # (table, from, to, on delete)
    assert [
        (r[2], r[3], r[4], r[6]) for r in query(db_path, "PRAGMA foreign_key_list(pinned)")
    ] == [("addresses", "address_id", "id", "CASCADE")]
    assert [
        (r[2], r[3], r[4], r[6]) for r in query(db_path, "PRAGMA foreign_key_list(addresses)")
    ] == [("users", "chat_id", "chat_id", "CASCADE")]
    assert backups(db_path) == []  # a new file has nothing to back up


async def test_v1_database_upgrades_with_every_row_kept(db_path: Path) -> None:
    make_v1_db(db_path)
    async with Database(db_path) as db:
        assert await db.user_version() == SCHEMA_VERSION
        repo = Repo(db)
        assert await repo.get_pin(1) == PinRecord(1, 1, 100, DAY, "h1", "", "schedule")
        assert await repo.get_settings(1) == {"remind_minutes": 15}
    assert table_rows(db_path) == {
        **V1_ROWS,
        "addresses": [
            (1, 1, 1, None, "вул. Пчілки Олени", "1", 450, "57.1", "right", STAMP, 1, 1)
        ],
        "pinned": [(1, 100, "2026-10-13", "h1", "", "schedule", "ru")],
        "deliveries": [(f"{key}:a1", chat, at) for key, chat, at in V1_ROWS["deliveries"]],
    }
    # All steps ran from the one v1 backup, and the v1 schedule row seeds the history
    assert backups(db_path) == ["svitlo.db.v1.bak"]
    assert seed_rows(db_path) == [
        ("yasno", "57.1", "2026-10-13", "schedule_applies", ON_SLOTS, "h", None, STAMP, "seed")
    ]


# --- schema v3: history ---------------------------------------------------------

ON_SLOTS = ",".join(["on"] * 48)
OFF_SLOTS = ",".join(["on"] * 18 + ["off"] * 7 + ["on"] * 23)
UNKNOWN_SLOTS = ",".join(["unknown"] * 48)
APPLIES = "schedule_applies"
LATER = "2026-10-14T08:00:00+03:00"
CAPTURED = "2026-10-13T21:00:00+03:00"

# Rows a v2 file holds on top of V1_ROWS: an emergency day and a no_outages day, both
# with a planned copy, and a day stored from the mirror.
V2_SCHEDULE_DAYS = [
    ("57.1", "2026-10-14", "emergency", UNKNOWN_SLOTS, "he", "yasno", LATER),
    ("53.1", "2026-10-13", "no_outages", ON_SLOTS, "hn", "yasno", STAMP),
    ("1.1", "2026-10-13", "schedule_applies", OFF_SLOTS, "hm", "mirror", STAMP),
]
V2_PLANNED_DAYS = [
    ("57.1", "2026-10-14", OFF_SLOTS, "hp", "mirror", CAPTURED),
    ("53.1", "2026-10-13", OFF_SLOTS, "hq", "yasno", CAPTURED),
]
V2_TABLES = (*V1_ROWS, "planned_days")
HISTORY_COLUMNS = "source, group_key, day, status, slots, hash, source_updated_at, seen_at, origin"


def make_v2_db(path: Path) -> None:
    """A schema v2 file as v3 left it: v1 rows upgraded, plus v2 schedule rows."""
    make_v1_db(path)
    with closing(sqlite3.connect(path)) as raw:
        raw.executescript(MIGRATIONS[2])
        raw.executemany("INSERT INTO schedule_days VALUES (?, ?, ?, ?, ?, ?, ?)", V2_SCHEDULE_DAYS)
        raw.executemany("INSERT INTO planned_days VALUES (?, ?, ?, ?, ?, ?)", V2_PLANNED_DAYS)
        raw.execute("PRAGMA user_version = 2")
        raw.commit()


def v2_rows(path: Path) -> dict[str, list[tuple]]:
    return {table: query(path, f"SELECT * FROM {table} ORDER BY 1, 2") for table in V2_TABLES}


def seed_rows(path: Path) -> list[tuple]:
    return query(path, f"SELECT {HISTORY_COLUMNS} FROM schedule_versions ORDER BY id")


def with_pinned_lang(rows: dict[str, list[tuple]]) -> dict[str, list[tuple]]:
    """`rows` as schema v4 holds them: every pinned row gains lang 'ru'."""
    return {**rows, "pinned": [(*row, "ru") for row in rows["pinned"]]}


async def test_fresh_database_has_the_history_tables(db_path: Path) -> None:
    async with Database(db_path):
        pass
    assert tables(db_path) >= {"schedule_versions", "history_events"}
    # (name, type, notnull, default, pk position)
    assert [tuple(c[1:]) for c in table_info(db_path, "schedule_versions")] == [
        ("id", "INTEGER", 0, None, 1),
        ("source", "TEXT", 1, None, 0),
        ("group_key", "TEXT", 1, None, 0),
        ("day", "TEXT", 1, None, 0),
        ("status", "TEXT", 1, None, 0),
        ("slots", "TEXT", 1, None, 0),
        ("hash", "TEXT", 1, None, 0),
        ("source_updated_at", "TEXT", 0, None, 0),
        ("seen_at", "TEXT", 1, None, 0),
        ("origin", "TEXT", 1, "'live'", 0),
    ]
    assert [tuple(c[1:]) for c in table_info(db_path, "history_events")] == [
        ("id", "INTEGER", 0, None, 1),
        ("kind", "TEXT", 1, None, 0),
        ("at", "TEXT", 1, None, 0),
        ("day", "TEXT", 1, None, 0),
        ("seen_at", "TEXT", 1, None, 0),
        ("source", "TEXT", 1, None, 0),
        ("scope", "TEXT", 0, None, 0),
        ("ref", "TEXT", 0, None, 0),
        ("payload", "TEXT", 1, "'{}'", 0),
        ("dedupe_key", "TEXT", 0, None, 0),
    ]
    # The stream head lookup is indexed in stream order
    assert [r[2] for r in query(db_path, "PRAGMA index_info(schedule_versions_stream)")] == [
        "group_key",
        "day",
        "source",
        "id",
    ]
    # dedupe_key is unique (an automatic index); NULL keys never collide
    unique = [r for r in query(db_path, "PRAGMA index_list(history_events)") if r[2]]
    assert [r[0] for r in query(db_path, f"PRAGMA index_info({unique[0][1]})")] == [0]
    assert seed_rows(db_path) == []  # nothing to seed in a new file
    assert query(db_path, "SELECT COUNT(*) FROM history_events") == [(0,)]


async def test_history_tables_hold_no_text_columns(db_path: Path) -> None:
    async with Database(db_path):
        pass
    for table in ("schedule_versions", "history_events"):
        names = [c[1] for c in table_info(db_path, table)]
        assert names, table
        assert not [n for n in names if any(w in n for w in ("text", "body", "evidence"))]
        assert not [n for n in names if "chat" in n or "user" in n]


async def test_schedule_versions_origin_is_live_or_seed(db_path: Path) -> None:
    async with Database(db_path):
        pass
    insert = (
        "INSERT INTO schedule_versions (source, group_key, day, status, slots, hash, seen_at"
        "{extra}) VALUES ('yasno', '57.1', '2026-10-13', 'waiting', 'unknown', 'h', '{stamp}'"
        "{value})"
    )
    with closing(sqlite3.connect(db_path)) as raw:
        raw.execute(insert.format(extra="", stamp=STAMP, value=""))
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(insert.format(extra=", origin", stamp=STAMP, value=", 'guess'"))
        assert raw.execute("SELECT origin FROM schedule_versions").fetchall() == [("live",)]


@pytest.mark.usefixtures("at_v4")
async def test_v2_database_upgrades_and_seeds_the_history(db_path: Path) -> None:
    make_v2_db(db_path)
    before = v2_rows(db_path)
    async with Database(db_path) as db:
        assert await db.user_version() == 4
    assert v2_rows(db_path) == with_pinned_lang(before)  # every v2 row kept
    assert backups(db_path) == ["svitlo.db.v2.bak"]
    backup = db_path.with_name("svitlo.db.v2.bak")
    assert user_version(backup) == 2
    assert v2_rows(backup) == before

    rows = query(db_path, f"SELECT id, {HISTORY_COLUMNS} FROM schedule_versions ORDER BY id")
    assert [r[1:] for r in rows] == [
        # the plan the 57.1 emergency replaced, from its own source, comes first
        ("mirror", "57.1", "2026-10-14", APPLIES, OFF_SLOTS, "hp", None, CAPTURED, "seed"),
        # then every schedule_days row, by day and group
        ("mirror", "1.1", "2026-10-13", APPLIES, OFF_SLOTS, "hm", None, STAMP, "seed"),
        ("yasno", "53.1", "2026-10-13", "no_outages", ON_SLOTS, "hn", None, STAMP, "seed"),
        ("yasno", "57.1", "2026-10-13", APPLIES, ON_SLOTS, "h", None, STAMP, "seed"),
        ("yasno", "57.1", "2026-10-14", "emergency", UNKNOWN_SLOTS, "he", None, LATER, "seed"),
    ]
    planned, emergency = rows[0], rows[-1]
    assert planned[0] < emergency[0]
    # no planned seed for a day that is not an emergency (its planned copy is "hq")
    assert "hq" not in {r[6] for r in rows}
    assert query(db_path, "SELECT COUNT(*) FROM history_events") == [(0,)]


@pytest.mark.usefixtures("at_v4")
async def test_failing_v3_step_keeps_v2_and_its_data(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_v2_db(db_path)
    before = v2_rows(db_path)
    with monkeypatch.context() as m:
        # The tables and seed rows are made before the bad statement, so they must be undone.
        m.setitem(MIGRATIONS, 3, MIGRATIONS[3] + "\nTHIS IS NOT SQL;")
        with pytest.raises(sqlite3.OperationalError):
            async with Database(db_path):
                pass
    assert user_version(db_path) == 2
    assert v2_rows(db_path) == before
    assert not tables(db_path) & {"schedule_versions", "history_events"}

    async with Database(db_path) as db:  # the next start applies the step, seeding once
        assert await db.user_version() == 4
    assert v2_rows(db_path) == with_pinned_lang(before)
    assert len(seed_rows(db_path)) == 1 + len(V1_ROWS["schedule_days"]) + len(V2_SCHEDULE_DAYS)
    assert backups(db_path) == ["svitlo.db.v2.bak"]


# --- schema v4: languages -------------------------------------------------------

V3_TABLES = (*V2_TABLES, "schedule_versions", "history_events")
V3_PINNED_COLUMNS = ["chat_id", "message_id", "day", "content_hash", "heading", "kind"]
TOMORROW_HEADING = "📅 <b>График на завтра</b>"
V3_LIVE_VERSION = ("yasno", "57.1", "2026-10-15", APPLIES, OFF_SLOTS, "hv", LATER, LATER, "live")
V3_EVENT = (
    "emergency_on",
    STAMP,
    "2026-10-13",
    STAMP,
    "tg",
    "kyiv",
    "dtek_ua/4600",
    '{"kind": "екстрені"}',
    "em:kyiv:4600",
)
# The rollback that build.md documents: a v4 database back to v3, for v4 code.
ROLLBACK_TO_V3 = (
    "BEGIN IMMEDIATE; UPDATE pinned SET heading = '' WHERE lang <> 'ru'; "
    "ALTER TABLE pinned DROP COLUMN lang; PRAGMA user_version = 3; COMMIT;"
)


def make_v3_db(path: Path) -> None:
    """A schema v3 file as v4 left it: v2 rows, the seeded history and live history."""
    make_v2_db(path)
    with closing(sqlite3.connect(path)) as raw:
        raw.executescript(MIGRATIONS[3])
        raw.execute(
            f"INSERT INTO schedule_versions ({HISTORY_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            V3_LIVE_VERSION,
        )
        raw.execute(
            "INSERT INTO history_events (kind, at, day, seen_at, source, scope, ref, payload, "
            "dedupe_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            V3_EVENT,
        )
        raw.execute(
            "UPDATE pinned SET heading = ?, kind = 'tomorrow' WHERE chat_id = 1",
            (TOMORROW_HEADING,),
        )
        raw.execute("PRAGMA user_version = 3")
        raw.commit()


def v3_rows(path: Path) -> dict[str, list[tuple]]:
    return {table: query(path, f"SELECT * FROM {table} ORDER BY 1, 2") for table in V3_TABLES}


def pinned_columns(path: Path) -> list[str]:
    return [c[1] for c in table_info(path, "pinned")]


@pytest.mark.usefixtures("at_v4")
async def test_v3_database_upgrades_to_v4_with_every_row_kept(db_path: Path) -> None:
    make_v3_db(db_path)
    before = v3_rows(db_path)
    assert before["pinned"] == [(1, 100, "2026-10-13", "h1", TOMORROW_HEADING, "tomorrow")]
    assert V3_LIVE_VERSION in [r[1:] for r in before["schedule_versions"]]
    assert [r[1:] for r in before["history_events"]] == [V3_EVENT]

    async with Database(db_path) as db:
        assert await db.user_version() == 4
    # Read raw: the Repo's SQL is written for the latest schema, not for v4.
    assert query(db_path, "SELECT * FROM pinned") == [
        (1, 100, "2026-10-13", "h1", TOMORROW_HEADING, "tomorrow", "ru")
    ]

    assert v3_rows(db_path) == with_pinned_lang(before)  # every row kept, history included
    # No language is written for users from before v5: they stay unknown
    assert query(db_path, "SELECT * FROM users ORDER BY 1") == V1_ROWS["users"]
    assert backups(db_path) == ["svitlo.db.v3.bak"]
    backup = db_path.with_name("svitlo.db.v3.bak")
    assert user_version(backup) == 3
    assert v3_rows(backup) == before
    assert pinned_columns(backup) == V3_PINNED_COLUMNS


@pytest.mark.usefixtures("at_v4")
async def test_failing_v4_step_keeps_v3_and_its_data(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_v3_db(db_path)
    before = v3_rows(db_path)
    with monkeypatch.context() as m:
        # The column is added before the bad statement, so it must be undone.
        m.setitem(MIGRATIONS, 4, MIGRATIONS[4] + "\nTHIS IS NOT SQL;")
        with pytest.raises(sqlite3.OperationalError):
            async with Database(db_path):
                pass
    assert user_version(db_path) == 3
    assert pinned_columns(db_path) == V3_PINNED_COLUMNS
    assert v3_rows(db_path) == before

    async with Database(db_path) as db:  # the next start applies the step
        assert await db.user_version() == 4
    assert v3_rows(db_path) == with_pinned_lang(before)
    assert backups(db_path) == ["svitlo.db.v3.bak"]


@pytest.mark.usefixtures("at_v4")
async def test_v4_rolls_back_losslessly_by_dropping_the_column(db_path: Path) -> None:
    async with Database(db_path):
        pass
    with closing(sqlite3.connect(db_path)) as raw:
        raw.executemany("INSERT INTO users VALUES (?, ?, '{}')", [(1, STAMP), (2, STAMP)])
        raw.executemany(
            "INSERT INTO pinned VALUES (?, ?, '2026-10-13', ?, ?, 'schedule', ?)",
            [(1, 100, "h1", "📅 <b>График</b>", "ru"), (2, 200, "h2", "📅 <b>Графік</b>", "uk")],
        )
        raw.commit()
    assert user_version(db_path) == 4

    with closing(sqlite3.connect(db_path, isolation_level=None)) as raw:
        raw.executescript(ROLLBACK_TO_V3)

    assert user_version(db_path) == 3
    assert pinned_columns(db_path) == V3_PINNED_COLUMNS
    assert query(db_path, "SELECT * FROM pinned ORDER BY 1") == [
        (1, 100, "2026-10-13", "h1", "📅 <b>График</b>", "schedule"),  # Russian: kept
        (2, 200, "2026-10-13", "h2", "", "schedule"),  # Ukrainian: cleared for v4 code
    ]

    async with Database(db_path) as db:  # upgrading again applies V4 once more
        assert await db.user_version() == 4
    assert query(db_path, "SELECT * FROM pinned ORDER BY 1") == [
        (1, 100, "2026-10-13", "h1", "📅 <b>График</b>", "schedule", "ru"),
        (2, 200, "2026-10-13", "h2", "", "schedule", "ru"),
    ]
    assert query(db_path, "SELECT chat_id FROM users ORDER BY 1") == [(1,), (2,)]


# --- schema v5: multiple addresses ----------------------------------------------

# The checks build.md's in-place rollback runs first: (0, 0, 0) means it loses nothing.
ROLLBACK_PRECHECK = (
    "SELECT COUNT(*) - COUNT(DISTINCT chat_id), COALESCE(SUM(notify = 0), 0), "
    "COALESCE(SUM(name IS NOT NULL), 0) FROM addresses"
)
# The in-place rollback that build.md documents: a v5 database back to v4, for v5
# code (1e33d27). Each chat keeps its primary address, that address's pin and its marks.
ROLLBACK_TO_V4 = """
BEGIN IMMEDIATE;
UPDATE users SET settings_json = CASE WHEN NOT json_valid(settings_json) THEN '{"pinned": false}'
        ELSE json_set(settings_json, '$.pinned', json('false')) END
    WHERE (SELECT pin FROM addresses a WHERE a.chat_id = users.chat_id ORDER BY a.position, a.id LIMIT 1) = 0
      AND CASE WHEN json_valid(settings_json) THEN json_type(settings_json, '$.pinned') END IS NOT 'false';
UPDATE users SET settings_json = json_remove(settings_json, '$.pinned')
    WHERE (SELECT pin FROM addresses a WHERE a.chat_id = users.chat_id ORDER BY a.position, a.id LIMIT 1) = 1
      AND CASE WHEN json_valid(settings_json) THEN json_type(settings_json, '$.pinned') END = 'false';
DROP INDEX addresses_group_key;
ALTER TABLE addresses RENAME TO addresses_v5;
ALTER TABLE pinned RENAME TO pinned_v5;
CREATE TABLE addresses (chat_id INTEGER PRIMARY KEY REFERENCES users(chat_id) ON DELETE CASCADE, street_label TEXT NOT NULL, house_label TEXT NOT NULL, yasno_street_id_hint INTEGER, group_key TEXT NOT NULL, bank TEXT CHECK (bank IS NULL OR bank IN ('left', 'right')), resolved_at TEXT NOT NULL);
CREATE TABLE pinned (chat_id INTEGER PRIMARY KEY REFERENCES users(chat_id) ON DELETE CASCADE, message_id INTEGER NOT NULL, day TEXT NOT NULL, content_hash TEXT NOT NULL, heading TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'schedule', lang TEXT NOT NULL DEFAULT 'ru');
INSERT INTO addresses SELECT chat_id, street_label, house_label, yasno_street_id_hint, group_key, bank, resolved_at FROM addresses_v5 a
    WHERE a.id = (SELECT b.id FROM addresses_v5 b WHERE b.chat_id = a.chat_id ORDER BY b.position, b.id LIMIT 1) ORDER BY chat_id;
INSERT INTO pinned SELECT a.chat_id, p.message_id, p.day, p.content_hash, p.heading, p.kind, p.lang
    FROM pinned_v5 p JOIN addresses_v5 a ON a.id = p.address_id
    WHERE a.id = (SELECT b.id FROM addresses_v5 b WHERE b.chat_id = a.chat_id ORDER BY b.position, b.id LIMIT 1);
DELETE FROM deliveries WHERE EXISTS (SELECT 1 FROM addresses_v5 a WHERE a.chat_id = deliveries.chat_id
    AND a.id <> (SELECT b.id FROM addresses_v5 b WHERE b.chat_id = a.chat_id ORDER BY b.position, b.id LIMIT 1)
    AND deliveries.event_key LIKE '%:a' || a.id);
UPDATE OR REPLACE deliveries
    SET event_key = substr(event_key, 1, length(event_key) - length(':a' || (SELECT b.id FROM addresses_v5 b WHERE b.chat_id = deliveries.chat_id ORDER BY b.position, b.id LIMIT 1)))
    WHERE event_key LIKE '%:a' || (SELECT b.id FROM addresses_v5 b WHERE b.chat_id = deliveries.chat_id ORDER BY b.position, b.id LIMIT 1);
DROP TABLE pinned_v5;
DROP TABLE addresses_v5;
CREATE INDEX addresses_group_key ON addresses(group_key);
PRAGMA user_version = 4;
COMMIT;
"""  # noqa: E501
# The fallback rollback in build.md restores the v4 backup, then carries over the history
# recorded at v5 from the moved-aside v5 file (`path`; build.md quotes it formatted with
# 'data/post-plan6/svitlo.db'). V5 leaves both history tables as they are, and they are
# append-only, so the rows to copy are the ones with a larger id.
CARRY_HISTORY_OVER = (
    "ATTACH '{path}' AS v5; BEGIN IMMEDIATE; "
    "INSERT INTO main.schedule_versions SELECT * FROM v5.schedule_versions "
    "WHERE id > (SELECT COALESCE(MAX(id), 0) FROM main.schedule_versions); "
    "INSERT INTO main.history_events SELECT * FROM v5.history_events "
    "WHERE id > (SELECT COALESCE(MAX(id), 0) FROM main.history_events); "
    "COMMIT; DETACH v5;"
)

# What a v4 file holds on top of the v3 rows: chats 3-5 with an address each and settings
# that exercise the pin copy (off; malformed JSON; on), a pin for chat 4 (address id 3,
# so chat → id is not the identity) and one delivery of every key kind for chat 4.
V4_USERS = [
    (3, STAMP, '{"pinned": false, "language": "uk"}'),
    (4, STAMP, "{"),
    (5, STAMP, '{"language": "ru", "pinned": true}'),
]
V4_ADDRESSES = [
    (3, "вул. Українки Лесі", "5", 900, "53.1", None, STAMP),
    (4, "вул. Спортивна", "5", None, "53.1", "left", STAMP),
    (5, "бул. Приймаченко", "3", 77, "22.1", "right", STAMP),
]
V4_PIN = (4, 400, "2026-10-13", "h4", "", "schedule", "ru")
STARTED = "2026-10-13T09:00:00+03:00"
SCOPED_KEYS = [  # one per ADDRESS_KEY_PREFIXES entry, in that order
    "today:53.1:2026-10-13:abc",
    "tomorrow:53.1:2026-10-14:def",
    "em:day:2026-10-13:on",
    f"em:left:{STARTED}:on",
    f"em:right:{STARTED}:unclear",
    "remind:4:2026-10-13:18:off",
    "digest:4:2026-10-13:07:00",
    f"group:57.1:53.1:{STAMP}",
]
CHAT_KEYS = [f"em:kyiv:{STARTED}:unclear", "acc:4605", "announce:plan3", f"stale:yasno:{STAMP}"]
NO_ADDRESS_KEY = "today:57.1:2026-10-13:abc"  # chat 2 has no address
V4_TABLES = V3_TABLES
V5_ADDRESSES = [  # chats 1, 3, 4, 5 get ids 1-4; chat 3's pin copies its "pinned": false
    (1, 1, 1, None, "вул. Пчілки Олени", "1", 450, "57.1", "right", STAMP, 1, 1),
    (2, 3, 1, None, "вул. Українки Лесі", "5", 900, "53.1", None, STAMP, 1, 0),
    (3, 4, 1, None, "вул. Спортивна", "5", None, "53.1", "left", STAMP, 1, 1),
    (4, 5, 1, None, "бул. Приймаченко", "3", 77, "22.1", "right", STAMP, 1, 1),
]
V5_PINNED = [
    (1, 100, "2026-10-13", "h1", TOMORROW_HEADING, "tomorrow", "uk"),
    (3, 400, "2026-10-13", "h4", "", "schedule", "ru"),
]
WORK = Location("вул. Спортивна", "7", 12, "12.1", "left", NOW)


def make_v4_db(path: Path) -> None:
    """A schema v4 file as v5 left it, built with stdlib sqlite3 (see the V4_* rows)."""
    make_v3_db(path)
    with closing(sqlite3.connect(path)) as raw:
        raw.executescript(MIGRATIONS[4])
        raw.execute("UPDATE pinned SET lang = 'uk' WHERE chat_id = 1")
        raw.executemany("INSERT INTO users VALUES (?, ?, ?)", V4_USERS)
        raw.executemany("INSERT INTO addresses VALUES (?, ?, ?, ?, ?, ?, ?)", V4_ADDRESSES)
        raw.execute("INSERT INTO pinned VALUES (?, ?, ?, ?, ?, ?, ?)", V4_PIN)
        raw.executemany(
            "INSERT INTO deliveries VALUES (?, ?, ?)",
            [(key, 4, STAMP) for key in SCOPED_KEYS + CHAT_KEYS] + [(NO_ADDRESS_KEY, 2, STAMP)],
        )
        raw.execute("PRAGMA user_version = 4")
        raw.commit()


def v4_rows(path: Path) -> dict[str, list[tuple]]:
    return {table: query(path, f"SELECT * FROM {table} ORDER BY 1, 2") for table in V4_TABLES}


def migrated_deliveries(before: list[tuple]) -> list[tuple]:
    """The v4 delivery rows as V5 rewrites them: the 8 per-address kinds gain ':a<id>'."""
    ids = {row[1]: row[0] for row in V5_ADDRESSES}  # chat_id -> its address id
    rows = []
    for key, chat, at in before:
        scoped = chat in ids and key.startswith(ADDRESS_KEY_PREFIXES)
        rows.append((address_key(key, ids[chat]) if scoped else key, chat, at))
    return sorted(rows)


def check_v5_integrity(path: Path) -> None:
    assert query(path, "PRAGMA foreign_key_check") == []
    assert query(path, "PRAGMA integrity_check") == [("ok",)]


@pytest.mark.usefixtures("at_v5")
async def test_v4_database_upgrades_to_v5_with_every_row_kept(db_path: Path) -> None:
    make_v4_db(db_path)
    before = v4_rows(db_path)

    async with Database(db_path) as db:
        assert await db.user_version() == 5

    after = v4_rows(db_path)
    assert after["addresses"] == V5_ADDRESSES
    assert after["pinned"] == V5_PINNED
    assert after["deliveries"] == migrated_deliveries(before["deliveries"])
    chat4 = {key for key, chat, _ in after["deliveries"] if chat == 4}
    assert chat4 == {f"{key}:a3" for key in SCOPED_KEYS} | set(CHAT_KEYS)
    assert (NO_ADDRESS_KEY, 2, STAMP) in after["deliveries"]  # a chat with no address: kept
    assert ("remind:57.1:2026-10-13:18:off:a1", 1, STAMP) in after["deliveries"]
    # users are byte-identical, malformed JSON and languages included
    assert query(db_path, "SELECT chat_id, hex(settings_json) FROM users ORDER BY 1") == [
        (chat, settings.encode().hex().upper())
        for chat, _, settings in [*V1_ROWS["users"], *V4_USERS]
    ]
    assert after["users"] == before["users"]
    for table in set(V4_TABLES) - {"addresses", "pinned", "deliveries"}:
        assert after[table] == before[table], table
    assert query(db_path, "SELECT seq FROM sqlite_sequence WHERE name = 'addresses'") == [(4,)]
    assert not tables(db_path) & {"addresses_old", "pinned_old"}
    check_v5_integrity(db_path)

    assert backups(db_path) == ["svitlo.db.v4.bak"]
    backup = db_path.with_name("svitlo.db.v4.bak")
    assert user_version(backup) == 4
    assert v4_rows(backup) == before


async def test_v5_is_read_through_the_repo(db_path: Path) -> None:
    make_v4_db(db_path)
    async with Database(db_path) as db:
        repo = Repo(db)
        [address] = await repo.addresses_of(4)
        assert (address.id, address.position, address.name) == (3, 1, None)
        assert (address.notify, address.pin, address.group_key) == (True, True, "53.1")
        assert (await repo.get_address(3, 2)).pin is False  # copied from "pinned": false
        assert await repo.get_address(3, 3) is None  # chat 4's address is not chat 3's
        assert await repo.get_pin(3) == PinRecord(3, 4, 400, DAY, "h4", "", "schedule", "ru")
        assert (await repo.get_pin(1)).lang == "uk"
        recipients = await repo.recipients()
        assert [(r.address.chat_id, r.address.id, r.siblings) for r in recipients] == [
            (1, 1, 1),
            (3, 2, 1),
            (4, 3, 1),
            (5, 4, 1),
        ]
        assert recipients[1].settings == UserSettings(language="uk")  # "pinned" is ignored
        assert recipients[2].settings == UserSettings()  # malformed JSON: the defaults
        assert not any(r.tagged for r in recipients)


@pytest.mark.usefixtures("at_v5")
async def test_failing_v5_step_keeps_v4_and_its_data(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_v4_db(db_path)
    before = v4_rows(db_path)
    v4_addresses = table_info(db_path, "addresses")
    v4_pinned = pinned_columns(db_path)
    with monkeypatch.context() as m:
        # Tables are renamed, made and filled before the bad statement, so all is undone.
        m.setitem(MIGRATIONS, 5, MIGRATIONS[5] + "\nTHIS IS NOT SQL;")
        with pytest.raises(sqlite3.OperationalError):
            async with Database(db_path):
                pass
    assert user_version(db_path) == 4
    assert v4_rows(db_path) == before
    assert not tables(db_path) & {"addresses_old", "pinned_old"}
    assert table_info(db_path, "addresses") == v4_addresses
    assert pinned_columns(db_path) == v4_pinned == [*V3_PINNED_COLUMNS, "lang"]
    assert [r[1] for r in query(db_path, "PRAGMA index_list(addresses)")] == ["addresses_group_key"]
    backup = db_path.with_name("svitlo.db.v4.bak")
    copy = backup.read_bytes()

    async with Database(db_path) as db:  # the next start applies the step
        assert await db.user_version() == 5
    assert v4_rows(db_path)["addresses"] == V5_ADDRESSES
    check_v5_integrity(db_path)
    assert backups(db_path) == ["svitlo.db.v4.bak"]
    assert backup.read_bytes() == copy  # the backup from before the failed try is kept


def test_address_key_prefixes_match_the_v5_rewrite() -> None:
    assert re.findall(r"event_key LIKE '([^'%]+)%'", MIGRATIONS[5]) == list(ADDRESS_KEY_PREFIXES)
    assert address_key("digest:4:2026-10-13:07:00", 3) == "digest:4:2026-10-13:07:00:a3"


def test_sqlite_is_new_enough() -> None:
    # 3.39: HAVING without GROUP BY (Repo.add_address); 3.38 json; 3.35 RETURNING.
    assert sqlite3.sqlite_version_info >= (3, 39)


def rollback_to_v4(path: Path) -> None:
    with closing(sqlite3.connect(path, isolation_level=None)) as raw:
        raw.executescript(ROLLBACK_TO_V4)


async def upgrade_again(path: Path) -> None:
    """Re-open the rolled-back file, as the next deploy of v6 would."""
    backup = path.with_name("svitlo.db.v4.bak")
    shutil.move(backup, path.with_name("pre-plan6.bak.old"))
    async with Database(path) as db:
        assert await db.user_version() == 5
    check_v5_integrity(path)


@pytest.mark.usefixtures("at_v5")
async def test_v5_rolls_back_to_v4_losslessly_with_one_address_per_chat(db_path: Path) -> None:
    make_v4_db(db_path)
    before = v4_rows(db_path)
    async with Database(db_path):
        pass
    assert query(db_path, ROLLBACK_PRECHECK) == [(0, 0, 0)]

    rollback_to_v4(db_path)

    assert user_version(db_path) == 4
    assert v4_rows(db_path) == before
    assert not tables(db_path) & {"addresses_v5", "pinned_v5"}
    assert [r[1] for r in query(db_path, "PRAGMA index_list(addresses)")] == ["addresses_group_key"]
    await upgrade_again(db_path)
    assert v4_rows(db_path)["addresses"] == V5_ADDRESSES


@pytest.mark.usefixtures("at_v5")
async def test_v5_rollback_keeps_only_the_primary_address(db_path: Path) -> None:
    make_v4_db(db_path)
    before = v4_rows(db_path)
    async with Database(db_path) as db:
        repo = Repo(db)
        work = await repo.add_address(1, WORK, name="Работа")
        assert work is not None and work.id == 5
        assert await repo.save_pin(PinRecord(5, 1, 500, DAY, "h5"))
        await repo.mark_delivered(address_key("today:12.1:2026-10-13:xyz", 5), 1, NOW)
        assert await repo.set_address_notify(3, 2, False)  # chat 3: muted
        assert await repo.set_address_pin(3, 2, True)  # chat 3: pin back on
        assert await repo.set_address_pin(4, 3, False)  # chat 4: pin off
    assert query(db_path, ROLLBACK_PRECHECK) == [(1, 1, 1)]

    rollback_to_v4(db_path)

    after = v4_rows(db_path)
    assert after["addresses"] == before["addresses"]  # each chat's primary only
    assert after["pinned"] == before["pinned"]
    assert after["deliveries"] == before["deliveries"]  # ':a5' is gone, the rest restored
    settings = dict(query(db_path, "SELECT chat_id, settings_json FROM users"))
    assert settings[4] == '{"pinned": false}'  # malformed JSON: replaced
    assert json.loads(settings[3]) == {"language": "uk"}
    assert settings[5] == V4_USERS[2][2]  # pin on, as before: untouched
    await upgrade_again(db_path)


@pytest.mark.usefixtures("at_v5")
async def test_v5_rollback_keeps_the_chosen_primary(db_path: Path) -> None:
    make_v4_db(db_path)
    async with Database(db_path) as db:
        repo = Repo(db)
        work = await repo.add_address(1, WORK, name="Работа")
        assert work is not None
        assert await repo.save_pin(PinRecord(work.id, 1, 500, DAY, "h5", lang="uk"))
        await repo.mark_delivered(address_key("today:12.1:2026-10-13:xyz", work.id), 1, NOW)
        assert await repo.make_primary(1, work.id)

    rollback_to_v4(db_path)

    rows = v4_rows(db_path)
    assert rows["addresses"][0] == (1, "вул. Спортивна", "7", 12, "12.1", "left", NOW.isoformat())
    assert rows["pinned"][0] == (1, 500, "2026-10-13", "h5", "", "schedule", "uk")
    chat1 = sorted(key for key, chat, _ in rows["deliveries"] if chat == 1)
    assert chat1 == ["today:12.1:2026-10-13:xyz"]  # the old primary's marks went with it
    await upgrade_again(db_path)


HISTORY_TABLES = ("schedule_versions", "history_events")
V5_LIVE_VERSION = ("yasno", "53.1", "2026-10-16", APPLIES, ON_SLOTS, "hx", LATER, LATER, "live")
V5_EVENT = ("bot_start", LATER, "2026-10-14", LATER, "bot", None, None, "{}", None)


def every_table(path: Path) -> dict[str, list[tuple]]:
    return {table: query(path, f"SELECT * FROM {table} ORDER BY 1, 2") for table in tables(path)}


def history(path: Path) -> dict[str, list[tuple]]:
    return {table: query(path, f"SELECT * FROM {table} ORDER BY id") for table in HISTORY_TABLES}


@pytest.mark.usefixtures("at_v5")
async def test_a_v4_restore_takes_over_the_history_recorded_at_v5(
    db_path: Path, tmp_path: Path
) -> None:
    make_v4_db(db_path)
    async with Database(db_path) as db:  # the v6 deploy, which then records history
        assert await db.user_version() == 5
        await db.conn.execute(
            f"INSERT INTO schedule_versions ({HISTORY_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            V5_LIVE_VERSION,
        )
        await db.conn.execute(
            "INSERT INTO history_events (kind, at, day, seen_at, source, scope, ref, payload, "
            "dedupe_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            V5_EVENT,
        )
        await db.conn.commit()
    backup = db_path.with_name("svitlo.db.v4.bak")
    v4 = every_table(backup)

    # Path 2, steps 2-3: the v5 files go aside, and the backup takes the DB's place.
    post = tmp_path / "post-plan6"
    post.mkdir()
    for name in ("svitlo.db", "svitlo.db-wal", "svitlo.db-shm"):
        if (db_path.parent / name).exists():
            shutil.move(db_path.parent / name, post / name)
    v5_copy = post / "svitlo.db"
    shutil.move(backup, db_path)

    with closing(sqlite3.connect(db_path, isolation_level=None)) as raw:
        raw.executescript(CARRY_HISTORY_OVER.format(path=v5_copy))

    assert user_version(db_path) == 4
    carried = history(db_path)
    assert carried == history(v5_copy)
    assert [row[1:] for row in carried["schedule_versions"][len(v4["schedule_versions"]) :]] == [
        V5_LIVE_VERSION
    ]
    assert [row[1:] for row in carried["history_events"][len(v4["history_events"]) :]] == [V5_EVENT]
    restored = every_table(db_path)
    for table in HISTORY_TABLES:
        assert restored.pop(table)[: len(v4[table])] == v4.pop(table)
    assert restored == v4  # every other table is the backup's
    assert query(db_path, "PRAGMA integrity_check") == [("ok",)]

    async with Database(db_path) as db:  # the next v6 deploy upgrades it again
        assert await db.user_version() == 5
    check_v5_integrity(db_path)
    assert history(db_path) == carried
    assert backups(db_path) == ["svitlo.db.v4.bak"]  # a fresh one, of the restored file
    assert user_version(backup) == 4
    assert history(backup) == carried


# --- schema v6: DTEK house status per address -------------------------------------

DTEK_STATUS_COLUMNS = [  # (name, type, notnull, default, pk position)
    ("address_id", "INTEGER", 0, None, 1),
    ("match", "TEXT", 1, None, 0),
    ("phase", "TEXT", 1, "'none'", 0),
    ("outage_class", "TEXT", 0, None, 0),
    ("outage_type", "TEXT", 0, None, 0),
    ("sub_type_raw", "TEXT", 0, None, 0),
    ("start", "TEXT", 0, None, 0),
    ("end_est", "TEXT", 0, None, 0),
    ("groups", "TEXT", 0, None, 0),
    ("first_seen", "TEXT", 0, None, 0),
    ("last_seen", "TEXT", 0, None, 0),
    ("vanished_at", "TEXT", 0, None, 0),
    ("stamp", "TEXT", 0, None, 0),
    ("missing_refreshes", "INTEGER", 1, "0", 0),
    ("checked_at", "TEXT", 0, None, 0),
    ("dtek_updated_at", "TEXT", 0, None, 0),
    ("updated_at", "TEXT", 1, None, 0),
]
DTEK_RECORD = DtekRecord(NOW, NOW.replace(hour=16), "2", OutageClass.ACCIDENT)
# A second address of chat 1 that a v5 file can hold: named, muted, with a pin.
V5_WORK = (5, 1, 2, "Работа", "вул. Спортивна", "7", 12, "12.1", "left", STAMP, 0, 1)
V5_WORK_PIN = (5, 500, "2026-10-13", "h5", "", "schedule", "uk")
# The in-place rollback that build.md documents: a v6 database back to v5, for v8
# code (c09748a). V6 only added dtek_status, which nothing references.
ROLLBACK_TO_V5 = """
BEGIN IMMEDIATE;
DROP TABLE dtek_status;
PRAGMA user_version = 5;
COMMIT;
"""


def make_v5_db(path: Path) -> None:
    """A schema v5 file as v8 left it, built with stdlib sqlite3: the v4 rows moved
    by V5, a second address with a pin, and history recorded at v5."""
    make_v4_db(path)
    with closing(sqlite3.connect(path)) as raw:
        raw.executescript(MIGRATIONS[5])
        raw.execute("INSERT INTO addresses VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", V5_WORK)
        raw.execute("INSERT INTO pinned VALUES (?, ?, ?, ?, ?, ?, ?)", V5_WORK_PIN)
        raw.execute(
            f"INSERT INTO schedule_versions ({HISTORY_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            V5_LIVE_VERSION,
        )
        raw.execute(
            "INSERT INTO history_events (kind, at, day, seen_at, source, scope, ref, payload, "
            "dedupe_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            V5_EVENT,
        )
        raw.execute("PRAGMA user_version = 5")
        raw.commit()


def schema(path: Path) -> list[tuple]:
    """Every table, index and its SQL, without the page numbers."""
    return query(path, "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY 1, 2")


async def test_fresh_database_has_the_dtek_status_table(db_path: Path) -> None:
    async with Database(db_path):
        pass
    assert [tuple(c[1:]) for c in table_info(db_path, "dtek_status")] == DTEK_STATUS_COLUMNS
    # (table, from, to, on delete): an address takes its status with it
    assert [
        (r[2], r[3], r[4], r[6]) for r in query(db_path, "PRAGMA foreign_key_list(dtek_status)")
    ] == [("addresses", "address_id", "id", "CASCADE")]
    # No street or house label, no chat: the row is the address id and DTEK's state.
    names = [c[0] for c in DTEK_STATUS_COLUMNS]
    assert not [n for n in names if any(w in n for w in ("label", "street", "house", "chat"))]
    assert not [n for n in names if any(w in n for w in ("text", "user", "name"))]


async def test_dtek_status_match_and_phase_take_only_known_values(db_path: Path) -> None:
    async with Database(db_path) as db:
        await Repo(db).add_user(1, NOW)
        await Repo(db).add_address(1, WORK)
    insert = "INSERT OR REPLACE INTO dtek_status (address_id, match, phase, updated_at) VALUES "
    with closing(sqlite3.connect(db_path)) as raw:
        for match in ("ok", "no_street", "no_house", "ambiguous", "not_watched"):
            for phase in ("none", "open", "expired_unclear", "closed"):
                raw.execute(f"{insert}(1, ?, ?, ?)", (match, phase, STAMP))
        for match, phase in (("unknown", "none"), ("ok", "gone"), ("OK", "none"), (None, "none")):
            with pytest.raises(sqlite3.IntegrityError):
                raw.execute(f"{insert}(1, ?, ?, ?)", (match, phase, STAMP))
        raw.execute("DELETE FROM dtek_status")
        raw.execute(
            "INSERT INTO dtek_status (address_id, match, updated_at) VALUES (1, 'ok', ?)", (STAMP,)
        )
        assert raw.execute("SELECT phase, missing_refreshes FROM dtek_status").fetchall() == [
            ("none", 0)
        ]


async def test_v5_database_upgrades_to_v6_with_every_row_kept(db_path: Path) -> None:
    make_v5_db(db_path)
    before = every_table(db_path)
    v5 = schema(db_path)
    assert len(before["addresses"]) == len(V5_ADDRESSES) + 1
    assert before["history_events"] and before["schedule_versions"]

    async with Database(db_path) as db:
        assert await db.user_version() == 6

    after = every_table(db_path)
    assert after.pop("dtek_status") == []
    assert after == before  # every v5 row kept, history included
    added = [row for row in schema(db_path) if row not in v5]
    assert [row[:3] for row in added] == [("table", "dtek_status", "dtek_status")]
    check_v5_integrity(db_path)
    assert backups(db_path) == ["svitlo.db.v5.bak"]
    backup = db_path.with_name("svitlo.db.v5.bak")
    assert user_version(backup) == 5
    assert every_table(backup) == before


async def test_failing_v6_step_keeps_v5_and_its_data(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_v5_db(db_path)
    before = every_table(db_path)
    v5 = schema(db_path)
    with monkeypatch.context() as m:
        # The table is made before the bad statement, so it must be undone.
        m.setitem(MIGRATIONS, 6, MIGRATIONS[6] + "\nTHIS IS NOT SQL;")
        with pytest.raises(sqlite3.OperationalError):
            async with Database(db_path):
                pass
    assert user_version(db_path) == 5
    assert every_table(db_path) == before
    assert schema(db_path) == v5
    backup = db_path.with_name("svitlo.db.v5.bak")
    copy = backup.read_bytes()

    async with Database(db_path) as db:  # the next start applies the step
        assert await db.user_version() == 6
    assert "dtek_status" in tables(db_path)
    assert backups(db_path) == ["svitlo.db.v5.bak"]
    assert backup.read_bytes() == copy  # the backup from before the failed try is kept


async def test_v6_rolls_back_to_v5_losing_only_the_dtek_status(
    db_path: Path, tmp_path: Path
) -> None:
    make_v5_db(db_path)
    before = every_table(db_path)
    reference = tmp_path / "reference" / "svitlo.db"  # a new file at v5, as v8 makes it
    with pytest.MonkeyPatch.context() as m:
        m.setattr(db_module, "SCHEMA_VERSION", 5)
        async with Database(reference):
            pass
    async with Database(db_path) as db:
        repo = Repo(db)
        open_status = DtekStatus(
            1, DtekMatch.OK, NOW, HouseState(Phase.OPEN, DTEK_RECORD, ("57.1",), NOW, NOW)
        )
        saved = [open_status, DtekStatus(5, DtekMatch.NO_STREET, NOW)]
        assert await repo.save_dtek_statuses(saved) == 2
    assert len(query(db_path, "SELECT * FROM dtek_status")) == 2

    with closing(sqlite3.connect(db_path, isolation_level=None)) as raw:
        raw.executescript(ROLLBACK_TO_V5)

    assert user_version(db_path) == 5
    assert every_table(db_path) == before  # only the DTEK state is gone
    assert schema(db_path) == schema(reference)  # an intact v5 schema
    check_v5_integrity(db_path)

    # Running it again on the v5 file fails inside its own transaction: nothing changes.
    with (
        closing(sqlite3.connect(db_path, isolation_level=None)) as raw,
        pytest.raises(sqlite3.OperationalError, match="no such table"),
    ):
        raw.executescript(ROLLBACK_TO_V5)
    assert user_version(db_path) == 5
    assert every_table(db_path) == before

    # The next v9 deploy, with the old backup moved aside, upgrades it again.
    shutil.move(db_path.with_name("svitlo.db.v5.bak"), tmp_path / "pre-plan9.bak.old")
    async with Database(db_path) as db:
        assert await db.user_version() == 6
        assert await Repo(db).all_dtek_statuses() == {}
    assert backups(db_path) == ["svitlo.db.v5.bak"]
    check_v5_integrity(db_path)


async def test_upgrade_backs_up_a_non_empty_database_first(db_path: Path) -> None:
    make_v1_db(db_path)
    async with Database(db_path):
        pass
    assert backups(db_path) == ["svitlo.db.v1.bak"]
    backup = db_path.with_name("svitlo.db.v1.bak")
    assert user_version(backup) == 1
    assert table_rows(backup) == V1_ROWS


async def test_upgrade_keeps_an_existing_backup(db_path: Path) -> None:
    make_v1_db(db_path)
    backup = db_path.with_name("svitlo.db.v1.bak")
    backup.write_bytes(b"an earlier backup")
    async with Database(db_path) as db:
        assert await db.user_version() == SCHEMA_VERSION
    assert backup.read_bytes() == b"an earlier backup"


async def test_failing_step_keeps_version_and_data(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_v1_db(db_path)
    with monkeypatch.context() as m:
        # The step's own statements succeed before the bad one, so they must be undone.
        m.setitem(MIGRATIONS, 2, MIGRATIONS[2] + "\nTHIS IS NOT SQL;")
        with pytest.raises(sqlite3.OperationalError):
            async with Database(db_path):
                pass
    assert user_version(db_path) == 1
    assert table_rows(db_path) == V1_ROWS
    assert "planned_days" not in tables(db_path)
    assert [c[1] for c in table_info(db_path, "pinned")] == [
        "chat_id",
        "message_id",
        "day",
        "content_hash",
    ]
    async with Database(db_path) as db:  # the next start runs the step again
        assert await db.user_version() == SCHEMA_VERSION


async def test_failed_step_leaves_no_open_transaction(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with Database(db_path) as db:
        await db.conn.execute("PRAGMA user_version = 1")
        with monkeypatch.context() as m:
            m.setitem(MIGRATIONS, 2, "CREATE TABLE scratch (x);\nTHIS IS NOT SQL;")
            with pytest.raises(sqlite3.OperationalError):
                await db.migrate()
        assert not db.conn.in_transaction  # rolled back, not left for the next write
        assert await db.user_version() == 1
        await Repo(db).add_user(1, NOW)
    assert "scratch" not in tables(db_path)
    assert query(db_path, "SELECT chat_id FROM users") == [(1,)]


async def test_each_step_commits_on_its_own(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as m:
        m.setitem(MIGRATIONS, 2, "THIS IS NOT SQL;")
        with pytest.raises(sqlite3.OperationalError):
            async with Database(db_path):
                pass
    assert user_version(db_path) == 1  # step 1 stays applied
    assert tables(db_path) >= set(V1_ROWS)
    async with Database(db_path) as db:
        assert await db.user_version() == SCHEMA_VERSION


async def test_foreign_key_violation_aborts_the_step(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_v1_db(db_path)
    # Deferred, so only the check before COMMIT can notice the missing user 99.
    orphan = (
        "PRAGMA defer_foreign_keys = ON;\nINSERT INTO pinned VALUES (99, 7, '2026-10-13', 'x');"
    )
    with monkeypatch.context() as m:
        m.setitem(MIGRATIONS, 2, orphan)
        with pytest.raises(RuntimeError, match="foreign key"):
            async with Database(db_path):
                pass
    assert user_version(db_path) == 1
    assert table_rows(db_path) == V1_ROWS


async def test_reopening_runs_no_step(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with Database(db_path) as db:
        await Repo(db).add_user(1, NOW)
    with monkeypatch.context() as m:
        for version in MIGRATIONS:
            m.setitem(MIGRATIONS, version, "THIS IS NOT SQL;")
        async with Database(db_path) as db:
            await db.migrate()
            assert await db.user_version() == SCHEMA_VERSION
            assert await Repo(db).get_settings(1) == {}
    assert backups(db_path) == []


async def test_newer_schema_version_refused(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db_path)) as raw:
        raw.execute("PRAGMA user_version = 99")
    with pytest.raises(RuntimeError, match="99"):
        async with Database(db_path):
            pass


async def test_an_interrupted_backup_is_made_again(db_path: Path) -> None:
    make_v1_db(db_path)
    part = db_path.with_name("svitlo.db.v1.bak.part")  # left by a killed VACUUM INTO
    part.write_bytes(b"half a copy")
    part.with_name(f"{part.name}-journal").write_bytes(b"its journal")

    async with Database(db_path) as db:
        assert await db.user_version() == SCHEMA_VERSION

    backup = db_path.with_name("svitlo.db.v1.bak")
    assert user_version(backup) == 1
    assert table_rows(backup) == V1_ROWS
    assert [p.name for p in db_path.parent.iterdir() if ".part" in p.name] == []
