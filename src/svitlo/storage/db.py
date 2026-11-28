"""SQLite connection (aiosqlite) and stepwise schema migrations tracked by ``user_version``."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from types import TracebackType
from typing import Self

import aiosqlite

log = logging.getLogger(__name__)

SCHEMA_VERSION = 6

# MIGRATIONS[n] takes the schema from version n - 1 to n. `Database.migrate` wraps each
# step in its own transaction and sets user_version, so a script has no BEGIN, COMMIT or
# PRAGMA. A shipped step is frozen: never edit it, add the next one instead.
# Datetimes are stored as ISO-8601 strings with offset, dates as ISO dates.
_V1 = """
CREATE TABLE IF NOT EXISTS users (
    chat_id       INTEGER PRIMARY KEY,
    created_at    TEXT NOT NULL,
    settings_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS addresses (
    chat_id              INTEGER PRIMARY KEY REFERENCES users(chat_id) ON DELETE CASCADE,
    street_label         TEXT NOT NULL,
    house_label          TEXT NOT NULL,
    yasno_street_id_hint INTEGER,
    group_key            TEXT NOT NULL,
    bank                 TEXT CHECK (bank IS NULL OR bank IN ('left', 'right')),
    resolved_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS addresses_group_key ON addresses(group_key);
CREATE TABLE IF NOT EXISTS schedule_days (
    group_key  TEXT NOT NULL,
    day        TEXT NOT NULL,
    status     TEXT NOT NULL,
    slots      TEXT NOT NULL,
    hash       TEXT NOT NULL,
    source     TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (group_key, day)
);
CREATE TABLE IF NOT EXISTS source_state (
    source               TEXT PRIMARY KEY,
    etag                 TEXT,
    last_ok_at           TEXT,
    last_attempt_at      TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error           TEXT,
    stale_alert_sent     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS emergency_state (
    scope      TEXT PRIMARY KEY,
    active     INTEGER NOT NULL,
    kind       TEXT,
    started_at TEXT,
    ended_at   TEXT,
    evidence   TEXT
);
CREATE TABLE IF NOT EXISTS tg_feed (
    channel      TEXT PRIMARY KEY,
    last_post_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pinned (
    chat_id      INTEGER PRIMARY KEY REFERENCES users(chat_id) ON DELETE CASCADE,
    message_id   INTEGER NOT NULL,
    day          TEXT NOT NULL,
    content_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    event_key TEXT NOT NULL,
    chat_id   INTEGER NOT NULL,
    sent_at   TEXT NOT NULL,
    PRIMARY KEY (event_key, chat_id)
);
"""

# planned_days keeps the last planned slots of a group's day, which stay readable while
# the live day is an emergency; pinned remembers the heading and kind of what it pins.
_V2 = """
CREATE TABLE planned_days (
    group_key   TEXT NOT NULL,
    day         TEXT NOT NULL,
    slots       TEXT NOT NULL,
    hash        TEXT NOT NULL,
    source      TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    PRIMARY KEY (group_key, day)
);
ALTER TABLE pinned ADD COLUMN heading TEXT NOT NULL DEFAULT '';
ALTER TABLE pinned ADD COLUMN kind TEXT NOT NULL DEFAULT 'schedule';
"""

# History for analytics. Both tables are append-only: rows are inserted, never updated
# or deleted. They hold no user data and no channel post text, only derived metadata.
# schedule_versions keeps every new content version of a (group_key, day, source)
# stream; history_events keeps channel posts, emergencies, source down/up and bot
# starts. The step seeds the history from what is stored ('seed', approximate times):
# the planned copies of emergency days first, then every schedule_days row.
_V3 = """
CREATE TABLE schedule_versions (
    id                INTEGER PRIMARY KEY,
    source            TEXT NOT NULL,
    group_key         TEXT NOT NULL,
    day               TEXT NOT NULL,
    status            TEXT NOT NULL,
    slots             TEXT NOT NULL,
    hash              TEXT NOT NULL,
    source_updated_at TEXT,
    seen_at           TEXT NOT NULL,
    origin            TEXT NOT NULL DEFAULT 'live' CHECK (origin IN ('live', 'seed'))
);
CREATE INDEX schedule_versions_stream ON schedule_versions(group_key, day, source, id);
CREATE TABLE history_events (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,
    at         TEXT NOT NULL,
    day        TEXT NOT NULL,
    seen_at    TEXT NOT NULL,
    source     TEXT NOT NULL,
    scope      TEXT,
    ref        TEXT,
    payload    TEXT NOT NULL DEFAULT '{}',
    dedupe_key TEXT UNIQUE
);
INSERT INTO schedule_versions (source, group_key, day, status, slots, hash, seen_at, origin)
    SELECT p.source, p.group_key, p.day, 'schedule_applies', p.slots, p.hash, p.captured_at,
           'seed'
    FROM planned_days p JOIN schedule_days s ON s.group_key = p.group_key AND s.day = p.day
    WHERE s.status = 'emergency' ORDER BY p.day, p.group_key;
INSERT INTO schedule_versions (source, group_key, day, status, slots, hash, seen_at, origin)
    SELECT source, group_key, day, status, slots, hash, fetched_at, 'seed'
    FROM schedule_days ORDER BY day, group_key;
"""

# pinned.lang is the language a pin's stored heading was rendered in; every pin before
# this step was rendered in Russian. A shipped step is frozen.
_V4 = "\nALTER TABLE pinned ADD COLUMN lang TEXT NOT NULL DEFAULT 'ru';\n"

# Several addresses per chat. Each address has its own id, an order, a name, its
# notifications switch and its pin switch, and at most one pinned row; chat_id of a pin
# comes from its address. The old one-per-chat tables are rebuilt: renamed aside, created,
# copied, dropped. Every other setting stays per user in users.settings_json.
# - name NULL is the default name, which the bot renders in the reader's language; it is
#   never UI text in storage.
# - position is only an order (the primary is the lowest, then the lowest id). It has no
#   CHECK: making an address primary writes MIN(position) - 1, so values may be <= 0.
# - pin is copied from the user's settings $.pinned: false gives 0; anything else,
#   malformed JSON included, gives 1 (as UserSettings.from_json reads it).
# - The include-list of rewritten delivery keys must equal repo.ADDRESS_KEY_PREFIXES:
#   those keys gain ':a<id>' for chats that have an address. em:kyiv, acc, announce and
#   stale keys stay per chat (the admin chat is a user too, hence an include-list).
# - The index trap: an index follows its table through RENAME, so the index is dropped
#   first and recreated at the end with a plain CREATE INDEX (never IF NOT EXISTS);
#   otherwise it would leave with addresses_old and the new table would have none.
# - AUTOINCREMENT is required: ids are never reused, so stale ':a<id>' marks, buttons and
#   FSM targets never hit a newer address.
# - The history tables and users are left alone; pinned.lang is carried over.
# - Needs SQLite 3.39+ (HAVING without GROUP BY in Repo.add_address), 3.38+ (json) and
#   3.35+ (RETURNING). A shipped step is frozen.
_V5 = """
DROP INDEX IF EXISTS addresses_group_key;
ALTER TABLE addresses RENAME TO addresses_old;
ALTER TABLE pinned RENAME TO pinned_old;
CREATE TABLE addresses (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id              INTEGER NOT NULL REFERENCES users(chat_id) ON DELETE CASCADE,
    position             INTEGER NOT NULL,
    name                 TEXT CHECK (name IS NULL OR name <> ''),
    street_label         TEXT NOT NULL,
    house_label          TEXT NOT NULL,
    yasno_street_id_hint INTEGER,
    group_key            TEXT NOT NULL,
    bank                 TEXT CHECK (bank IS NULL OR bank IN ('left', 'right')),
    resolved_at          TEXT NOT NULL,
    notify               INTEGER NOT NULL DEFAULT 1 CHECK (notify IN (0, 1)),
    pin                  INTEGER NOT NULL DEFAULT 1 CHECK (pin IN (0, 1)),
    UNIQUE (chat_id, position)
);
CREATE TABLE pinned (
    address_id   INTEGER PRIMARY KEY REFERENCES addresses(id) ON DELETE CASCADE,
    message_id   INTEGER NOT NULL,
    day          TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    heading      TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL DEFAULT 'schedule',
    lang         TEXT NOT NULL DEFAULT 'ru'
);
INSERT INTO addresses (chat_id, position, name, street_label, house_label,
                       yasno_street_id_hint, group_key, bank, resolved_at, notify, pin)
    SELECT a.chat_id, 1, NULL, a.street_label, a.house_label, a.yasno_street_id_hint,
           a.group_key, a.bank, a.resolved_at, 1,
           CASE WHEN NOT json_valid(u.settings_json) THEN 1
                WHEN json_type(u.settings_json, '$.pinned') = 'false' THEN 0
                ELSE 1 END
    FROM addresses_old a LEFT JOIN users u ON u.chat_id = a.chat_id ORDER BY a.chat_id;
INSERT INTO pinned (address_id, message_id, day, content_hash, heading, kind, lang)
    SELECT a.id, p.message_id, p.day, p.content_hash, p.heading, p.kind, p.lang
    FROM pinned_old p JOIN addresses a ON a.chat_id = p.chat_id;
UPDATE deliveries
    SET event_key = event_key || ':a' || (SELECT a.id FROM addresses a WHERE a.chat_id = deliveries.chat_id)
    WHERE chat_id IN (SELECT chat_id FROM addresses)
      AND (event_key LIKE 'today:%' OR event_key LIKE 'tomorrow:%' OR event_key LIKE 'em:day:%'
           OR event_key LIKE 'em:left:%' OR event_key LIKE 'em:right:%'
           OR event_key LIKE 'remind:%' OR event_key LIKE 'digest:%' OR event_key LIKE 'group:%');
DROP TABLE pinned_old;
DROP TABLE addresses_old;
CREATE INDEX addresses_group_key ON addresses(group_key);
"""  # noqa: E501

# DTEK's per-house status of each address, as the DTEK poller last saw it; the poller is
# the only writer. One row per address: how its house matched DTEK's answer, the house's
# record state (`emergency.dtek_house.HouseState` and its `DtekRecord`, flattened: a
# record is held when `start` is set; `groups` is a JSON list), the last successful check
# and DTEK's update stamp. No street or house label is stored. Nothing references the
# table, so dropping it is a lossless rollback. A shipped step is frozen.
_V6 = """
CREATE TABLE dtek_status (
    address_id        INTEGER PRIMARY KEY REFERENCES addresses(id) ON DELETE CASCADE,
    match             TEXT NOT NULL
                      CHECK (match IN ('ok', 'no_street', 'no_house', 'ambiguous', 'not_watched')),
    phase             TEXT NOT NULL DEFAULT 'none'
                      CHECK (phase IN ('none', 'open', 'expired_unclear', 'closed')),
    outage_class      TEXT,
    outage_type       TEXT,
    sub_type_raw      TEXT,
    start             TEXT,
    end_est           TEXT,
    groups            TEXT,
    first_seen        TEXT,
    last_seen         TEXT,
    vanished_at       TEXT,
    stamp             TEXT,
    missing_refreshes INTEGER NOT NULL DEFAULT 0,
    checked_at        TEXT,
    dtek_updated_at   TEXT,
    updated_at        TEXT NOT NULL
);
"""

MIGRATIONS: dict[int, str] = {1: _V1, 2: _V2, 3: _V3, 4: _V4, 5: _V5, 6: _V6}


class Database:
    """One aiosqlite connection in WAL mode with foreign keys on.

    Use as ``async with Database(path) as db:`` or call `connect` / `close`.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def connect(self) -> None:
        if self._conn is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.path)
        try:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.execute("PRAGMA foreign_keys=ON")
            self._conn = conn
            await self.migrate()
        except BaseException:
            self._conn = None
            await conn.close()
            raise

    async def close(self) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            await conn.close()

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def user_version(self) -> int:
        async with self.conn.execute("PRAGMA user_version") as cur:
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def migrate(self) -> None:
        """Bring the schema up to `SCHEMA_VERSION`; a no-op when it is current.

        Steps run in order from the stored version, each in its own transaction, so a
        failed step leaves the previous version and its data in place. A database that
        already holds a schema is first copied to ``<db>.v<old>.bak`` (an existing copy
        is kept). Refuses a database from a newer version.
        """
        version = await self.user_version()
        if version == SCHEMA_VERSION:
            return
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"{self.path}: schema version {version} is newer than supported {SCHEMA_VERSION}"
            )
        log.info("Migrating %s from schema version %s to %s", self.path, version, SCHEMA_VERSION)
        if await self._has_schema():
            await self._backup(self.path.with_name(f"{self.path.name}.v{version}.bak"))
        for step in range(version + 1, SCHEMA_VERSION + 1):
            await self._apply(step, MIGRATIONS[step])

    async def _has_schema(self) -> bool:
        async with self.conn.execute("SELECT EXISTS (SELECT 1 FROM sqlite_master)") as cur:
            row = await cur.fetchone()
        return bool(row and row[0])

    async def _backup(self, target: Path) -> None:
        """Copy the database to `target` with VACUUM INTO, unless that file exists.

        The copy is written to ``<target>.part`` and then renamed, so `target` only ever
        holds a whole copy; what an interrupted copy left behind is deleted first.
        """
        if await asyncio.to_thread(target.exists):
            log.info("Keeping the existing backup %s", target)
            return
        part = target.with_name(f"{target.name}.part")
        for leftover in (part, part.with_name(f"{part.name}-journal")):
            await asyncio.to_thread(leftover.unlink, missing_ok=True)
        # Runs outside any transaction: SQLite refuses VACUUM inside one.
        await self.conn.execute("VACUUM INTO ?", (str(part),))
        await asyncio.to_thread(os.replace, part, target)
        log.info("Backed up %s to %s", self.path, target)

    async def _apply(self, version: int, script: str) -> None:
        """Run one step, check foreign keys and set ``user_version``, in one transaction."""
        conn = self.conn
        try:
            # executescript runs the script as is (after committing any open transaction),
            # so the step opens its own; IMMEDIATE takes the write lock up front.
            await conn.executescript("BEGIN IMMEDIATE;\n" + script)
            async with conn.execute("PRAGMA foreign_key_check") as cur:
                violations = await cur.fetchall()
            if violations:
                raise RuntimeError(
                    f"{self.path}: migration {version} leaves {len(violations)} foreign key "
                    f"violation(s), e.g. {tuple(violations[0])}"
                )
            await conn.execute(f"PRAGMA user_version = {version:d}")
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        log.info("%s is at schema version %s", self.path, version)
