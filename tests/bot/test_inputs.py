from datetime import time

import pytest

from svitlo.bot.inputs import (
    MAX_NAME_CHARS,
    InputError,
    name_key,
    parse_marks,
    parse_minutes,
    parse_name,
    parse_time,
)
from svitlo.bot.texts import RU, UK
from svitlo.storage.repo import UserSettings


def test_error_codes() -> None:
    assert [e.value for e in InputError] == [
        "not_number",
        "out_of_range",
        "not_emoji",
        "count",
        "duplicate",
        "too_long",
        "not_time",
        "name_long",
        "name_chars",
    ]


# --- minutes --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "minutes"),
    [
        ("20", 20),
        ("20 мин", 20),
        ("  20 мин  ", 20),
        ("20мин", 20),
        ("20 МИН", 20),
        ("20 мин.", 20),
        ("25 минут", 25),
        ("21 минута", 21),
        ("22 минуты", 22),
        ("20 м", 20),
        ("20 min", 20),
        ("20 хв", 20),
        ("045", 45),
        ("3", 3),
        ("240", 240),
    ],
)
def test_parse_minutes_accepts(text: str, minutes: int) -> None:
    assert parse_minutes(text) == minutes
    assert type(parse_minutes(text)) is int


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("", InputError.NOT_NUMBER),
        ("   ", InputError.NOT_NUMBER),
        ("мин", InputError.NOT_NUMBER),
        ("двадцать", InputError.NOT_NUMBER),
        ("20 часов", InputError.NOT_NUMBER),
        ("20 сек", InputError.NOT_NUMBER),
        ("-5", InputError.NOT_NUMBER),
        ("+5", InputError.NOT_NUMBER),
        ("2.5", InputError.NOT_NUMBER),
        ("20,5", InputError.NOT_NUMBER),
        ("20 30", InputError.NOT_NUMBER),
        ("1e3", InputError.NOT_NUMBER),
        ("0", InputError.OUT_OF_RANGE),
        ("2", InputError.OUT_OF_RANGE),
        ("241", InputError.OUT_OF_RANGE),
        ("1000 мин", InputError.OUT_OF_RANGE),
        ("9" * 5000, InputError.OUT_OF_RANGE),
    ],
)
def test_parse_minutes_rejects(text: str, error: InputError) -> None:
    assert parse_minutes(text) is error


# --- marks ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "marks"),
    [
        ("🟢 🔴", ("🟢", "🔴", None)),
        ("🟢 🔴 🟡", ("🟢", "🔴", "🟡")),
        ("🟢/🔴/🟡", ("🟢", "🔴", "🟡")),
        ("🟢, 🔴", ("🟢", "🔴", None)),
        ("🟢 | 🔴 | 🟡", ("🟢", "🔴", "🟡")),
        ("🟢🔴🟡", ("🟢", "🔴", "🟡")),
        ("  🟢 /  🔴  ", ("🟢", "🔴", None)),
        ("🟢\n🔴", ("🟢", "🔴", None)),
        ("🟢 🔴 ❔", ("🟢", "🔴", "❔")),  # the default possible mark, given explicitly
        ("❔ 🔴 🟡", ("❔", "🔴", "🟡")),
        ("☀️ 🌙", ("☀️", "🌙", None)),  # the variation selector stays
        ("👍🏽 👎🏿", ("👍🏽", "👎🏿", None)),  # skin tones
        ("1️⃣ 2️⃣ 3️⃣", ("1️⃣", "2️⃣", "3️⃣")),  # keycaps
        ("#⃣*⃣", ("#⃣", "*⃣", None)),
        ("🇺🇦 🏳️‍🌈", ("🇺🇦", "🏳️‍🌈", None)),  # a flag and a ZWJ sequence
        ("🇺🇦🇵🇱", ("🇺🇦", "🇵🇱", None)),
        ("👨‍👩‍👧 ✅", ("👨‍👩‍👧", "✅", None)),  # 8 UTF-16 units
        ("■ □", ("■", "□", None)),
        ("● ○ ◐", ("●", "○", "◐")),
        ("✔️ ✖️", ("✔️", "✖️", None)),
        ("©️ ®️", ("©️", "®️", None)),  # text symbols turned emoji by U+FE0F
        ("↔️ ⬛", ("↔️", "⬛", None)),
        ("✅‍ ❌", ("✅", "❌", None)),  # a ZWJ that joins nothing is dropped
    ],
)
def test_parse_marks_accepts(text: str, marks: tuple[str, str, str | None]) -> None:
    assert parse_marks(text) == marks
    on, off, possible = marks
    UserSettings(mark_on=on, mark_off=off, mark_possible=possible)  # always storable


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("a b", InputError.NOT_EMOJI),
        ("вкл выкл", InputError.NOT_EMOJI),
        ("✅ x", InputError.NOT_EMOJI),
        ("✅ :)", InputError.NOT_EMOJI),
        ("© ®", InputError.NOT_EMOJI),  # text symbols without U+FE0F
        ("1 2", InputError.NOT_EMOJI),
        ("1️ 2️", InputError.NOT_EMOJI),  # digits need the keycap
        ("ℹ ✅", InputError.NOT_EMOJI),
        ("→ ←", InputError.NOT_EMOJI),
        ("<b> ✅", InputError.NOT_EMOJI),
        ("<️ ✅", InputError.NOT_EMOJI),  # an HTML special even with U+FE0F
        ("🏻 ✅", InputError.NOT_EMOJI),  # a skin tone alone
        ("️ ✅", InputError.NOT_EMOJI),
        ("‍ ✅", InputError.NOT_EMOJI),
        ("\x00 ✅", InputError.NOT_EMOJI),
        ("✅‍A ❌", InputError.NOT_EMOJI),  # a ZWJ joins symbols only, not letters
        ("", InputError.COUNT),
        ("  ", InputError.COUNT),
        ("/ , |", InputError.COUNT),
        ("✅", InputError.COUNT),
        ("✅ ❌ ❔ 🟢", InputError.COUNT),
        ("👨‍👩‍👧‍👦 ✅", InputError.TOO_LONG),  # 11 UTF-16 units
        ("🏴󠁧󠁢󠁥󠁮󠁧󠁿 ✅", InputError.TOO_LONG),  # 14
        ("✅ ✅", InputError.DUPLICATE),
        ("🟢 🔴 🟢", InputError.DUPLICATE),
        ("☀ ☀️", InputError.DUPLICATE),  # the same symbol, with and without U+FE0F
        ("❔ 🔴", InputError.DUPLICATE),  # two marks keep the default ❔ for possible
        ("🟢 ❔", InputError.DUPLICATE),
        ("❔️ 🔴", InputError.DUPLICATE),
    ],
)
def test_parse_marks_rejects(text: str, error: InputError) -> None:
    assert parse_marks(text) is error


