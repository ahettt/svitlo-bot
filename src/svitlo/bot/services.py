"""Bot use cases without Telegram I/O: address search, saving, names, the bank and
«Обновить».

Functions take their clients and the repo explicitly and return plain results, so
handlers only turn them into messages. An address is stored as YASNO labels plus a
street id hint, never with a house id (YASNO renumbers houses).

A chat keeps up to `MAX_ADDRESSES` addresses. Every write names its target address
(`NEW` or the id of one of the chat's addresses), and a target that is not the chat's
own is refused, so a stale or forged id never reaches another address.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Final, Literal, Protocol

from svitlo.bot import inputs
from svitlo.bot.pinned import ShownDays, address_days, shown_days
from svitlo.bot.render import name_variants
from svitlo.engine.notifier import tomorrow_event_key
from svitlo.geo.bank import CONFIDENT, BankLookup, lookup_bank
from svitlo.geo.fuzzy import suggest_streets
from svitlo.geo.normalize import label_key, parse_label
from svitlo.lang import Lang
from svitlo.schedule.model import PUBLISHED_STATUSES, ScheduleDay, from_yasno, yasno_updated_on
from svitlo.schedule.model import no_data_day as no_data_day  # re-exported for the engine
from svitlo.sources.http import SourceError
from svitlo.sources.yasno import MAX_STREETS, House, Street, street_query_words
from svitlo.storage.repo import Address, Bank, Location, Repo, address_key
from svitlo.timeutil import KYIV, elapsed

log = logging.getLogger(__name__)

YASNO_SOURCE = "yasno"  # key in source_state, shared with the polling jobs
FRESH_FOR = timedelta(seconds=30)  # «Обновить» reuses YASNO data and group lookups this recent
MAX_HOUSE_CHOICES = 20
MAX_SUGGESTIONS = 5  # suggested labels checked in YASNO when it finds no street (≤ 5 searches)

ChangeHandler = Callable[[ScheduleDay | None, ScheduleDay], Awaitable[None]]
"""Called with (old, new) for every stored day whose content a fetch changed."""


class YasnoApi(Protocol):
    """The part of `svitlo.sources.yasno.YasnoClient` the bot uses."""

    async def planned_outages(
        self, etag: str | None
    ) -> tuple[dict[str, Any] | None, str | None]: ...

    async def find_streets(self, text: str) -> list[Street]: ...

    async def find_houses(self, street_id: int, text: str) -> list[House]: ...

    async def get_group(self, street_id: int, house_id: int) -> str | None: ...

    async def resolve_group(
        self, street_label: str, house_label: str, street_id_hint: int | None
    ) -> str | None: ...


# --- Parsing free text --------------------------------------------------------

_HOUSE_PREFIX = r"(?:(?:буд(?:инок)?|д(?:ім|ом)?)\.?\s*)?"  # 'буд. 5', 'д.5'
_HOUSE = r"\d[\w/.,-]*(?:\s[^\W\d_])?"  # '1', '15А', '9/Б', '10,12', '1 а'
_ADDRESS_RE = re.compile(rf"(?P<street>.+?)[\s,]+{_HOUSE_PREFIX}(?P<house>{_HOUSE})", re.I)
_HOUSE_ONLY_RE = re.compile(rf"{_HOUSE_PREFIX}(?P<house>{_HOUSE})", re.I)
_HOUSE_NUMBER_RE = re.compile(r"\d+")
_NAME_PART_RE = re.compile(r"[^\W_]+")  # letters and digits; apostrophes and hyphens split


@dataclass(frozen=True, slots=True)
class AddressQuery:
    street: str
    house: str | None


def _house_token(raw: str) -> str:
    return "".join(raw.split()).rstrip(".,")  # '1 а' → '1а', '15.' → '15'


def parse_address(text: str) -> AddressQuery:
    """Split free text into the street part and a trailing house token, if there is one."""
    text = " ".join(text.split())
    if match := _ADDRESS_RE.fullmatch(text):
        return AddressQuery(match["street"].strip(" ,"), _house_token(match["house"]))
    return AddressQuery(text.strip(" ,"), None)


def parse_house(text: str) -> str | None:
    """A bare house token ('15А', 'буд. 9/Б'), or None for any other text."""
    match = _HOUSE_ONLY_RE.fullmatch(" ".join(text.split()))
    return _house_token(match["house"]) if match else None


def _same_label(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def _house_number(label: str) -> str | None:
    match = _HOUSE_NUMBER_RE.match(label)
    return match.group() if match else None


# --- Address steps ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class NeedInput:
    """The text has no street word of 3+ letters."""


@dataclass(frozen=True, slots=True)
class NoStreets:
    query: str


@dataclass(frozen=True, slots=True)
class StreetChoices:
    streets: tuple[Street, ...]
    house: str | None


@dataclass(frozen=True, slots=True)
class StreetSuggestions:
    """YASNO found no street for `query` (often a Russian spelling); these have similar names."""

    streets: tuple[Street, ...]
    house: str | None
    query: str


@dataclass(frozen=True, slots=True)
class NeedHouse:
    street: Street


@dataclass(frozen=True, slots=True)
class HouseChoices:
    """No house has exactly the typed label; these share its number ('1А', '1/2' for '1')."""

    street: Street
    house: str
    houses: tuple[House, ...]


@dataclass(frozen=True, slots=True)
class HouseNotFound:
    street: Street
    house: str


@dataclass(frozen=True, slots=True)
class GroupNotFound:
    street: Street
    house: House


@dataclass(frozen=True, slots=True)
class Resolved:
    street: Street
    house: House
    group: str


@dataclass(frozen=True, slots=True)
class Unavailable:
    """YASNO failed (network error, block or malformed answer)."""


type AddressStep = (
    NeedInput
    | NoStreets
    | StreetChoices
    | StreetSuggestions
    | NeedHouse
    | HouseChoices
    | HouseNotFound
    | GroupNotFound
    | Resolved
    | Unavailable
)


def _street_candidates(text: str, streets: list[Street]) -> list[Street]:
    """The streets closest to the typed text: same type and name, else containing every word."""
    key = label_key(text)
    exact = [s for s in streets if label_key(s.label) == key]
    if exact:
        return exact
    words = street_query_words(text)
    return [s for s in streets if all(w in s.label.lower() for w in words)] or streets


async def search_address(yasno: YasnoApi, text: str) -> AddressStep:
    """First step for free text: find the street, then the house if the text has one.

    A street is picked without asking only when it is the single candidate in a result
    that YASNO did not cut at 20 entries. When YASNO finds nothing, streets with similar
    names are offered instead (`_suggestions_step`).
    """
    query = parse_address(text)
    if not street_query_words(query.street):
        return NeedInput()
    try:
        streets = await yasno.find_streets(query.street)
        if not streets:
            return await _suggestions_step(yasno, query)
        candidates = _street_candidates(query.street, streets)
        if len(candidates) > 1 or len(streets) >= MAX_STREETS:
            return StreetChoices(tuple(candidates), query.house)
        return await _house_step(yasno, candidates[0], query.house)
    except SourceError as exc:
        return _unavailable(exc)


def _search_word(label: str) -> str:
    """The longest word of a label's name, the YASNO query that finds it most surely.

    Apostrophes split words, since YASNO labels mix ’ and ' and it matches substrings.
    """
    return max(_NAME_PART_RE.findall(parse_label(label).name), key=len, default="")


async def _suggestions_step(yasno: YasnoApi, query: AddressQuery) -> AddressStep:
    """Streets named like the known labels closest to the typed name (`suggest_streets`).

    Each of the best 5 labels is looked up in YASNO by its longest name word (one search
    per distinct word) and YASNO streets with the same type and name are kept, namesakes
    included. They are always offered as choices, never picked without asking.
    """
    labels = suggest_streets(query.street, limit=MAX_SUGGESTIONS)
    searched: dict[str, list[Street]] = {}
    found: dict[int, Street] = {}
    for label in labels:
        word = _search_word(label)
        if word not in searched:
            searched[word] = await yasno.find_streets(word)
        key = label_key(label)
        for street in searched[word]:
            if label_key(street.label) == key:
                found.setdefault(street.id, street)
    if labels:
        log.info("Street %r not in YASNO: suggested %s, %d found", query.street, labels, len(found))
    if not found:
        return NoStreets(query.street)
    return StreetSuggestions(tuple(found.values())[:MAX_STREETS], query.house, query.street)


async def find_house(yasno: YasnoApi, street: Street, house: str | None) -> AddressStep:
    """Find a house on a chosen street: its exact label, else houses sharing its number."""
    try:
        return await _house_step(yasno, street, house)
    except SourceError as exc:
        return _unavailable(exc)


async def pick_house(yasno: YasnoApi, street: Street, house: House) -> AddressStep:
    """Resolve the group of a house the user picked from a list."""
    try:
        return await _group_step(yasno, street, house)
    except SourceError as exc:
        return _unavailable(exc)


async def _house_step(yasno: YasnoApi, street: Street, house: str | None) -> AddressStep:
    if not house:
        return NeedHouse(street)
    number = _house_number(house)
    if number is None:
        return HouseNotFound(street, house)
    found = await yasno.find_houses(street.id, house)
    exact = next((h for h in found if _same_label(h.label, house)), None)
    if exact is not None:
        return await _group_step(yasno, street, exact)
    if number != house and not any(_house_number(h.label) == number for h in found):
        found = await yasno.find_houses(street.id, number)  # '1-а' finds nothing; '1' has '1А'
    close = [h for h in found if _house_number(h.label) == number]
    if close:
        return HouseChoices(street, house, tuple(close[:MAX_HOUSE_CHOICES]))
    return HouseNotFound(street, house)


async def _group_step(yasno: YasnoApi, street: Street, house: House) -> AddressStep:
    group = await yasno.get_group(street.id, house.id)
    if group is None:  # the house id may have been renumbered since the search
        group = await yasno.resolve_group(street.label, house.label, street.id)
    return GroupNotFound(street, house) if group is None else Resolved(street, house, group)


def _unavailable(exc: SourceError) -> Unavailable:
    log.warning("YASNO address lookup failed: %s", exc)
    return Unavailable()


# --- Saving the address and the bank ------------------------------------------

NEW: Final = "new"
"""The target of a flow that adds an address (also its stored form in the FSM)."""

type Target = Literal["new"] | int
"""What a save acts on: `NEW`, or the id of the chat's address to change."""


