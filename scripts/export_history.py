r"""Export the bot's history tables to CSV for analysis (read-only, standard library only).

Writes ``schedule_versions.csv`` and ``history_events.csv`` from a database at schema
version 3 or later. The script never imports ``svitlo``, so any Python 3.12 runs it,
including the bot's container. It opens the database read-only (``mode=ro``) and reads
everything in one transaction, a consistent snapshot even while the bot is writing;
SQLite may leave ``-wal``/``-shm`` files next to the database. Row counts go to stderr.

Locally, on a copy taken with the bot stopped:

    uv run python scripts/export_history.py --db data/svitlo.db --out exports

On the server (scripts/ arrives with the deployed git archive and is not in the image, so
the script is piped into the container's Python):

    cd /opt/svitlo-bot && docker compose exec -T svitlo-bot \
        python - --db data/svitlo.db --out data/exports < scripts/export_history.py

then, on your own machine: ``scp -r <host>:/opt/svitlo-bot/data/exports .``

Options: ``--since``/``--until YYYY-MM-DD`` keep the rows whose ``day`` is in that range
(inclusive); ``--source yasno|mirror`` keeps one schedule stream (events are not
filtered by source); ``--wide`` adds one column per slot, s00..s47; ``--bom`` starts the
files with a UTF-8 BOM, which Excel needs to read Cyrillic.

Reading the data:
- Order by ``id`` and filter by ``day``. Stored times keep their Kyiv offset, so the
  strings do not sort by time across a DST change: compare the ``*_utc`` columns
  (``YYYY-MM-DD HH:MM:SS`` in UTC) instead.
- Rows with ``origin`` 'seed' were copied in by the schema-3 migration; their
  ``seen_at`` is the last fetch before it, not the first sighting.
- ``slot_code`` is the day's 48 half-hour slots, one letter each: Y on, N off,
  M possible outage, U unknown. ``off_ranges`` lists the N runs ('09:00-12:30 18:00-21:30').
- ``prev_id``/``prev_status`` name the previous version of the same (source, group_key,
  day) stream. ``lead_min`` is the real time in minutes from the day's 00:00 Kyiv to
  ``seen_at`` (negative: seen before the day). ``future_off_to_on``/``future_on_to_off``
  count the slots that changed that way against the previous version among the slots
  ending after ``seen_at`` (all of them when seen before the day, none after it);
  ``past_changed`` counts any change among the others.
- In history_events.csv, list values are joined with '|', and ``payload_json`` keeps the
  whole payload (bot_start stores each source's last success there, ``alerts_last_ok_at``
  and ``ukrenergo_last_ok_at`` included; they get no column).
- Kyiv air-raid alerts are the kinds ``air_alert_on``/``air_alert_off``/``air_alert_change``
  with source ``alerts``: ``provider``, ``level``, ``threats`` (joined with '|'),
  ``started_at``, and ``ended_at``, empty until the alert's off.
- Ukrenergo's evening restrictions posts are ``tg_post`` rows with source ``ukrenergo`` and
  ref ``Ukrenergo/<id>``: ``class`` is the type tag, then ``target_day``,
  ``queues_min``/``queues_max`` and ``kyiv_named``.
- DTEK's per-house status (v8; shown to users since v9) is three kinds with source
  ``dtek_house``, none of them holding a street, a house, an address or a chat:
  ``dtek_outage`` is one row per change of a tracked house's record. ``scope`` is the
  address's YASNO group and ``ref`` a keyed hash of the house (the same for every chat in
  the building, and across restarts while HISTORY_REF_KEY stays). ``phase``: open,
  changed (a new ETA or class), expired (gone near or after its ETA; it may come back),
  reopened (back with the same start), closed (DTEK closed the record, never «power
  returned»). Then ``class``, ``type``, ``start``, ``end_est`` (often a placeholder),
  ``end_prev`` (the ETA before a change or a reopening), ``groups`` (joined with '|'),
  ``plan_at_start`` (the YASNO plan at the start, not the power), ``street_houses`` and
  ``street_houses_with_record`` (that street's answer), ``dtek_updated_at`` and
  ``sub_type_raw`` (DTEK's wording, class other only). ``at`` is the poll that saw the
  change, so ``at`` - ``start`` is DTEK's registration lag. Until v9 a restart lost
  the tracker: the first sighting was an open again, which its key dropped, so a change
  or a close while the bot was down is missing; since then the tracker is restored and
  such a change is recorded at the first poll after the start. ``dtek_coverage`` is one
  row per Kyiv day: ``houses_by_group``
  (JSON), ``houses``, ``streets`` and ``unmatched`` (addresses). ``dtek_poll`` holds an
  hour's poll counters in ``payload_json`` only, except ``houses``, ``streets`` and
  ``unmatched``, which fill those columns; ``at`` is the window start and
  ``window_end`` stays in ``payload_json``.
- A text cell that starts with = + - @ is prefixed with ' so spreadsheets do not run it.
"""

