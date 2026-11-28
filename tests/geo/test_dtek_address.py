"""YASNO addresses → DTEK street and house labels (`svitlo.geo.dtek_address`).

The street counts run on the committed street-bank inputs: YASNO's labels and DTEK's
`getStreets` list of 2026-10-12. The inline catalogue and house cases are copied from
DTEK's answers of 2026-10-20 (`getStreets` and `getHomeNum`), cut to the labels each
test needs: public building data, no user address.
"""

import ast
import json
from datetime import datetime
from pathlib import Path

import pytest

from svitlo.geo import dtek_address
from svitlo.geo.dtek_address import (
    MIN_CATALOGUE_LABELS,
    AddressMap,
    DtekStreetCatalog,
    HouseLookup,
    HouseMatch,
    StreetLookup,
    StreetMatch,
    TrackedHouse,
    build_address_map,
    resolve_house,
)
from svitlo.geo.normalize import house_key
from svitlo.storage.repo import Address
from svitlo.timeutil import KYIV

ROOT = Path(__file__).resolve().parents[2]
INPUTS = ROOT / "scripts" / "street_bank" / "inputs"

# From DTEK's getStreets of 2026-10-20, in its order; double spaces are DTEK's own.
CATALOGUE = (
    "вул.  Зеленогірська",
    "вул.  Київська",
    "вул. Київська",
    "вул. Луганська",
    "вул.Луганська",
    "вул. Набережно-Корчуватська",
    "вул. Новокорчуватська",
    "вул. Садова 9",
    "вул. Садова 93 (Осокорки)",
    "вул. Садова 94 (Осокорки)",
    "вул. Шкільна",
    "вул. Дніпровська",
    "наб. Дніпровська",
    "вул. Прокоповича Петра",
    "вул. Котенка Сергія",
)
EMBANKMENT = "наб. Дніпровська"
# The groups getHomeNum listed on наб. Дніпровська on 2026-10-20 (GPV prefix dropped).
EMBANKMENT_HOUSES = {
    "26 Ж": ("37.1",),
    "26-Ж": ("37.1",),
    "26Ж": ("45.1",),
    "20-Б": ("45.1",),
    "20Б": ("45.1",),
}
PROKOPOVYCHA = {"1": ("44.1",), "1/1": ("44.1",), "11": ("44.1",), "12": ("44.1",)}
AT = datetime(2026, 10, 20, 12, 0, tzinfo=KYIV)


def tracked(label: str, group: str = "37.1", street: str = EMBANKMENT) -> TrackedHouse:
    return TrackedHouse(street, house_key(label), group, label)


def address(id_: int, street: str, house: str, group: str = "37.1") -> Address:
    return Address(
        chat_id=731_000_000 + id_,
        street_label=street,
        house_label=house,
        yasno_street_id_hint=None,
        group_key=group,
        bank=None,
        resolved_at=AT,
        id=id_,
    )


# --- The street catalogue --------------------------------------------------------


@pytest.fixture(scope="module")
def committed() -> tuple[list[str], DtekStreetCatalog]:
    yasno = json.loads((INPUTS / "yasno_streets.json").read_text(encoding="utf-8"))
    dtek = json.loads((INPUTS / "dtek_streets.json").read_text(encoding="utf-8"))
    return sorted(set(yasno["streets"].values())), DtekStreetCatalog(dtek)


def test_every_yasno_street_of_the_bank_inputs_finds_its_dtek_label(
    committed: tuple[list[str], DtekStreetCatalog],
) -> None:
    labels, catalog = committed

    found = [catalog.match(label) for label in labels]

    counts = {status: sum(f.status is status for f in found) for status in StreetMatch}
    assert len(labels) == 2069
    assert counts == {
        StreetMatch.EXACT: 1951,
        StreetMatch.CLEAN: 110,
        StreetMatch.KEY: 3,
        StreetMatch.AMBIGUOUS: 0,
        StreetMatch.UNMATCHED: 5,
    }
    assert all((f.label is None) is (f.status is StreetMatch.UNMATCHED) for f in found)


def test_key_matches_drop_the_quotes_dtek_does_not_write(
    committed: tuple[list[str], DtekStreetCatalog],
) -> None:
    labels, catalog = committed

    keyed = {
        label: lookup.label
        for label in labels
        if (lookup := catalog.match(label)).status is StreetMatch.KEY
    }

    assert keyed == {
        'вул. Газопровідна 5 (СТ "Дружба")': "вул. Газопровідна 5 (СТ Дружба)",
        'вул. Ожинова (СК "Вікторія")': "вул. Ожинова (СК Вікторія)",
        'пров. Садовий 4, (СТ "Сілікатчик")': "пров. Садовий 4, (СТ Сілікатчик)",
    }