@dataclass(frozen=True, slots=True)
class SavedAddress:
    address: Address  # as stored, with its id and name
    bank: BankLookup  # the street → bank lookup; the user is asked unless it is confident
    days: ShownDays  # the schedule to send after the confirmation (and pin)
    count: int = 1  # the chat's addresses after the save


@dataclass(frozen=True, slots=True)
class AddressGone:
    """The address to change is not the chat's: deleted, or another chat's id."""


@dataclass(frozen=True, slots=True)
class AddressesFull:
    """The chat has `MAX_ADDRESSES` addresses already."""


@dataclass(frozen=True, slots=True)
class AddressDuplicate:
    """The chat already has an address in this building (the handler names it)."""

    address: Address


@dataclass(frozen=True, slots=True)
class Renamed:
    address: Address  # with its new name


@dataclass(frozen=True, slots=True)
class NameTaken:
    """Another address of the chat reads the same (case and spacing aside)."""

    address: Address  # the address that has the name


def _name_keys(name: str | None) -> frozenset[str]:
    return frozenset(inputs.name_key(text) for text in name_variants(name))


def name_owner(
    addresses: Iterable[Address], name: str | None, *, exclude: int | None = None
) -> Address | None:
    """The address, other than `exclude`, whose name reads like `name` in either language.

    Names are compared by `inputs.name_key` (case and spacing aside) over every way they
    show: the default name (None) reads as the default of each language, so a typed
    default in either language clashes with a default-named address.
    """
    keys = _name_keys(name)
    return next((a for a in addresses if a.id != exclude and _name_keys(a.name) & keys), None)


