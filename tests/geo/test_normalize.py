import unicodedata

import pytest

from svitlo.geo.normalize import (
    HintKind,
    canon_district,
    canon_type,
    clean,
    house_key,
    label_key,
    parse_label,
    tokens,
)


def test_clean_unifies_apostrophes() -> None:
    for apostrophe in "’ʼ`´‘'":
        assert clean(f"вул. Солом{apostrophe}янська") == "вул. Солом'янська"


def test_clean_drops_quotes_and_collapses_spaces() -> None:
    assert clean("парк «Муромець»") == "парк Муромець"
    assert clean('СТ "Нивки"') == "СТ Нивки"
    assert clean("СТ “Нивки” „Дніпро“") == "СТ Нивки Дніпро"
    assert clean("  остр.  Труханів \t") == "остр. Труханів"


def test_clean_composes_to_nfc() -> None:
    decomposed = unicodedata.normalize("NFD", "вул. Йорданська")
    assert decomposed != "вул. Йорданська"
    assert clean(decomposed) == "вул. Йорданська"


def test_clean_splits_glued_dots() -> None:
    assert clean("вул.Садова") == "вул. Садова"
    assert clean("вул.Пчілки Олени") == "вул. Пчілки Олени"
    assert clean("пров.1-й Садовий") == "пров. 1-й Садовий"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("вул. Садова", "вулиця"),
        ("вулиця Пирнівська", "вулиця"),
        ("пров. Садовий", "провулок"),
        ("просп. Берестейський", "проспект"),
        ("бул. Українки Лесі", "бульвар"),
        ("бульв. Дружби Народів", "бульвар"),
        ("пл. Спортивна", "площа"),
        ("наб. Дніпровська", "набережна"),
        ("узвіз Андріївський", "узвіз"),
        ("остр. Труханів", "острів"),
        ("шосе Житомирське", "шосе"),
        ("1-ий провулок Лісостеповий", "провулок"),
        ("Садова 31", None),
    ],
)
def test_type_token_maps_to_canonical_type(label: str, expected: str | None) -> None:
    assert parse_label(label).type == expected


def test_canon_type_and_district() -> None:
    assert canon_type("Бульв.") == "бульвар"
    assert canon_type("вулиця ") == "вулиця"
    assert canon_type("урочище") is None
    assert canon_district("Солом’янський ") == "Солом'янський"
    assert canon_district("Голосіївський район") == "Голосіївський"
    assert canon_district('Оболонський (КДТ "Чорнобилець")') == "Оболонський"
    assert canon_district("Київська область") is None


def test_tokens_fold_case_lookalikes_letters_and_apostrophes() -> None:
    assert tokens("Солом'янська") == {"соломянська"}
    assert tokens("ҐОНТИ") == tokens("гонти") == {"гонти"}
    assert tokens("Пoлевa") == tokens("Полева")  # Latin "o" and "a"
    assert tokens("Нечуя-Левицького") == {"нечуялевицького"}


@pytest.mark.parametrize("name", ["15-а Садова", "15-та Садова", "Садова 15", "15-я Садова"])
def test_tokens_reduce_ordinals_to_numbers(name: str) -> None:
    assert tokens(name) == {"15", "садова"}


def test_key_ignores_word_order_glued_dots_and_type_spelling() -> None:
    key = label_key("вул. Пчілки Олени")

    assert key == ("вулиця", frozenset({"пчілки", "олени"}))
    assert label_key("вул.Пчілки Олени") == key
    assert label_key("вул. Олени Пчілки") == key
    assert label_key("вулиця  Олени Пчілки") == key


def test_key_keeps_the_type() -> None:
    assert label_key("вул. Спортивна") != label_key("пл. Спортивна")


def test_parse_label_takes_neighbourhood_hint_from_parentheses() -> None:
    parsed = parse_label("вул.Садова 55 (Осокорки)")

    assert (parsed.type, parsed.name) == ("вулиця", "Садова 55")
    assert [(h.kind, h.value) for h in parsed.hints] == [(HintKind.NEIGHBOURHOOD, "Дарницький")]


def test_parse_label_takes_district_prefix_as_hint() -> None:
    parsed = parse_label("Дніпровський р-н., вул. Садова 31,")

    assert (parsed.type, parsed.name) == ("вулиця", "Садова 31")
    assert [(h.kind, h.value) for h in parsed.hints] == [(HintKind.DISTRICT, "Дніпровський")]


def test_parse_label_joins_a_type_split_off_by_a_comma() -> None:
    parsed = parse_label("Дніпровський р-н. вул, Садова 12,")

    assert (parsed.type, parsed.name) == ("вулиця", "Садова 12")


def test_parse_label_marks_places_outside_kyiv() -> None:
    parsed = parse_label("вул.Лесі Українки,Петр.Борщаг")

    assert (parsed.type, parsed.name) == ("вулиця", "Лесі Українки")
    assert [(h.kind, h.value) for h in parsed.hints] == [(HintKind.OUTSIDE, "R")]


def test_parse_label_moves_cooperative_suffix_to_hints() -> None:
    parsed = parse_label("Святошинський,Садова 16 СТ Дніпро")

    assert (parsed.type, parsed.name) == (None, "Садова 16")
    kinds = [h.kind for h in parsed.hints]
    assert kinds == [HintKind.DISTRICT, HintKind.OTHER]


# --- House labels ---------------------------------------------------------------


@pytest.mark.parametrize(
    "variants",
    [
        ("21А", "21/А", "21 а", "21-A"),  # the last one with a Latin "A"
        ("19Б", "19-Б"),
        ("26 Ж", "26-Ж", "26Ж"),
        ("діл. 19", "діл.19"),
    ],
)
def test_house_key_unifies_spellings_of_one_house(variants: tuple[str, ...]) -> None:
    assert len({house_key(label) for label in variants}) == 1


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("12/К.1", "12К1"),
        ("32  ПРИМ.", "32ПРИМ"),
        ("10,12", "10,12"),
        ("21 а", "21А"),
        ("21-A", "21А"),
        ("діл. 19", "ДІЛ19"),
        ("7/А,", "7А"),
    ],
)
def test_house_key_spells_a_label_in_one_way(label: str, expected: str) -> None:
    assert house_key(label) == expected


def test_house_key_composes_to_nfc_and_collapses_spaces() -> None:
    decomposed = unicodedata.normalize("NFD", "  2Й ")
    assert house_key(decomposed) == house_key("2й") == "2Й"


@pytest.mark.parametrize(
    ("corner", "plain"),
    [("1/1", "11"), ("3/3", "33"), ("1/2", "12"), ("20-22", "2022"), ("3 1", "31")],
)
def test_house_key_never_joins_two_numbers(corner: str, plain: str) -> None:
    assert house_key(corner) != house_key(plain)
