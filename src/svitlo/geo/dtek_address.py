"""Saved addresses → DTEK's own street and house labels (v8, pure).

DTEK's `getHomeNum` needs its street label byte-exact: an inexact one returns
``{"result": false, "text": "Error"}``. Its catalogue (`getStreets`) keeps double spaces
(«вул.  Зеленогірська») and lists pairs that differ only by a space or a glued dot as two
separate streets («вул.  Київська» and «вул. Київська»). So a YASNO label is matched
byte-exact first, then by its clean form, then by its normalised key, and the label
returned is always DTEK's own.

House labels are free text («21/А» and «21А», «26 Ж», «діл. 19»), and spelling variants
are not always one object: on «наб. Дніпровська» «26 Ж» and «26-Ж» list group 37.1 while
«26Ж» lists 45.1. `resolve_house` therefore takes the exact label first, then the one
label with the same `house_key`, then the one of those that lists the address's group.

`TrackedHouse` is the one house identity the poll job, the record tracker and the history
share. This module has no I/O and no clock. Its values carry address labels, so callers
never log them: only counts.
"""

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cached_property
from typing import Protocol

from svitlo.geo.normalize import clean, house_key, parse_label, tokens

MIN_CATALOGUE_LABELS = 1000  # DTEK listed 2,529 labels on 2026-10-12, 2,508 on 2026-10-20

_StreetKey = tuple[str | None, frozenset[str], frozenset[str]]


class StreetMatch(StrEnum):
    EXACT = "exact"  # the YASNO label is DTEK's byte for byte
    CLEAN = "clean"  # the one DTEK label with the same `clean()` form
    KEY = "key"  # the one DTEK label with the same type, name tokens and hint tokens
    AMBIGUOUS = "ambiguous"  # two or more DTEK labels match: the address is left out
    UNMATCHED = "unmatched"  # no DTEK label matches: the address is left out


@dataclass(frozen=True, slots=True)
class StreetLookup:
    """`label` is DTEK's own street label, byte-exact; None when ambiguous or unmatched."""

    status: StreetMatch
    label: str | None


_UNMATCHED = StreetLookup(StreetMatch.UNMATCHED, None)


def _street_key(label: str) -> _StreetKey:
    """Type, name tokens and hint tokens of a street label.

    Hints must be equal, so «вул. Шкільна (Жуляни)» never matches «вул. Шкільна».
    """
    parsed = parse_label(label)
    hints = frozenset().union(*(tokens(hint.text) for hint in parsed.hints))
    return parsed.type, tokens(parsed.name), hints


def _one(status: StreetMatch, found: Collection[str]) -> StreetLookup:
    if len(found) == 1:
        (label,) = found
        return StreetLookup(status, label)
    return StreetLookup(StreetMatch.AMBIGUOUS, None)


class DtekStreetCatalog:
    """DTEK's `getStreets` labels, by exact label, by clean form and by `_street_key`."""

    def __init__(self, labels: Iterable[str]) -> None:
        self._labels = tuple(dict.fromkeys(labels))
        self._exact = frozenset(self._labels)
        by_clean: defaultdict[str, list[str]] = defaultdict(list)
        for label in self._labels:
            by_clean[clean(label)].append(label)
        self._by_clean = dict(by_clean)

    def __len__(self) -> int:
        return len(self._labels)

    @property
    def plausible(self) -> bool:
        """False for a short list (a stub parsed as a catalogue): keep the previous one."""
        return len(self) >= MIN_CATALOGUE_LABELS

    @cached_property
    def _by_key(self) -> dict[_StreetKey, list[str]]:
        """Built on the first label that neither the exact nor the clean form finds."""
        grouped: defaultdict[_StreetKey, list[str]] = defaultdict(list)
        for label in self._labels:
            grouped[_street_key(label)].append(label)
        return dict(grouped)

    def match(self, yasno_label: str) -> StreetLookup:
        """DTEK's label for a YASNO street label: exact, then clean, then key.

        Two or more DTEK labels at the first step that finds any give AMBIGUOUS.
        """
        if yasno_label in self._exact:
            return StreetLookup(StreetMatch.EXACT, yasno_label)
        if found := self._by_clean.get(clean(yasno_label)):
            return _one(StreetMatch.CLEAN, found)
        if found := self._by_key.get(_street_key(yasno_label)):
            return _one(StreetMatch.KEY, found)
        return _UNMATCHED