async def save_address(
    yasno: YasnoApi,
    repo: Repo,
    chat_id: int,
    resolved: Resolved,
    now: datetime,
    on_change: ChangeHandler | None = None,
    *,
    language: Lang | None = None,
    target: Target,
    name: str | None = None,
) -> SavedAddress | AddressGone | AddressesFull | AddressDuplicate | NameTaken:
    """Store the address as labels with its group and bank, after a forced fetch.

    `target` NEW adds an address named `name` (None stores the default name) after the
    chat's others; an id changes that address of the chat in place, keeping its id,
    position, name, switches and pin.

    A refusal changes no address and fetches nothing: `AddressGone` for an id that is
    not the chat's (deleted, or another chat's), `AddressDuplicate` when another of its
    addresses is in the same building, `NameTaken` when a new address's name reads
    like another one's, and `AddressesFull` at `MAX_ADDRESSES`.

    The bank is stored only when the street → bank table is confident; otherwise it stays
    NULL (users with an unknown bank get both banks' emergencies) until `choose_bank`.

    An address changed to another building loses its stored DTEK row, which describes the
    building it left; the same building saved again keeps it.

    `SavedAddress.days` is what the caller sends after the confirmation, as one schedule
    message that it pins: today, then tomorrow once published, as its pin shows it
    (`pinned.address_days`: with the address's stored DTEK row, suspended by a channel
    emergency). The tomorrow notice for a published tomorrow (`tomorrow_event_key`) is
    marked as delivered to this chat first, including when this very fetch publishes it,
    so the chat does not also get it pushed.

    A chat with no user row yet is registered with `language` (its interface language),
    before the schedule is rendered or `on_change` pushes anything; an existing user
    keeps their stored one.
    """
    bank = lookup_bank(resolved.street.label)
    if bank.status not in CONFIDENT:
        log.info(
            "Street bank uncertain: %r is %s (suggested %s, districts %s)",
            resolved.street.label,
            bank.status,
            bank.suggested,
            ", ".join(bank.districts) or "-",
        )
    location = Location(
        street_label=resolved.street.label,
        house_label=resolved.house.label,
        yasno_street_id_hint=resolved.street.id,
        group_key=resolved.group,
        bank=bank.bank,
        resolved_at=now,
    )
    await repo.add_user(chat_id, now, language=language)
    async with repo.address_lock(chat_id):  # a double tap must not add it twice
        addresses = await repo.addresses_of(chat_id)
        if target != NEW and all(a.id != target for a in addresses):
            return AddressGone()
        for other in addresses:
            if (
                other.id != target
                and _same_label(other.street_label, location.street_label)
                and _same_label(other.house_label, location.house_label)
            ):
                return AddressDuplicate(other)
        if target == NEW:
            owner = name_owner(addresses, name)
            if owner is not None:
                return NameTaken(owner)
            stored = await repo.add_address(chat_id, location, name=name)
            if stored is None:
                return AddressesFull()
            count = len(addresses) + 1
            log.info("Chat %s added address %s in group %s", chat_id, stored.id, resolved.group)
        else:
            old = next(a for a in addresses if a.id == target)
            stored = await repo.update_location(chat_id, target, location)
            if stored is None:  # deleted meanwhile
                return AddressGone()
            if (old.street_label, old.house_label) != (stored.street_label, stored.house_label):
                # Its DTEK row describes the house it left: «💡» and the pin must not show it.
                await repo.delete_dtek_status(stored.id)
            count = len(addresses)
            log.info("Chat %s changed address %s, group %s", chat_id, stored.id, resolved.group)
    today = now.astimezone(KYIV).date()

    async def notify(old: ScheduleDay | None, new: ScheduleDay) -> None:
        if (
            new.group_key == resolved.group
            and new.day == today + timedelta(days=1)
            and new.status in PUBLISHED_STATUSES
        ):  # claimed before `on_change` can push it to this chat
            await repo.mark_delivered(address_key(tomorrow_event_key(new), stored.id), chat_id, now)
        if on_change is not None:
            await on_change(old, new)

    await fetch_schedule(yasno, repo, now, notify if on_change is not None else None)
    # As its pin shows them (the address's DTEK row, a channel emergency): the caller pins
    # the message, whose hash is then of what it shows.
    days = await address_days(repo, stored, today)
    if days.tomorrow is not None and days.tomorrow.status in PUBLISHED_STATUSES:
        # Shown in the schedule message, so its notice is never pushed to this chat.
        key = address_key(tomorrow_event_key(days.tomorrow), stored.id)
        await repo.mark_delivered(key, chat_id, now)
    return SavedAddress(stored, bank, days, count=count)


