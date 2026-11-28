"""Runtime street → bank lookup against the generated `street_bank.json`."""

import json
from importlib import resources

import pytest

from svitlo.geo.bank import (
    BankLookup,
    BankStatus,
    StreetBank,
    lookup_bank,
    street_bank,
)

PCHILKY = BankLookup("left", BankStatus.AUTO, ("Дарницький",), "left")


def test_pchilky_is_left_bank() -> None:
    assert lookup_bank("вул. Пчілки Олени") == PCHILKY


@pytest.mark.parametrize(
    "label",
    ["вул.Пчілки Олени", "вул. Олени Пчілки", "вулиця  Пчілки Олени"],
)
def test_label_variants_give_the_same_result(label: str) -> None:
    assert lookup_bank(label) == PCHILKY


@pytest.mark.parametrize(
    ("label", "bank"),
    [
        ("просп. Берестейський", "right"),
        ("бул. Українки Лесі", "right"),
        ("вул. Хрещатик", "right"),
        ("вул. Спортивна", "left"),
        ("пл. Спортивна", "right"),
    ],
)
def test_known_streets(label: str, bank: str) -> None:
    found = lookup_bank(label)

    assert (found.bank, found.status, found.suggested) == (bank, BankStatus.AUTO, bank)


def test_namesakes_on_both_banks_are_ambiguous() -> None:
    assert lookup_bank("вул. Українки Лесі") == BankLookup(
        None, BankStatus.AMBIGUOUS, ("Деснянський", "Подільський"), None
    )


def test_override_puts_trukhaniv_island_on_the_left_bank() -> None:
    found = lookup_bank("остр.  Труханів")

    assert (found.bank, found.status) == ("left", BankStatus.OVERRIDE)


def test_dropped_weak_match_asks_the_user() -> None:
    assert lookup_bank("пров. Совський") == BankLookup(None, BankStatus.UNMATCHED, (), None)


def test_weak_match_is_only_a_suggestion() -> None:
    assert lookup_bank("бул. Приймаченко") == BankLookup(
        None, BankStatus.REVIEW, ("Печерський",), "right"
    )


def test_outside_kyiv_suggests_a_side() -> None:
    found = lookup_bank("вул.Лесі Українки,Петр.Борщаг")

    assert (found.bank, found.status, found.suggested) == (None, BankStatus.OUTSIDE, "right")


def test_unknown_label_is_missing() -> None:
    assert lookup_bank("вул. Неіснуюча Вигадана") == BankLookup(None, BankStatus.MISSING, (), None)


def test_unknown_spelling_of_namesakes_is_ambiguous() -> None:
    found = lookup_bank("вул Садова")  # not in the table; its key covers both banks

    assert (found.bank, found.status, found.suggested) == (None, BankStatus.AMBIGUOUS, None)
    assert {"Дарницький", "Солом'янський"} <= set(found.districts)


def test_unknown_label_with_a_location_hint_is_missing() -> None:
    # The key drops the hint, and the hint may point to the other bank.
    assert lookup_bank("вул. Хрещатик (Осокорки)").status == BankStatus.MISSING


def test_table_is_loaded_once_and_carries_its_sources() -> None:
    table = street_bank()

    assert table is street_bank()
    assert "КМДА" in table.meta["attribution"]
    assert table.meta["sources"]["register"]["md5"]
    assert table.meta["sources"]["registry_2021"]["md5"] == "34111cf6f314b0fb406092481c975e40"


def test_packaged_entries_follow_the_contract() -> None:
    text = resources.files("svitlo.geo").joinpath("street_bank.json").read_text("utf-8")
    streets = json.loads(text)["streets"]

    assert len(streets) > 2000
    for label, item in streets.items():
        assert set(item) == {"b", "s", "d"}, label
        status = BankStatus(item["s"])
        assert status is not BankStatus.MISSING, label
        if status in (BankStatus.AMBIGUOUS, BankStatus.UNMATCHED):
            assert item["b"] is None, label
        else:
            assert item["b"] in ("L", "R"), label


def make_table(streets: dict[str, dict[str, object]]) -> StreetBank:
    return StreetBank({"meta": {}, "streets": streets})


def test_key_fallback_merges_labels_that_agree() -> None:
    table = make_table(
        {
            "вул. Садова (Осокорки)": {"b": "L", "s": "hint", "d": ["Дарницький"]},
            "вул. Садова (Русанівські сади)": {"b": "L", "s": "hint", "d": ["Дніпровський"]},
        }
    )

    assert table.lookup("вулиця Садова") == BankLookup(
        "left", BankStatus.HINT, ("Дарницький", "Дніпровський"), "left"
    )


def test_key_fallback_with_disagreeing_labels_is_ambiguous() -> None:
    table = make_table(
        {
            "вул. Садова (Осокорки)": {"b": "L", "s": "hint", "d": ["Дарницький"]},
            "вул. Садова (Жуляни)": {"b": "R", "s": "hint", "d": ["Солом'янський"]},
        }
    )

    assert table.lookup("вулиця Садова") == BankLookup(
        None, BankStatus.AMBIGUOUS, ("Дарницький", "Солом'янський"), None
    )
