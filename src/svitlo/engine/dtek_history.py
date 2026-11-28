"""History rows of the DTEK per-house poll (v8): the source name, the payload
allowlists of the three kinds and the builders of the outage and coverage rows.
Pure: no I/O, no clock.

Every row has source ``dtek_house``. Rows carry no street or house label, no address id
and no chat id: ``dtek_outage`` rows name a house only by a keyed ref and scope it by the
address's YASNO group, the other two kinds have neither. Payloads hold exactly the keys
below; a key that does not apply is None.

``dtek_outage`` (`OUTAGE_KEYS`, `outage_event`), one row per transition of a tracked
house's record. The ref is `house_ref`: a keyed hash (``HISTORY_REF_KEY``) of the house's
identity, the same for every chat in the building and across restarts, which no export can
link to an address. ``at`` is the poll that saw the change, so ``at`` - ``start`` is how
late DTEK registered the record. Keys dedupe:
``dtek:{ref}:{start}:{phase}`` for open and closed, plus ``:{end_est}`` for expired and
reopened, and ``:{end_est}:{class}`` for changed (a class change with the same ETA counts).
Since v9 the tracker is restored from ``dtek_status`` after a restart, so a record
still open is not opened again, and an ETA change or a close that happened while the bot
was down is recorded when the first poll sees it (``at`` is that poll). Without the key
the refs change on every restart.
- ``phase``: open | changed | expired | reopened | closed. Closed means that DTEK closed
  the record, never that power returned; expired means it vanished near or after its
  ETA and may come back.
- ``class``: accident | planned | emergency_city | stabilization | other; ``type``: DTEK's
  "1" (planned works), "2" (an accident or another reason) or None.
- ``start``, ``end_est``, ``end_prev``: the record's start, its estimated end (often a
  placeholder) and the ETA before a change or a reopening, ISO with the Kyiv offset.
- ``groups``: the group keys DTEK lists for the house, sorted; ``plan_at_start``: the
  planned slot state of the scope group at ``start`` (`plan_at`: on, off, possible,
  unknown, emergency on a YASNO emergency day, or None without a version). The plan,
  never the power.
- ``street_houses``, ``street_houses_with_record``: the houses of that street's answer,
  and how many had a record.
- ``dtek_updated_at``: DTEK's ``updateTimestamp`` of the answer, ISO.
- ``sub_type_raw``: DTEK's own wording, only for class other, at most 80 characters.

``dtek_coverage`` (`COVERAGE_KEYS`, `coverage_event`), one row per Kyiv day, from the
day's first round without a failure: ``houses_by_group`` (tracked houses per YASNO group),
``houses``, ``streets`` and ``unmatched`` (addresses left out). Scope and ref are None.

``dtek_poll`` (`POLL_KEYS`), one row per hourly window of the poll job; ``at`` is the
window start (the job's start, then the top of each hour) and ``window_end`` when the
window was written (ISO, Kyiv offset). Counters over the window:
- ``requests``: POSTs to DTEK, bootstraps included; ``bootstraps``: new CSRF sessions;
- one outcome per client call: ``ok`` (a good answer), ``stub`` (an Imperva stub, another
  non-JSON page, a redirect or a failed bootstrap), ``forbidden`` (a 403 or an hCaptcha
  page: polling stops until restart), ``bad_request`` (a 400 despite a token),
  ``unknown_street`` (DTEK does not know the label), ``failed`` (anything else: a
  transport error, a 5xx, a malformed payload or an implausible street catalogue);
- ``sentinel``: sentinel calls; ``expiry``: asks at an open record's ETA, past the round's
  timer; ``hot``: asks of a street with an open or expired record, past the round's timer;
  ``on_demand``: asks of on-demand checks (each counted in ``requests`` too);
  ``updates``: new DTEK stamps seen; ``rounds``: full rounds completed;
- ``discarded``: tracked-house reads skipped as cek, voluntarily or stale;
  ``unreadable``: reads skipped as unreadable or unparsed;
- ``backoff_max_s``: the longest backoff in force, in seconds.
Gauges at the window's end: ``streets``, ``houses`` (tracked houses) and ``unmatched``
(addresses left out); ``records`` (tracked houses with an open or expired record);
``ambiguous_houses`` and ``group_mismatch`` (by the last lookup of each tracked house);
``never_seen`` (polled but never found in an answer); ``streets_skipped`` (streets DTEK
called unknown, skipped until the next catalogue). There is no ``start`` key: ``at`` is
the window start, and ``start`` means a record's start in ``dtek_outage`` rows.
"""

import hashlib
import hmac
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime

from svitlo.emergency.dtek_house import (
    ACTIVE_TYPES,
    MAX_SUB_TYPE_CHARS,
    Change,
    DtekRecord,
    OutageClass,
    Transition,
    parse_dtek_time,
)
from svitlo.geo.dtek_address import AddressMap, TrackedHouse
from svitlo.schedule.model import DayStatus
from svitlo.storage.repo import HistoryEvent, HistoryKind, ScheduleVersion
from svitlo.timeutil import KYIV, slot_index