import argparse
import csv
import json
import sqlite3
import sys
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing
from datetime import UTC, date, datetime, time
from itertools import groupby
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")
MIN_SCHEMA_VERSION = 3
SLOT_MINUTES = 30
SLOTS_PER_DAY = 48

SLOT_CODE = {"on": "Y", "off": "N", "possible": "M", "unknown": "U"}
"""One letter per ``svitlo.schedule.model.SlotState`` value; a test keeps them in step."""

VERSIONS_FILE = "schedule_versions.csv"
EVENTS_FILE = "history_events.csv"
VERSION_COLUMNS = (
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
)
WIDE_COLUMNS = tuple(f"s{i:02d}" for i in range(SLOTS_PER_DAY))
PAYLOAD_COLUMNS = (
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
)
EVENT_COLUMNS = (
    "id",
    "kind",
    "at",
    "at_utc",
    "seen_at",
    "day",
    "source",
    "scope",
    "ref",
    *PAYLOAD_COLUMNS,
    "payload_json",
)

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")

Slots = tuple[str, ...]


class ExportError(Exception):
    """The database cannot be exported; `main` prints the message and returns 2."""


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        versions, events = _read(args.db)
        version_rows = list(
            _version_rows(
                versions, since=args.since, until=args.until, source=args.source, wide=args.wide
            )
        )
    except ExportError as exc:
        print(f"export_history: {exc}", file=sys.stderr)
        return 2
    event_rows = list(_event_rows(events, since=args.since, until=args.until))
    columns = VERSION_COLUMNS + WIDE_COLUMNS if args.wide else VERSION_COLUMNS
    args.out.mkdir(parents=True, exist_ok=True)
    for name, cols, rows in (
        (VERSIONS_FILE, columns, version_rows),
        (EVENTS_FILE, EVENT_COLUMNS, event_rows),
    ):
        path = args.out / name
        _write_csv(path, cols, rows, bom=args.bom)
        print(f"{path}: {len(rows)} rows", file=sys.stderr)
    return 0


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="export_history.py",
        description="Export the svitlo history tables to CSV (read-only).",
    )
    parser.add_argument("--db", type=Path, required=True, help="the bot's SQLite database")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("exports"),
        help="directory for the CSV files, created if missing (default: exports)",
    )
    parser.add_argument(
        "--since", type=date.fromisoformat, metavar="YYYY-MM-DD", help="first day (inclusive)"
    )
    parser.add_argument(
        "--until", type=date.fromisoformat, metavar="YYYY-MM-DD", help="last day (inclusive)"
    )
    parser.add_argument("--source", choices=("yasno", "mirror"), help="only this schedule stream")
    parser.add_argument("--wide", action="store_true", help="add the columns s00..s47")
    parser.add_argument("--bom", action="store_true", help="write a UTF-8 BOM (for Excel)")
    return parser.parse_args(argv)


def _read(db: Path) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    """Both history tables in id order, read from one snapshot of a read-only connection."""
    if not db.is_file():
        raise ExportError(f"{db}: no such database file")
    try:
        conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)
    except sqlite3.Error as exc:
        raise ExportError(f"{db}: {exc}") from exc
    with closing(conn):
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < MIN_SCHEMA_VERSION:
                raise ExportError(
                    f"{db}: schema version {version} has no history tables "
                    f"(they arrive with version {MIN_SCHEMA_VERSION})"
                )
            versions = conn.execute("SELECT * FROM schedule_versions ORDER BY id").fetchall()
            events = conn.execute("SELECT * FROM history_events ORDER BY id").fetchall()
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            raise ExportError(f"{db}: {exc}") from exc
    return versions, events


# --- schedule_versions ------------------------------------------------------------


def _version_rows(
    rows: Iterable[sqlite3.Row],
    *,
    since: date | None,
    until: date | None,
    source: str | None,
    wide: bool,
) -> Iterator[dict[str, Any]]:
    """Rows for schedule_versions.csv; the previous version is found before filtering."""
    heads: dict[tuple[str, str, str], tuple[sqlite3.Row, Slots]] = {}
    for row in rows:
        stream = (row["source"], row["group_key"], row["day"])
        slots = _slots(row)
        prev = heads.get(stream)
        heads[stream] = (row, slots)
        if source in (None, row["source"]) and _in_range(row["day"], since, until):
            yield _version_row(row, slots, prev, wide)