# --- times of day ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "parsed"),
    [
        ("7:05", time(7, 5)),
        ("07:05", time(7, 5)),
        ("0705", time(7, 5)),
        ("7.05", time(7, 5)),
        (" 23:59 ", time(23, 59)),
        ("2359", time(23, 59)),
        ("0:00", time(0, 0)),
        ("00:00", time(0, 0)),
    ],
)
def test_parse_time_accepts(text: str, parsed: time) -> None:
    assert parse_time(text) == parsed


@pytest.mark.parametrize(
    "text",
    [
        "",
        "abc",
        "7",
        "705",
        "07:5",
        "7:5",
        "24:00",
        "2400",
        "25:00",
        "7:60",
        "0760",
        "07:05:00",
        "7-05",
        "07 05",
        "-7:05",
        "7:05 утра",
        "123:45",
    ],
)
def test_parse_time_rejects(text: str) -> None:
    assert parse_time(text) is InputError.NOT_TIME


# --- address names ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("  Дача   мами ", "Дача   мами"),  # stripped outside, kept as typed inside
        ("🏠", "🏠"),
        ("👨\u200d👩\u200d👧", "👨\u200d👩\u200d👧"),  # a ZWJ family: Cf is allowed
        ("A" * 24, "A" * 24),
        ("🏠" * 24, "🏠" * 24),  # 24 code points, 48 UTF-16 units
        ('Мамин "дім"', 'Мамин "дім"'),
        ("a\xa0\xa0b", "a\xa0\xa0b"),
        (UK.ADDRESS_NAME_DEFAULT, UK.ADDRESS_NAME_DEFAULT),
        (RU.ADDRESS_NAME_DEFAULT, RU.ADDRESS_NAME_DEFAULT),
    ],
)
def test_parse_name_accepts(text: str, name: str) -> None:
    assert parse_name(text) == name


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("", InputError.NAME_LONG),
        ("   ", InputError.NAME_LONG),
        ("A" * 25, InputError.NAME_LONG),
        ("🏠" * 25, InputError.NAME_LONG),
        ("a<b", InputError.NAME_CHARS),
        ("a>b", InputError.NAME_CHARS),
        ("a&b", InputError.NAME_CHARS),
        ("Дача & гараж", InputError.NAME_CHARS),
        ("Дім\nРобота", InputError.NAME_CHARS),
        ("Дім\n", InputError.NAME_CHARS),  # the raw text is checked before stripping
        ("a\tb", InputError.NAME_CHARS),
        ("\x00", InputError.NAME_CHARS),
        ("\x7f", InputError.NAME_CHARS),
        ("a\u2028b", InputError.NAME_CHARS),
        ("a\u2029b", InputError.NAME_CHARS),
        ("\ud800", InputError.NAME_CHARS),
    ],
)
def test_parse_name_rejects(text: str, error: InputError) -> None:
    assert parse_name(text) is error


def test_names_are_at_most_24_characters() -> None:
    assert MAX_NAME_CHARS == 24


def test_name_key() -> None:
    assert name_key("  Дім ") == name_key("дім")
    assert name_key("Дача  Мами") == name_key("дача мами")
    assert name_key("Дім") != name_key("Дом")