# --- The house identity --------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TrackedHouse:
    """One building DTEK is asked about, the same for every chat that saved it.

    `street` is DTEK's street label, `house_key` the `house_key` of the YASNO house label
    and `group_key` the address's YASNO group (the history scope). `label` is the first
    YASNO house label as stored; it takes no part in equality or the hash.
    """

    street: str
    house_key: str
    group_key: str
    label: str = field(compare=False)


class _Located(Protocol):
    """What the map reads off an address; `storage.repo.Address` fits."""

    @property
    def id(self) -> int: ...

    @property
    def street_label(self) -> str: ...

    @property
    def house_label(self) -> str: ...

    @property
    def group_key(self) -> str: ...


@dataclass(frozen=True, slots=True)
class AddressMap:
    """Tracked houses with the ids of the addresses behind each, in address order.

    `unmatched` counts the addresses left out, per street status (AMBIGUOUS, UNMATCHED):
    the feature is off for them.
    """

    houses: Mapping[TrackedHouse, tuple[int, ...]]
    unmatched: Mapping[StreetMatch, int]

    @property
    def streets(self) -> tuple[str, ...]:
        """The distinct DTEK street labels with a tracked house, sorted."""
        return tuple(sorted({house.street for house in self.houses}))

    def houses_on(self, street: str) -> tuple[TrackedHouse, ...]:
        return tuple(house for house in self.houses if house.street == street)


def build_address_map(addresses: Iterable[_Located], catalog: DtekStreetCatalog) -> AddressMap:
    """Map addresses to tracked houses; two addresses in one building share one house.

    The shared house keeps the first address's house label and lists both ids.
    """
    houses: dict[TrackedHouse, list[int]] = {}
    unmatched = dict.fromkeys((StreetMatch.AMBIGUOUS, StreetMatch.UNMATCHED), 0)
    for address in addresses:
        street = catalog.match(address.street_label)
        if street.label is None:
            unmatched[street.status] += 1
            continue
        house = TrackedHouse(
            street.label, house_key(address.house_label), address.group_key, address.house_label
        )
        houses.setdefault(house, []).append(address.id)  # an equal key keeps the first label
    return AddressMap({house: tuple(ids) for house, ids in houses.items()}, unmatched)


# --- House lookup ----------------------------------------------------------------


class HouseMatch(StrEnum):
    EXACT = "exact"  # DTEK lists the YASNO house label itself
    NORMALISED = "normalised"  # the one DTEK label with the same `house_key`
    GROUP = "group"  # of several such labels, the one that lists the address's group
    AMBIGUOUS = "ambiguous"  # several such labels and no single one by group: never observed
    ABSENT = "absent"  # no such label: no record, not an error


@dataclass(frozen=True, slots=True)
class HouseLookup:
    """`label` is the DTEK house label in this answer; None when ambiguous or absent.

    `group_mismatch` is True for an exact or normalised label whose groups do not
    include the address's group (a label with no groups never mismatches).
    """

    status: HouseMatch
    label: str | None
    group_mismatch: bool = False


_ABSENT = HouseLookup(HouseMatch.ABSENT, None)
_AMBIGUOUS = HouseLookup(HouseMatch.AMBIGUOUS, None)


def _resolved(
    status: HouseMatch, label: str, groups: Collection[str], group_key: str
) -> HouseLookup:
    return HouseLookup(status, label, group_mismatch=bool(groups) and group_key not in groups)


def resolve_house(house: TrackedHouse, candidates: Mapping[str, Collection[str]]) -> HouseLookup:
    """Find a tracked house among one answer's house labels (label → group keys).

    The exact label first, then the one label with the same `house_key`, then the one of
    those that lists the house's group. Labels with the same key of which no single one
    lists the group are AMBIGUOUS, so nothing is observed for the house.
    """
    if house.label in candidates:
        return _resolved(HouseMatch.EXACT, house.label, candidates[house.label], house.group_key)
    same = [label for label in candidates if house_key(label) == house.house_key]
    if not same:
        return _ABSENT
    if len(same) == 1:
        (label,) = same
        return _resolved(HouseMatch.NORMALISED, label, candidates[label], house.group_key)
    listed = [label for label in same if house.group_key in candidates[label]]
    if len(listed) == 1:
        return HouseLookup(HouseMatch.GROUP, listed[0])
    return _AMBIGUOUS