def _version_row(
    row: sqlite3.Row, slots: Slots, prev: tuple[sqlite3.Row, Slots] | None, wide: bool
) -> dict[str, Any]:
    day = date.fromisoformat(row["day"])
    seen = _parse(row["seen_at"])
    codes = "".join(SLOT_CODE[s] for s in slots)
    if prev is None:
        prev_id = prev_status = off_to_on = on_to_off = past_changed = None
    else:
        prev_row, prev_slots = prev
        prev_id, prev_status = prev_row["id"], prev_row["status"]
        off_to_on, on_to_off, past_changed = _changes(prev_slots, slots, _first_future(day, seen))
    record = {
        "id": row["id"],
        "origin": row["origin"],
        "source": row["source"],
        "group_key": row["group_key"],
        "day": row["day"],
        "weekday": day.isoweekday(),
        "status": row["status"],
        "prev_id": prev_id,
        "prev_status": prev_status,
        "seen_at": row["seen_at"],
        "seen_at_utc": _utc(row["seen_at"]),
        "source_updated_at": row["source_updated_at"],
        "lead_min": _lead_min(day, seen),
        "off_slots": slots.count("off"),
        "possible_slots": slots.count("possible"),
        "unknown_slots": slots.count("unknown"),
        "off_ranges": _off_ranges(slots),
        "future_off_to_on": off_to_on,
        "future_on_to_off": on_to_off,
        "past_changed": past_changed,
        "slot_code": codes,
    }
    if wide:
        record.update(zip(WIDE_COLUMNS, codes, strict=True))
    return record


def _slots(row: sqlite3.Row) -> Slots:
    """The stored comma-separated slot states, checked against SLOT_CODE."""
    slots = tuple(row["slots"].split(","))
    if len(slots) != SLOTS_PER_DAY or not set(slots) <= SLOT_CODE.keys():
        raise ExportError(
            f"schedule_versions id {row['id']}: unexpected slots {row['slots'][:80]!r} "
            "(a new slot state needs SLOT_CODE updated)"
        )
    return slots


def _first_future(day: date, seen: datetime) -> int:
    """Index of the first slot that ends after `seen` on `day`'s wall clock."""
    local = seen.astimezone(KYIV)
    if local.date() < day:
        return 0
    if local.date() > day:
        return SLOTS_PER_DAY
    return (local.hour * 60 + local.minute) // SLOT_MINUTES


def _changes(prev: Slots, slots: Slots, first_future: int) -> tuple[int, int, int]:
    """Future OFF→ON and ON→OFF slots, and changed past slots, from `prev` to `slots`."""
    future = range(first_future, SLOTS_PER_DAY)
    off_to_on = sum(prev[i] == "off" and slots[i] == "on" for i in future)
    on_to_off = sum(prev[i] == "on" and slots[i] == "off" for i in future)
    past_changed = sum(prev[i] != slots[i] for i in range(first_future))
    return off_to_on, on_to_off, past_changed


def _lead_min(day: date, seen: datetime) -> int:
    """Whole minutes from 00:00 Kyiv on `day` to `seen`, in real (UTC) time."""
    midnight = datetime.combine(day, time(), tzinfo=KYIV)
    return int((seen.astimezone(UTC) - midnight.astimezone(UTC)).total_seconds() // 60)


def _off_ranges(slots: Slots) -> str:
    ranges = []
    start = 0
    for state, run in groupby(slots):
        end = start + len(list(run))
        if state == "off":
            ranges.append(f"{_clock(start)}-{_clock(end)}")
        start = end
    return " ".join(ranges)


def _clock(slot: int) -> str:
    hour, minute = divmod(slot * SLOT_MINUTES, 60)
    return f"{hour:02d}:{minute:02d}"


# --- history_events ---------------------------------------------------------------


def _event_rows(
    rows: Iterable[sqlite3.Row], *, since: date | None, until: date | None
) -> Iterator[dict[str, Any]]:
    for row in rows:
        if not _in_range(row["day"], since, until):
            continue
        payload = _payload(row["payload"])
        yield {
            "id": row["id"],
            "kind": row["kind"],
            "at": row["at"],
            "at_utc": _utc(row["at"]),
            "seen_at": row["seen_at"],
            "day": row["day"],
            "source": row["source"],
            "scope": row["scope"],
            "ref": row["ref"],
            **{key: _flat(payload.get(key)) for key in PAYLOAD_COLUMNS},
            "payload_json": row["payload"],
        }


def _payload(text: str) -> Mapping[str, Any]:
    try:
        payload = json.loads(text)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _flat(value: Any) -> Any:
    if isinstance(value, list):
        return "|".join(str(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return value


# --- common -----------------------------------------------------------------------


def _in_range(day: str, since: date | None, until: date | None) -> bool:
    on = date.fromisoformat(day)
    return (since is None or on >= since) and (until is None or on <= until)


def _parse(text: str) -> datetime:
    """A stored ISO datetime; one without an offset is taken as Kyiv time."""
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=KYIV)


def _utc(text: str | None) -> str | None:
    if text is None:
        return None
    return _parse(text).astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _cell(value: Any) -> Any:
    """A CSV cell: '' for None, true/false for booleans, formula-like text defused."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
    return value


def _write_csv(
    path: Path, columns: Sequence[str], rows: Iterable[Mapping[str, Any]], *, bom: bool
) -> None:
    with path.open("w", encoding="utf-8-sig" if bom else "utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: _cell(value) for key, value in row.items()})


if __name__ == "__main__":
    raise SystemExit(main())