@pytest.mark.parametrize(
    ("yasno", "expected"),
    [
        ("вул. Зеленогірська", StreetLookup(StreetMatch.CLEAN, "вул.  Зеленогірська")),
        ("вул. Київська", StreetLookup(StreetMatch.EXACT, "вул. Київська")),
        ("вул.  Київська", StreetLookup(StreetMatch.EXACT, "вул.  Київська")),
        ("вул.Луганська", StreetLookup(StreetMatch.EXACT, "вул.Луганська")),
        ("вул. Луганська", StreetLookup(StreetMatch.EXACT, "вул. Луганська")),
        ("вул.   Київська", StreetLookup(StreetMatch.AMBIGUOUS, None)),
        ("вул. Ново-Корчуватська", StreetLookup(StreetMatch.KEY, "вул. Новокорчуватська")),
        (
            "вул. 94-а Садова (Осокорки)",
            StreetLookup(StreetMatch.KEY, "вул. Садова 94 (Осокорки)"),
        ),
        ("вул. Садова 94", StreetLookup(StreetMatch.UNMATCHED, None)),
        ("пл. Шкільна", StreetLookup(StreetMatch.UNMATCHED, None)),
        ("вул. Хрещатик", StreetLookup(StreetMatch.UNMATCHED, None)),
    ],
)
def test_match_returns_dtek_own_label(yasno: str, expected: StreetLookup) -> None:
    assert DtekStreetCatalog(CATALOGUE).match(yasno) == expected


def test_a_double_space_is_kept_byte_exact() -> None:
    found = DtekStreetCatalog(CATALOGUE).match("вул. Зеленогірська")

    assert found.label is not None
    assert found.label.encode() == "вул.  Зеленогірська".encode()


def test_a_key_match_needs_the_same_hints() -> None:
    catalog = DtekStreetCatalog(["вул. Шкільна"])

    assert catalog.match("вул. Шкільна (Жуляни)") == StreetLookup(StreetMatch.UNMATCHED, None)
    assert catalog.match("вул.Шкільна") == StreetLookup(StreetMatch.CLEAN, "вул. Шкільна")


def test_two_dtek_labels_with_one_key_are_ambiguous() -> None:
    catalog = DtekStreetCatalog(["вул. Садова 94 (Осокорки)", "вул. 94-а Садова (Осокорки)"])

    assert catalog.match("вул. Садова 94-а (Осокорки)") == StreetLookup(StreetMatch.AMBIGUOUS, None)


def test_plausible_needs_a_full_catalogue(
    committed: tuple[list[str], DtekStreetCatalog],
) -> None:
    _, catalog = committed
    short = DtekStreetCatalog(CATALOGUE[:10])

    assert (len(short), short.plausible) == (10, False)
    assert len(catalog) == 2529 >= MIN_CATALOGUE_LABELS
    assert catalog.plausible
    assert not DtekStreetCatalog([]).plausible


def test_the_catalogue_reads_its_labels_once() -> None:
    catalog = DtekStreetCatalog(label for label in CATALOGUE)

    assert len(catalog) == len(CATALOGUE)
    assert catalog.match("вул. Ново-Корчуватська").label == "вул. Новокорчуватська"
    assert catalog.match("вул. Київська").label == "вул. Київська"


# --- The house identity ----------------------------------------------------------


def test_tracked_house_is_one_building_whatever_its_label() -> None:
    first = TrackedHouse(EMBANKMENT, house_key("21А"), "37.1", "21А")
    second = TrackedHouse(EMBANKMENT, house_key("21/А"), "37.1", "21/А")

    assert first == second
    assert hash(first) == hash(second)
    assert len({first, second}) == 1


def test_tracked_house_differs_by_group_and_street() -> None:
    house = tracked("21А")

    assert tracked("21А", group="45.1") != house
    assert tracked("21А", street="вул. Дніпровська") != house
    assert tracked("21Б") != house


# --- The map ---------------------------------------------------------------------


def test_build_address_map_tracks_one_house_per_building() -> None:
    catalog = DtekStreetCatalog(CATALOGUE)
    addresses = [
        address(1, "наб. Дніпровська", "21А"),
        address(2, "наб. Дніпровська", "21/А"),
        address(3, "вул. Зеленогірська", "5"),
        address(4, "наб. Дніпровська", "21/А", group="45.1"),
    ]

    found = build_address_map(addresses, catalog)

    assert found.houses == {
        TrackedHouse(EMBANKMENT, "21А", "37.1", "21А"): (1, 2),
        TrackedHouse("вул.  Зеленогірська", "5", "37.1", "5"): (3,),
        TrackedHouse(EMBANKMENT, "21А", "45.1", "21/А"): (4,),
    }
    assert [house.label for house in found.houses] == ["21А", "5", "21/А"]
    assert found.streets == ("вул.  Зеленогірська", EMBANKMENT)
    assert found.houses_on(EMBANKMENT) == (
        TrackedHouse(EMBANKMENT, "21А", "37.1", "21А"),
        TrackedHouse(EMBANKMENT, "21А", "45.1", "21/А"),
    )
    assert found.houses_on("вул. Хрещатик") == ()
    assert found.unmatched == {StreetMatch.AMBIGUOUS: 0, StreetMatch.UNMATCHED: 0}