async def choose_bank(
    repo: Repo,
    chat_id: int,
    bank: Bank | None,
    *,
    address_id: int,
) -> Address | None:
    """Store the bank the user picked (None for «Не знаю») for the chat's address
    `address_id`. None if the chat has no such address: it is gone, or the id is another
    chat's.

    Choices for uncertain streets, and corrections of confident ones, are logged with
    the street label as material for `scripts/street_bank/overrides.json`.
    """
    address = await repo.get_address(chat_id, address_id)
    if address is None:
        return None
    if not await repo.set_bank(chat_id, address.id, bank):  # deleted meanwhile
        return None
    found = lookup_bank(address.street_label)
    if found.status not in CONFIDENT or found.bank != bank:
        log.info(
            "Bank chosen by a user for address %s: street %r (%s, suggested %s, districts %s)"
            " -> %s",
            address.id,
            address.street_label,
            found.status,
            found.suggested,
            ", ".join(found.districts) or "-",
            bank or "unknown",
        )
    return replace(address, bank=bank)


async def rename_address(
    repo: Repo, chat_id: int, address_id: int, name: str
) -> Renamed | NameTaken | AddressGone:
    """Give the chat's address a custom name, already checked by `inputs.parse_name`.

    `NameTaken` when another of the chat's addresses reads the same (`name_owner`), and
    `AddressGone` when the id is not the chat's. Its own current name is allowed.
    """
    addresses = await repo.addresses_of(chat_id)
    address = next((a for a in addresses if a.id == address_id), None)
    if address is None:
        return AddressGone()
    owner = name_owner(addresses, name, exclude=address_id)
    if owner is not None:
        return NameTaken(owner)
    if not await repo.rename_address(chat_id, address_id, name):  # deleted meanwhile
        return AddressGone()
    return Renamed(replace(address, name=name))


