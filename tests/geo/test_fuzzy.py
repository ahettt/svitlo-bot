"""Russian-tolerant street suggestions against the packaged label list."""

import unicodedata

import pytest

from svitlo.geo.fuzzy import skeleton, stem, suggest_streets
from svitlo.geo.normalize import label_key

PCHILKY = "вул. Пчілки Олени"


@pytest.mark.parametrize(
    ("word", "expected"),
    [
        ("Пчілки", "пчилки"),
        ("Пчилки", "пчилки"),
        ("Їжакевича", "ижакевича"),
        ("Йорданська", "иорданска"),
        ("Выборгская", "виборгская"),
        ("Ёлочная", "елочная"),
        ("Єреванська", "ереванска"),
        ("Эстонская", "естонская"),
        ("Ґонти", "гонти"),
        ("Подъездная", "подездная"),
        ("Солом’янська", "соломянска"),
        ("Солом'янська", "соломянска"),
        ("Соломʼянська", "соломянска"),
        ("Набережно-Хрещатицька", "набережнохрещатицка"),
    ],
)
def test_skeleton(word: str, expected: str) -> None:
    assert skeleton(word) == expected


def test_skeleton_composes_to_nfc() -> None:
    decomposed = unicodedata.normalize("NFD", "Йорданська")
    assert decomposed != "Йорданська"
    assert skeleton(decomposed) == "иорданска"


@pytest.mark.parametrize(
    ("russian", "ukrainian", "expected"),
    [
        ("Пчилки", "Пчілки", "пчилк"),
        ("Садовая", "Садова", "садов"),
        ("Садовый", "Садовий", "садов"),
        ("Садовского", "Садовського", "садов"),
        ("Берестейский", "Берестейський", "берестеи"),
        ("Минская", "Мінська", "минск"),
        ("Шевченко", "Шевченка", "шевченк"),
        ("Украинки", "Українки", "украинк"),
    ],
)
def test_russian_and_ukrainian_forms_share_a_stem(
    russian: str, ukrainian: str, expected: str
) -> None:
    assert stem(russian) == stem(ukrainian) == expected


@pytest.mark.parametrize(
    ("word", "expected"),
    [
        ("Миру", "миру"),  # removing «у» would leave 3 letters
        ("Лесі", "леси"),
        ("Крещатик", "крещатик"),  # no ending
        ("Набережной", "набережн"),
        ("Тульская", "тулск"),  # «ская» would leave 2 letters, so «ая» goes
    ],
)
def test_stem(word: str, expected: str) -> None:
    assert stem(word) == expected


def test_russian_spelling_suggests_the_ukrainian_label() -> None:
    assert suggest_streets("Пчилки")[0] == PCHILKY


def test_ukrainian_spelling_is_suggested_too() -> None:
    assert suggest_streets("Пчілки")[0] == PCHILKY


def test_close_spelling_matches_krechshatyk() -> None:
    assert suggest_streets("Крещатик")[0] == "вул. Хрещатик"


def test_russian_adjective_ending_matches() -> None:
    assert "вул. Садова" in suggest_streets("Садовая")


@pytest.mark.parametrize(
    ("text", "street"),
    [("Садовая", "вул. Садова"), ("Садовый", "пров. Садовий")],
)
def test_the_closest_spelling_ranks_first(text: str, street: str) -> None:
    assert label_key(suggest_streets(text)[0]) == label_key(street)


def test_every_typed_word_must_match() -> None:
    assert "вул. Хрещатик" not in suggest_streets("Крещатик Абырвалг")
    assert suggest_streets("Пчилки Абырвалг") == []


def test_translated_names_are_not_guessed() -> None:
    assert "просп. Берестейський" not in suggest_streets("Победы")


def test_word_order_does_not_matter() -> None:
    assert suggest_streets("Олени Пчилки")[0] == PCHILKY


def test_russian_street_type_words_are_ignored() -> None:
    assert suggest_streets("улица Пчилки")[0] == PCHILKY
    assert label_key(suggest_streets("переулок Садовый")[0]) == label_key("пров. Садовий")


def test_one_label_per_street_name() -> None:
    suggested = suggest_streets("Садовая")

    assert "вул. Садова (Осокорки)" not in suggested  # same street name as «вул. Садова»
    assert len({label_key(label) for label in suggested}) == len(suggested)


def test_limit() -> None:
    assert len(suggest_streets("Садовая")) == 20
    assert suggest_streets("Садовая", limit=3) == suggest_streets("Садовая")[:3]


@pytest.mark.parametrize("text", ["", "Ан", "улица", "Абырвалг"])
def test_nothing_to_suggest(text: str) -> None:
    assert suggest_streets(text) == []
