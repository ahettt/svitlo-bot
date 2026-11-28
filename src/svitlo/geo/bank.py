"""Street label → Dnipro bank, from the generated `street_bank.json`.

The table is built offline by `scripts/street_bank/build.py` from the KMDA address
register and the 2021 street registry. The runtime never calls external geo services.
"""

import json
from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import cache, cached_property
from importlib import resources
from typing import Any, Literal

from svitlo.geo.normalize import HintKind, LabelKey, clean, label_key, parse_label

DATA_PACKAGE = "svitlo.geo"
DATA_FILE = "street_bank.json"

Bank = Literal["left", "right"]


class BankStatus(StrEnum):
    """How a bank was decided. The first three are confident; the rest ask the user."""

    AUTO = "auto"  # exact (or former) name match, every candidate district on one bank
    HINT = "hint"  # the label's own district/neighbourhood annotation
    OVERRIDE = "override"  # maintainer decision in scripts/street_bank/overrides.json
    REVIEW = "review"  # weak match (other type, subset or fuzzy): a suggestion only
    AMBIGUOUS = "ambiguous"  # same-named streets on both banks
    UNMATCHED = "unmatched"  # no source knows the street
    OUTSIDE = "outside"  # a place outside Kyiv city; the side of the river is suggested
    MISSING = "missing"  # the label is not in the table (runtime only)


CONFIDENT = frozenset({BankStatus.AUTO, BankStatus.HINT, BankStatus.OVERRIDE})
_BANKS: dict[str | None, Bank | None] = {"L": "left", "R": "right", None: None}


@dataclass(frozen=True, slots=True)
class BankLookup:
    """`bank` is set only for a confident status. `suggested` is the best guess, if any:
    the bank itself, or the side to pre-select for REVIEW and OUTSIDE."""

    bank: Bank | None
    status: BankStatus
    districts: tuple[str, ...]
    suggested: Bank | None


MISSING = BankLookup(None, BankStatus.MISSING, (), None)


def _from_entry(entry: Mapping[str, Any]) -> BankLookup:
    status = BankStatus(entry["s"])
    suggested = _BANKS[entry["b"]]
    bank = suggested if status in CONFIDENT else None
    return BankLookup(bank, status, tuple(entry["d"]), suggested)


def _merge(found: list[BankLookup]) -> BankLookup:
    """One result for table labels sharing a key: theirs if they agree, else ambiguous."""
    if len(found) == 1:
        return found[0]
    first = found[0]
    districts = tuple(sorted({d for f in found for d in f.districts}))
    decision = (first.bank, first.status, first.suggested)
    if all((f.bank, f.status, f.suggested) == decision for f in found):
        return BankLookup(first.bank, first.status, districts, first.suggested)
    return BankLookup(None, BankStatus.AMBIGUOUS, districts, None)


class StreetBank:
    """The street → bank table, by clean label and by normalized key (`label_key`)."""

    def __init__(self, data: Mapping[str, Any]) -> None:
        self.meta: Mapping[str, Any] = data.get("meta", {})
        self._by_label = {label: _from_entry(entry) for label, entry in data["streets"].items()}

    @property
    def labels(self) -> Collection[str]:
        """Every street label in the table, as stored (clean)."""
        return self._by_label.keys()

    @cached_property
    def _by_key(self) -> dict[LabelKey, BankLookup]:
        """Built on the first label missing from the table (about 60 ms)."""
        grouped: defaultdict[LabelKey, list[BankLookup]] = defaultdict(list)
        for label, found in self._by_label.items():
            grouped[label_key(label)].append(found)
        return {key: _merge(found) for key, found in grouped.items()}

    def lookup(self, street_label: str) -> BankLookup:
        """The bank for a YASNO/DTEK street label.

        The clean label is tried first, then the normalized key, which ignores word
        order, glued dots and spelling variants. A label the table does not know gives
        MISSING; so does an unknown label with a location hint, since the key drops it.
        """
        found = self._by_label.get(clean(street_label))
        if found is not None:
            return found
        parsed = parse_label(street_label)
        if any(hint.kind is not HintKind.OTHER for hint in parsed.hints):
            return MISSING
        return self._by_key.get(parsed.key, MISSING)


@cache
def street_bank() -> StreetBank:
    """The packaged table, read once (about 10 ms)."""
    text = resources.files(DATA_PACKAGE).joinpath(DATA_FILE).read_text(encoding="utf-8")
    return StreetBank(json.loads(text))


def lookup_bank(street_label: str) -> BankLookup:
    """Bank of the Dnipro for a street label (see `StreetBank.lookup`)."""
    return street_bank().lookup(street_label)