# --- Schedule refresh («Обновить») --------------------------------------------


async def fetch_schedule(
    yasno: YasnoApi, repo: Repo, now: datetime, on_change: ChangeHandler | None = None
) -> bool:
    """Bring the stored schedule up to date with a forced YASNO fetch.

    Skipped when YASNO answered less than 30 s ago in real time (a poll or another
    refresh); otherwise sent without ``If-None-Match``. Every day of the answer is upserted and
    `on_change` gets (old, new) for each day whose content changed, so whoever notifies
    users does not miss changes this fetch stored first. New versions are appended to the
    history too: the stored ETag gets the next poll a 304, so the poll never sees this
    answer. Returns False if YASNO failed.
    """
    state = await repo.get_source_state(YASNO_SOURCE)
    if state.last_ok_at is not None and elapsed(state.last_ok_at, now) < FRESH_FOR:
        return True
    try:
        payload, etag = await yasno.planned_outages(None)
    except SourceError as exc:
        log.warning("Forced YASNO fetch failed: %s", exc)
        return False
    payload = payload or {}
    days = from_yasno(payload)
    for day in days:
        old = await repo.get_schedule_day(day.group_key, day.day) if on_change else None
        if await repo.upsert_schedule_day(day, now) and on_change is not None:
            await on_change(old, day)
    # Best-effort, and before the ETag is saved so that a crash never loses a version.
    await repo.record_versions(days, now, yasno_updated_on(payload))
    await repo.record_source_ok(YASNO_SOURCE, now, etag)
    return True


