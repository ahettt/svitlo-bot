from pathlib import Path

import pytest

from svitlo.emergency.classifier import Classification, Kind, Scope, classify, normalize
from svitlo.emergency.feed import parse_posts
from svitlo.geo.normalize import DISTRICTS

FIXTURES = Path(__file__).parent.parent / "fixtures"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "‼️Київ та Київська область: за командою Укренерго застосовані екстрені відключення",
            Classification(Kind.EMERGENCY_ON, Scope.KYIV),
        ),
        (
            "💡Київ: повертаємось до графіків, екстрені відключення скасовано",
            Classification(Kind.EMERGENCY_OFF, Scope.KYIV),
        ),
        (
            "‼️Київщина: повертаємось до графіків, екстрені відключення скасовано",
            Classification(Kind.NONE, None),
        ),
        (
            "‼️Київська область: за командою Укренерго застосовані екстрені відключення",
            Classification(Kind.NONE, None),
        ),
        (
            "Київ: графіки відключень на  13  жовтня",
            Classification(Kind.TOMORROW_PUBLISHED, Scope.KYIV),
        ),
        (
            "‼️Лівий берег Києва: за командою Укренерго застосовані екстрені відключення",
            Classification(Kind.EMERGENCY_ON, Scope.LEFT),
        ),
        (
            "‼️Правий берег Києва та Бучанський і Вишгородський райони Київської області: "
            "за командою Укренерго застосовані екстрені відключення \n\nНагадаємо, під час "
            "екстрених відключень графіки не діють.",
            Classification(Kind.EMERGENCY_ON, Scope.RIGHT),
        ),
        (
            "Київ : за командою Укренерго застосовані   екстрені\nвідключення",
            Classification(Kind.EMERGENCY_ON, Scope.KYIV),
        ),
        (
            "‼️Київ: нові масштабні відключення в столиці через обстріли",
            Classification(Kind.DISTRICT_ACCIDENT, Scope.KYIV, frozenset(DISTRICTS)),
        ),
        (
            "💡Київ: оновлені графіки відключень на сьогодні",
            Classification(Kind.INTRADAY, Scope.KYIV),
        ),
        (
            "💡Київ: як бізнесу продовжувати роботу під час відключень",
            Classification(Kind.NONE, Scope.KYIV),
        ),
        (
            "‼️Дніпропетровщина: ворог атакував два енергооб’єкти ДТЕК",
            Classification(Kind.NONE, None),
        ),
        ("Без двокрапки екстрені відключення скасовано", Classification(Kind.NONE, None)),
        ("", Classification(Kind.NONE, None)),
    ],
)
def test_classify(text: str, expected: Classification) -> None:
    assert classify(text) == expected


ALL_DISTRICTS = frozenset(DISTRICTS)
LEFT_BANK = frozenset({"Дарницький", "Деснянський", "Дніпровський"})
RIGHT_BANK = ALL_DISTRICTS - LEFT_BANK

# Real posts of 2026-10-14, with their own apostrophes.
POST_A = (
    "‼️ Київ: атака ворога призвела до аварійних відключень в Дарницькому, Дніпровському, "
    "Печерському, Соломʼянському та в частині Голосіївського району столиці. "
    "Стабілізаційні графіки в цих районах тимчасово не діють."
)
POST_B = (
    "‼️ Правий берег Києва: частина домівок залишилась без світла через аварію. "
    "Графіки відключень в столиці наразі не діють."
)


def _fixture_posts() -> dict[int, str]:
    posts = parse_posts(
        (FIXTURES / "tme_dtek_ua_before_4602.html").read_text(encoding="utf-8")
    ) + parse_posts((FIXTURES / "tme_dtek_ua.html").read_text(encoding="utf-8"))
    return {p.id: p.text for p in posts}


POSTS = _fixture_posts()


def test_normalize_unifies_apostrophes() -> None:
    assert normalize("Соломʼянський Солом’янка Солом`янська") == (
        "солом'янський солом'янка солом'янська"
    )


def test_post_a_names_five_districts_partially() -> None:
    assert classify(POST_A) == Classification(
        Kind.DISTRICT_ACCIDENT,
        Scope.KYIV,
        frozenset({"Дарницький", "Дніпровський", "Печерський", "Солом'янський", "Голосіївський"}),
        partial=True,
    )


def test_post_b_bank_without_districts_targets_that_bank() -> None:
    found = classify(POST_B)
    assert (found.kind, found.scope, found.districts) == (
        Kind.DISTRICT_ACCIDENT,
        Scope.RIGHT,
        RIGHT_BANK,
    )


def test_left_bank_accident_targets_left_districts() -> None:
    found = classify("‼️Лівий берег Києва: аварійні відключення через атаку ворога")
    assert (found.kind, found.scope, found.districts) == (
        Kind.DISTRICT_ACCIDENT,
        Scope.LEFT,
        LEFT_BANK,
    )


def test_fixture_4604_catches_desnianskyi_typo() -> None:
    assert classify(POSTS[4604]) == Classification(
        Kind.DISTRICT_ACCIDENT,
        Scope.KYIV,
        frozenset({"Оболонський", "Подільський", "Дніпровський", "Шевченківський", "Деснянський"}),
        partial=True,
    )


def test_fixture_4596_city_wide_reaches_all_districts() -> None:
    assert classify(POSTS[4596]) == Classification(
        Kind.DISTRICT_ACCIDENT, Scope.KYIV, ALL_DISTRICTS
    )


def test_fixture_4594_neighbourhood_only_is_attack() -> None:
    assert classify(POSTS[4594]) == Classification(Kind.ATTACK, Scope.KYIV)


@pytest.mark.parametrize(
    ("post_id", "expected"),
    [
        (4586, Classification(Kind.EMERGENCY_ON, Scope.RIGHT)),
        (4587, Classification(Kind.EMERGENCY_OFF, Scope.KYIV)),
        (4591, Classification(Kind.TOMORROW_PUBLISHED, Scope.KYIV)),
        (4599, Classification(Kind.TOMORROW_PUBLISHED, Scope.KYIV)),
        (4600, Classification(Kind.EMERGENCY_ON, Scope.KYIV)),
        (4601, Classification(Kind.EMERGENCY_OFF, Scope.KYIV)),
        (4607, Classification(Kind.TOMORROW_PUBLISHED, Scope.KYIV)),
        (4610, Classification(Kind.TOMORROW_PUBLISHED, Scope.KYIV)),
        (4582, Classification(Kind.NONE, None)),
        (4595, Classification(Kind.NONE, None)),
    ],
)
def test_fixture_schedule_and_emergency_posts_unchanged(
    post_id: int, expected: Classification
) -> None:
    assert classify(POSTS[post_id]) == expected


def test_schedule_headline_wins_over_accident_body() -> None:
    text = (
        "💡Київ: графіки відключень на 15 жовтня\n\n"
        "Через атаку ворога в Дарницькому районі можливі аварійні відключення."
    )
    assert classify(text) == Classification(Kind.TOMORROW_PUBLISHED, Scope.KYIV)


@pytest.mark.parametrize(
    "text",
    [
        "‼️Київ: аварійне відключення на вул. Шевченка через атаку ворога",
        "‼️Київ: аварійні відключення через атаку на Дніпропетровщину",
        "‼️Київ: аварійне відключення біля Шевченківської площі та в Печерську",
    ],
)
def test_bare_names_are_not_districts(text: str) -> None:
    assert classify(text) == Classification(Kind.ATTACK, Scope.KYIV)