SOURCE = "dtek_house"
"""The source of every DTEK house row; equal to `svitlo.engine.jobs.DTEK_HOUSE_SOURCE`.
Two literals, because jobs.py imports this module."""

OUTAGE_KEYS = (
    "phase",
    "class",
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
)
COVERAGE_KEYS = ("houses_by_group", "houses", "streets", "unmatched")
POLL_KEYS = (
    "window_end",
    "requests",
    "bootstraps",
    "ok",
    "stub",
    "forbidden",
    "bad_request",
    "unknown_street",
    "failed",
    "sentinel",
    "expiry",
    "hot",
    "on_demand",
    "updates",
    "rounds",
    "streets",
    "houses",
    "unmatched",
    "records",
    "discarded",
    "unreadable",
    "ambiguous_houses",
    "never_seen",
    "group_mismatch",
    "streets_skipped",
    "backoff_max_s",
)
PLAN_EMERGENCY = DayStatus.EMERGENCY.value  # "emergency"
"""``plan_at_start`` on a YASNO emergency day, whose slots are empty."""
_KEYED_BY_END = frozenset({Change.EXPIRED, Change.REOPENED})


def house_ref(key: bytes, house: TrackedHouse) -> str:
    """The house's ref in the history: 16 hex characters of an HMAC-SHA256 over DTEK's
    byte-exact street label, the house key and the group (never the house label)."""
    text = f"dtek|{house.street}|{house.house_key}|{house.group_key}"
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()[:16]


def outage_event(
    transition: Transition,
    house: TrackedHouse,
    ref: str,
    *,
    street_houses: int,
    street_houses_with_record: int,
    stamp: str | None,
    plan_at_start: str | None,
) -> HistoryEvent:
    """The ``dtek_outage`` row of one `transition` of `house`'s record, seen in an answer
    with `street_houses` houses (`street_houses_with_record` of them with a record) and
    DTEK's raw `stamp`; `ref` is `house_ref`."""
    record = transition.record
    payload = {
        "phase": transition.change.value,
        "class": record.outage_class.value,
        "type": record.type if record.type in ACTIVE_TYPES else None,
        "start": _iso(record.start),
        "end_est": _iso(record.end_est),
        "end_prev": _iso(transition.end_prev),
        "groups": sorted(transition.groups),
        "plan_at_start": plan_at_start,
        "street_houses": street_houses,
        "street_houses_with_record": street_houses_with_record,
        "dtek_updated_at": _iso(parse_dtek_time(stamp)),
        "sub_type_raw": _sub_type_raw(record),
    }
    key = f"dtek:{ref}:{payload['start']}:{payload['phase']}"
    end = payload["end_est"] or ""
    if transition.change in _KEYED_BY_END:
        key += f":{end}"
    elif transition.change is Change.CHANGED:
        key += f":{end}:{payload['class']}"
    return HistoryEvent(
        HistoryKind.DTEK_OUTAGE,
        transition.at,
        SOURCE,
        scope=house.group_key,
        ref=ref,
        payload=payload,
        key=key,
    )


def plan_at(versions: Iterable[ScheduleVersion], start: datetime) -> str | None:
    """The plan in force at `start`: from the version of `start`'s Kyiv day seen last at or
    before it (compared in UTC), the state of the slot holding `start`, or
    `PLAN_EMERGENCY` on an emergency day; None without such a version.

    Later rewrites are seen later, so the value never changes once recorded.
    """
    local = start.astimezone(KYIV)
    moment = start.astimezone(UTC)
    found: ScheduleVersion | None = None
    for version in versions:  # in id order, so the last of equal times wins
        seen = version.seen_at.astimezone(UTC)
        if version.day.day != local.date() or seen > moment:
            continue
        if found is None or seen >= found.seen_at.astimezone(UTC):
            found = version
    if found is None:
        return None
    if found.day.status is DayStatus.EMERGENCY:
        return PLAN_EMERGENCY
    return found.day.slots[slot_index(local.hour * 60 + local.minute)].value


def coverage_event(address_map: AddressMap, at: datetime) -> HistoryEvent:
    """The ``dtek_coverage`` row of `at`'s Kyiv day, from the address map of a round."""
    by_group = Counter(house.group_key for house in address_map.houses)
    payload = {
        "houses_by_group": dict(sorted(by_group.items())),
        "houses": len(address_map.houses),
        "streets": len(address_map.streets),
        "unmatched": sum(address_map.unmatched.values()),
    }
    key = f"dtekcov:{at.astimezone(KYIV).date().isoformat()}"
    return HistoryEvent(HistoryKind.DTEK_COVERAGE, at, SOURCE, payload=payload, key=key)


def _sub_type_raw(record: DtekRecord) -> str | None:
    """DTEK's own wording, only for class other: whitespace collapsed, at most 80 chars."""
    if record.outage_class is not OutageClass.OTHER or not record.sub_type_raw:
        return None
    return " ".join(record.sub_type_raw.split())[:MAX_SUB_TYPE_CHARS] or None


def _iso(moment: datetime | None) -> str | None:
    return moment.astimezone(KYIV).isoformat() if moment is not None else None