class GroupStatus(StrEnum):
    SAME = "same"
    CHANGED = "changed"
    NOT_FOUND = "not_found"  # YASNO no longer finds the address; the stored group is kept
    FAILED = "failed"  # YASNO error; the stored group is kept
    RECENT = "recent"  # resolved less than FRESH_FOR ago, so not asked again


@dataclass(frozen=True, slots=True)
class GroupCheck:
    status: GroupStatus
    address: Address  # the address as stored after the check
    old_group: str


async def reresolve_group(
    yasno: YasnoApi, repo: Repo, address: Address, now: datetime
) -> GroupCheck:
    """Look the stored address up again by its labels and store the group YASNO gives now.

    Groups are assigned per building and can change during the day. An address resolved
    less than 30 s ago in real time is not asked again.
    """
    old = address.group_key
    if elapsed(address.resolved_at, now) < FRESH_FOR:
        return GroupCheck(GroupStatus.RECENT, address, old)
    try:
        group = await yasno.resolve_group(
            address.street_label, address.house_label, address.yasno_street_id_hint
        )
    except SourceError as exc:
        log.warning(
            "Group re-check for address %s of chat %s failed: %s", address.id, address.chat_id, exc
        )
        return GroupCheck(GroupStatus.FAILED, address, old)
    if group is None:
        log.warning("YASNO no longer finds address %s of chat %s", address.id, address.chat_id)
        return GroupCheck(GroupStatus.NOT_FOUND, address, old)
    await repo.update_group(address.id, group, now)
    updated = replace(address, group_key=group, resolved_at=now)
    if group == old:
        return GroupCheck(GroupStatus.SAME, updated, old)
    log.info(
        "Address %s of chat %s moved from group %s to %s", address.id, address.chat_id, old, group
    )
    return GroupCheck(GroupStatus.CHANGED, updated, old)


@dataclass(frozen=True, slots=True)
class Refreshed:
    check: GroupCheck
    fresh: bool  # YASNO answered now or less than 30 s ago
    days: ShownDays  # the schedule for the reply, which the caller pins


async def refresh_addresses(
    yasno: YasnoApi,
    repo: Repo,
    chat_id: int,
    now: datetime,
    on_change: ChangeHandler | None = None,
) -> list[Refreshed]:
    """«Обновить» for every address of the chat, muted ones included: one item each,
    highest position first, so the primary comes last.

    Each address's group is checked again (unless it was resolved less than 30 s ago),
    then one forced fetch serves them all. Addresses deleted meanwhile are left out.
    Empty if the chat has no address.
    """
    addresses = await repo.addresses_of(chat_id)
    if not addresses:
        return []
    checks = [await reresolve_group(yasno, repo, a, now) for a in reversed(addresses)]
    fresh = await fetch_schedule(yasno, repo, now, on_change)
    kept = {a.id for a in await repo.addresses_of(chat_id)}
    today = now.astimezone(KYIV).date()
    shown: dict[str, ShownDays] = {}
    results = []
    for check in checks:
        if check.address.id not in kept:
            continue
        group = check.address.group_key
        if group not in shown:
            shown[group] = await shown_days(repo, group, today)
        results.append(Refreshed(check, fresh, shown[group]))
    return results