def test_build_address_map_counts_and_leaves_out_unmatched_streets() -> None:
    catalog = DtekStreetCatalog(CATALOGUE)
    addresses = [
        address(1, "вул. Хрещатик", "1"),
        address(2, "вул.   Київська", "2"),
        address(3, "вул. Хрещатик", "3"),
        address(4, "вул. Шкільна (Жуляни)", "4"),
        address(5, "вул. Київська", "5"),
    ]

    found = build_address_map(addresses, catalog)

    assert found.houses == {TrackedHouse("вул. Київська", "5", "37.1", "5"): (5,)}
    assert found.streets == ("вул. Київська",)
    assert found.unmatched == {StreetMatch.AMBIGUOUS: 1, StreetMatch.UNMATCHED: 3}


def test_an_empty_map_has_no_street() -> None:
    found = build_address_map([], DtekStreetCatalog(CATALOGUE))

    assert found == AddressMap({}, {StreetMatch.AMBIGUOUS: 0, StreetMatch.UNMATCHED: 0})
    assert found.streets == ()


# --- House lookup ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "group", "expected"),
    [
        ("26/Ж", "45.1", HouseLookup(HouseMatch.GROUP, "26Ж")),
        ("26/Ж", "37.1", HouseLookup(HouseMatch.AMBIGUOUS, None)),
        ("20Б", "45.1", HouseLookup(HouseMatch.EXACT, "20Б")),
        ("20/Б", "45.1", HouseLookup(HouseMatch.AMBIGUOUS, None)),
        ("20/Б", "37.1", HouseLookup(HouseMatch.AMBIGUOUS, None)),
        ("26 Ж", "37.1", HouseLookup(HouseMatch.EXACT, "26 Ж")),
        ("999", "37.1", HouseLookup(HouseMatch.ABSENT, None)),
    ],
)
def test_resolve_house_on_the_embankment(label: str, group: str, expected: HouseLookup) -> None:
    assert resolve_house(tracked(label, group), EMBANKMENT_HOUSES) == expected


def test_a_single_spelling_variant_resolves_normalised() -> None:
    houses = {"21-А": ("37.1",), "7/А": ("37.1",)}

    assert resolve_house(tracked("21/А"), houses) == HouseLookup(HouseMatch.NORMALISED, "21-А")
    assert resolve_house(tracked("7 а"), houses) == HouseLookup(HouseMatch.NORMALISED, "7/А")


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("20А", HouseLookup(HouseMatch.EXACT, "20А", group_mismatch=True)),
        ("20/А", HouseLookup(HouseMatch.GROUP, "20-А", group_mismatch=False)),
    ],
)
def test_group_mismatch_marks_a_label_listing_other_groups(
    label: str, expected: HouseLookup
) -> None:
    houses = {"20-А": ("37.1",), "20А": ("45.1",)}

    assert resolve_house(tracked(label, "37.1"), houses) == expected


def test_a_normalised_label_with_other_groups_is_a_mismatch() -> None:
    houses = {"20А": ("45.1",)}

    assert resolve_house(tracked("20-А", "37.1"), houses) == HouseLookup(
        HouseMatch.NORMALISED, "20А", group_mismatch=True
    )


def test_a_label_with_no_groups_never_mismatches() -> None:
    houses = {"20А": (), "20-Б": []}

    assert resolve_house(tracked("20А"), houses) == HouseLookup(HouseMatch.EXACT, "20А")
    assert resolve_house(tracked("20Б"), houses) == HouseLookup(HouseMatch.NORMALISED, "20-Б")


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("11", HouseLookup(HouseMatch.EXACT, "11")),
        ("1/1", HouseLookup(HouseMatch.EXACT, "1/1")),
        ("1-1", HouseLookup(HouseMatch.ABSENT, None)),
    ],
)
def test_corner_numbers_stay_apart(label: str, expected: HouseLookup) -> None:
    house = tracked(label, "44.1", street="вул. Прокоповича Петра")

    assert resolve_house(house, PROKOPOVYCHA) == expected


def test_a_house_with_two_groups_resolves_by_either() -> None:
    houses = {"21-А": ("11.1", "44.1"), "21А": ("45.1",)}

    assert resolve_house(tracked("21/А", "44.1"), houses) == HouseLookup(HouseMatch.GROUP, "21-А")
    assert resolve_house(tracked("21/А", "11.1"), houses) == HouseLookup(HouseMatch.GROUP, "21-А")


def test_no_candidates_means_absent() -> None:
    assert resolve_house(tracked("5"), {}) == HouseLookup(HouseMatch.ABSENT, None)


# --- Module boundaries -----------------------------------------------------------


def test_the_module_is_pure_and_imports_no_storage_engine_or_bot() -> None:
    tree = ast.parse(Path(dtek_address.__file__).read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}

    forbidden = ("svitlo.storage", "svitlo.engine", "svitlo.bot", "logging", "httpx", "asyncio")
    assert not [name for name in imported if name.startswith(forbidden)]
