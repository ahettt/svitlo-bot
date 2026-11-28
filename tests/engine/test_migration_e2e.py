"""Deploy day, end to end: a v5 (schema v4) database opened by v6 code.

Migration V5 rewrites the delivery marks of every per-address event to end in ':a<id>'.
If it missed one, the first ticks after the deploy would send the same reminder, digest
or emergency again. This test builds a v4 file the way v5 left it, with marks in the
exact pre-Plan-6 key formats, opens it through the real Database and Repo, and runs the
jobs and the notifier on it.
"""

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiogram.methods import EditMessageText, PinChatMessage, SendMessage

from svitlo.bot.pinned import PinnedManager
from svitlo.bot.prefs import due_digest
from svitlo.bot.texts import UK
from svitlo.emergency.classifier import Scope
from svitlo.emergency.state import EmergencyEvent, EventKind
from svitlo.engine.jobs import Engine
from svitlo.engine.notifier import (
    Notifier,
    ReminderKind,
    _emergency_text,
    due_reminders,
    reminder_windows,
)
from svitlo.schedule.model import from_yasno
from svitlo.storage.db import MIGRATIONS, SCHEMA_VERSION, Database
from svitlo.storage.repo import Repo
from svitlo.timeutil import KYIV

FIXTURES = Path(__file__).parent.parent / "fixtures"
# 20 min before the 09:00 outage of 57.1 in the fixture (remind_off defaults to 30), and
# 10 min after the 08:30 digest (due for 15 min).
NOW = datetime(2026, 10, 13, 8, 40, tzinfo=KYIV)
TODAY = date(2026, 10, 13)
SETTINGS = '{"language":"uk","schedule_mode":"scheduled","digest_times":["08:30"]}'
# The exact pre-Plan-6 formats: Reminder.event_key (slot 18 = 09:00), the digest key and
# emergency_day_keys.
V4_MARKS = ["remind:1:2026-10-13:18:off", "digest:1:2026-10-13:08:30", "em:day:2026-10-13:on"]
KYIV_ON = EmergencyEvent(EventKind.ON, Scope.KYIV, NOW - timedelta(minutes=5), 4700)


def make_v4_db(path: Path) -> None:
    """A schema v4 file as v5 leaves it: one uk user with a pinned message and the
    marks of a reminder, a digest and a Kyiv-wide emergency already sent today."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = NOW.isoformat()
    resolved = (NOW - timedelta(days=1)).isoformat()  # NEW_ADDRESS_GRACE is long over
    with closing(sqlite3.connect(path)) as raw:
        raw.execute("PRAGMA journal_mode=WAL")
        for version in range(1, 5):
            raw.executescript(MIGRATIONS[version])
        raw.execute("INSERT INTO users VALUES (1, ?, ?)", (stamp, SETTINGS))
        raw.execute(
            "INSERT INTO addresses VALUES (1, 'вул. Пчілки Олени', '1', 450, '57.1', "
            "'left', ?)",
            (resolved,),
        )
        raw.execute("INSERT INTO pinned VALUES (1, 100, '2026-10-13', 'h1', '', 'schedule', 'uk')")
        raw.executemany(
            "INSERT INTO deliveries VALUES (?, 1, ?)", [(key, stamp) for key in V4_MARKS]
        )
        raw.execute("PRAGMA user_version = 4")
        raw.commit()


class _Unused:
    """A source the jobs under test must never call."""

    async def planned_outages(self, etag: str | None) -> Any:
        raise AssertionError("YASNO must not be called")

    async def fetch(self, now: datetime) -> Any:
        raise AssertionError("the mirror must not be called")


async def _no_posts(before: int | None) -> list[Any]:
    return []


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "data" / "svitlo.db"
    make_v4_db(path)
    return path


async def test_the_first_ticks_after_the_migration_send_nothing_twice(db_path: Path, bot) -> None:
    async with Database(db_path) as db:
        assert await db.user_version() == SCHEMA_VERSION
        repo = Repo(db)

        # The migration kept the address, its pin and the marks, now per address.
        [address] = await repo.addresses_of(1)
        assert (address.id, address.name, address.pin) == (1, None, True)
        pin = await repo.get_pin(1)
        assert pin is not None and (pin.message_id, pin.lang) == (100, "uk")
        async with db.conn.execute("SELECT event_key FROM deliveries ORDER BY 1") as cur:
            assert [row[0] for row in await cur.fetchall()] == sorted(
                f"{key}:a1" for key in V4_MARKS
            )
        assert (db_path.parent / "svitlo.db.v4.bak").exists()

        # V5 does not touch schedule_days: the days come from YASNO as usual.
        payload = json.loads((FIXTURES / "yasno_planned_outages.json").read_text("utf-8"))
        for day in from_yasno(payload):
            await repo.upsert_schedule_day(day, NOW)

        # Sanity: the marks are what stands between these and a message.
        settings = await repo.get_user_settings(1)
        assert due_digest(settings, NOW) == (TODAY, time(8, 30))
        today = await repo.get_schedule_day("57.1", TODAY)
        tomorrow = await repo.get_schedule_day("57.1", TODAY + timedelta(days=1))
        reminders = due_reminders(today, tomorrow, NOW, reminder_windows(settings))
        assert [(r.kind, r.slot) for r in reminders] == [(ReminderKind.OFF, 18)]

        pinned = PinnedManager(bot, repo)
        notifier = Notifier(bot, repo, pinned)
        engine = Engine(
            repo=repo,
            yasno=_Unused(),
            mirror=_Unused(),
            fetch_posts=_no_posts,
            pinned=pinned,
            notifier=notifier,
            clock=lambda: NOW,
        )

        await engine.send_reminders(NOW)
        await engine.send_digests(NOW)
        await engine.refresh_pinned(NOW)
        await notifier.emergency(KYIV_ON, NOW)

        assert bot.requests_of(SendMessage) == []
        assert bot.requests_of(PinChatMessage) == []
        assert set(bot.calls) <= {EditMessageText}
        edits = bot.requests_of(EditMessageText)
        assert len(edits) <= 1
        assert all(edit.message_id == 100 for edit in edits)

        # Control: without the marks, each of them is sent exactly once.
        await db.conn.execute("DELETE FROM deliveries")
        await db.conn.commit()
        bot.requests.clear()

        await engine.send_reminders(NOW)
        await engine.send_digests(NOW)
        await notifier.emergency(KYIV_ON, NOW)

        texts = [request.text for request in bot.requests_of(SendMessage)]
        assert len(texts) == 3
        reminder, digest, emergency = texts
        assert reminder == reminders[0].text(UK)
        assert digest.startswith(UK.DIGEST_HEADING.format(time="08:30"))
        assert emergency.startswith(_emergency_text(KYIV_ON, None, UK))
