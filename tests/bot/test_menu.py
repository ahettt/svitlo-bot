"""The settings menu: screens, buttons, and what taps and typed values change (no I/O)."""

import re
from dataclasses import replace
from datetime import datetime, time
from typing import Any

import pytest
from aiogram.types import InlineKeyboardMarkup

from svitlo.bot.inputs import InputError
from svitlo.bot.menu import (
    LEGACY_SCREENS,
    AddressOp,
    AddrOp,
    Applied,
    Context,
    Input,
    Menu,
    Problem,
    Screen,
    Upgraded,
    address_line,
    apply,
    apply_input,
    render,
    render_name_problem,
    render_problem,
    upgrade,
)
from svitlo.bot.render import address_name_html, render_preview, style_for, tagged
from svitlo.bot.texts import RU, UK, Texts, tx
from svitlo.bot.texts import RU as texts
from svitlo.lang import LANGS, Lang
from svitlo.storage.repo import (
    MAX_ADDRESSES,
    Address,
    ScheduleMode,
    TomorrowMode,
    UserSettings,
)
from svitlo.timeutil import KYIV


def ru(**fields: Any) -> UserSettings:
    """Settings of a Russian user: the Russian texts below are asserted for them."""
    return UserSettings(language="ru", **fields)


DEFAULTS = ru()
ADDRESS = Address(
    chat_id=1,
    street_label="вул. Пчілки Олени",
    house_label="1",
    yasno_street_id_hint=450,
    group_key="57.1",
    bank="left",
    resolved_at=datetime(2026, 10, 13, 8, tzinfo=KYIV),
)
HOME = replace(ADDRESS, id=7)  # the default name («🏠 Дом» in ru), the left bank
WORK = replace(
    ADDRESS,
    id=8,
    position=2,
    name="💼 Работа",
    street_label="вул. Хрещатик",
    house_label="22",
    group_key="1.2",
    bank=None,
    notify=False,
    pin=False,
)
CUSTOM = replace(ADDRESS, id=9, position=3, name='Дача "мами"')
ADDRESSES = (HOME, WORK)  # the primary first
SIX_TIMES = tuple(time(h) for h in (6, 9, 12, 15, 18, 21))
RICH = UserSettings(
    language="ru",
    remind_off=20,
    remind_on=0,
    remind_possible=False,
    schedule_mode=ScheduleMode.SCHEDULED,
    digest_times=SIX_TIMES,
    today_changes=False,
    tomorrow_mode=TomorrowMode.DIGEST,
    show_possible=False,
    notify_emergency=False,
    notify_accident_district=False,
    notify_accident_city=False,
    quiet_start=time(23, 30),
    quiet_end=time(7),
    quiet_emergency_sound=True,
    mark_on="🐱",
    mark_off="🐶",
    mark_possible="🐭",
    schedule_view="outages",
    durations="all",
)

Rows = list[list[tuple[str, Menu]]]


def draw(
    screen: Screen,
    settings: UserSettings = DEFAULTS,
    param: str = "",
    addresses: tuple[Address, ...] = ADDRESSES,
    note: str | None = None,
) -> tuple[str, Rows]:
    """The screen's text and its buttons as (label, unpacked callback) rows."""
    text, markup = render(screen, Context(settings, addresses=addresses, param=param, note=note))
    return text, unpacked(markup)


def unpacked(markup: InlineKeyboardMarkup | None) -> Rows:
    if markup is None:
        return []
    return [[(b.text, Menu.unpack(b.callback_data)) for b in row] for row in markup.inline_keyboard]


def labels(rows: Rows) -> list[str]:
    return [label for row in rows for label, _ in row]


def every_screen() -> list[tuple[Screen, str]]:
    """Each screen with every parameter it takes."""
    params: dict[Screen, list[str]] = {
        Screen.REMIND_PICK: ["off", "on"],
        Screen.MINUTES: [str(h) for h in range(24)],
        Screen.QUIET_END: [str(h * 60) for h in range(24)],
        Screen.INPUT: [kind.value for kind in Input],
        Screen.ACARD: ["7"],
        Screen.ABANK: ["7"],
        Screen.ADEL: ["7"],
        Screen.ANAME: ["7", "new"],
    }
    return [
        (screen, param)
        for screen in Screen
        if screen not in LEGACY_SCREENS
        for param in params.get(screen, [""])
    ]


# --- Layout ---------------------------------------------------------------------

BACKS = [
    (Screen.REMIND, "", Menu(s=Screen.MAIN)),
    (Screen.REMIND_PICK, "off", Menu(s=Screen.REMIND)),
    (Screen.REMIND_PICK, "on", Menu(s=Screen.REMIND)),
    (Screen.SCHEDULE, "", Menu(s=Screen.MAIN)),
    (Screen.MODE, "", Menu(s=Screen.SCHEDULE)),
    (Screen.TIMES, "", Menu(s=Screen.SCHEDULE)),
    (Screen.HOURS, "", Menu(s=Screen.TIMES)),
    (Screen.MINUTES, "7", Menu(s=Screen.HOURS)),
    (Screen.TOMORROW, "", Menu(s=Screen.SCHEDULE)),
    (Screen.ALERTS, "", Menu(s=Screen.MAIN)),
    (Screen.QUIET, "", Menu(s=Screen.MAIN)),
    (Screen.QUIET_START, "", Menu(s=Screen.QUIET)),
    (Screen.QUIET_END, "1380", Menu(s=Screen.QUIET_START)),
    (Screen.LOOK, "", Menu(s=Screen.MAIN)),
    (Screen.MARKS, "", Menu(s=Screen.LOOK)),
    (Screen.RESET, "", Menu(s=Screen.MAIN)),
    (Screen.LANGUAGE, "", Menu(s=Screen.MAIN)),
    (Screen.INPUT, "roff", Menu(s=Screen.REMIND_PICK, v="off")),
    (Screen.INPUT, "ron", Menu(s=Screen.REMIND_PICK, v="on")),
    (Screen.INPUT, "time", Menu(s=Screen.TIMES)),
    (Screen.INPUT, "quiet", Menu(s=Screen.QUIET_START)),
    (Screen.INPUT, "marks", Menu(s=Screen.MARKS)),
    (Screen.ALIST, "", Menu(s=Screen.MAIN)),
    (Screen.ACARD, "7", Menu(s=Screen.ALIST)),
    (Screen.ABANK, "7", Menu(s=Screen.ACARD, v="7")),
    (Screen.ANAME, "7", Menu(s=Screen.ACARD, v="7")),
    (Screen.ANAME, "new", Menu(s=Screen.ALIST)),
    (Screen.ADEL, "7", Menu(s=Screen.ACARD, v="7")),
]


def test_back_buttons_cover_every_screen_but_main_and_close() -> None:
    expected = set(Screen) - {Screen.MAIN, Screen.CLOSE} - LEGACY_SCREENS
    assert {screen for screen, _, _ in BACKS} == expected


@pytest.mark.parametrize(("screen", "param", "parent"), BACKS)
@pytest.mark.parametrize("settings", [DEFAULTS, RICH], ids=["defaults", "rich"])
def test_every_screen_ends_with_back_to_its_parent(
    screen: Screen, param: str, parent: Menu, settings: UserSettings
) -> None:
    _, rows = draw(screen, settings, param)

    assert rows[-1] == [(texts.BTN_BACK, parent)]
    assert labels(rows).count(texts.BTN_BACK) == 1


def test_main_has_a_button_per_section_and_close_has_none() -> None:
    _, rows = draw(Screen.MAIN)

    assert [[(label, data.s) for label, data in row] for row in rows] == [
        [("⏰ Напоминания", Screen.REMIND), ("📅 Графики", Screen.SCHEDULE)],
        [("🚨 Экстренные и аварии", Screen.ALERTS)],
        [("🌙 Тихие часы", Screen.QUIET), ("🎨 Оформление", Screen.LOOK)],
        [("📍 Адреса", Screen.ALIST), ("♻️ Сбросить", Screen.RESET)],
        [("🌐 Мова / Язык", Screen.LANGUAGE)],
        [("✖️ Закрыть", Screen.CLOSE)],
    ]
    assert all(data.a == "" for row in rows for _, data in row)
    text, markup = render(Screen.CLOSE, Context(DEFAULTS, addresses=ADDRESSES))
    assert (text, markup) == (draw(Screen.MAIN)[0], None)


@pytest.mark.parametrize("settings", [DEFAULTS, RICH], ids=["defaults", "rich"])
@pytest.mark.parametrize("addresses", [ADDRESSES, (HOME,), ()], ids=["2", "1", "0"])
def test_every_button_packs_into_64_bytes_with_no_colon_in_a_value(
    settings: UserSettings, addresses: tuple[Address, ...]
) -> None:
    for screen, param in every_screen():
        _, markup = render(screen, Context(settings, addresses=addresses, param=param))
        for row in markup.inline_keyboard if markup else []:
            for button in row:
                packed = button.callback_data
                assert len(packed.encode()) <= 64, packed
                assert packed.count(":") == 3, packed  # prefix, screen, action, value
                assert Menu.unpack(packed).pack() == packed


@pytest.mark.parametrize("settings", [DEFAULTS, RICH], ids=["defaults", "rich"])
@pytest.mark.parametrize("addresses", [ADDRESSES, (HOME,), ()], ids=["2", "1", "0"])
def test_every_offered_button_is_accepted(
    settings: UserSettings, addresses: tuple[Address, ...]
) -> None:
    for screen, param in every_screen():
        _, rows = draw(screen, settings, param, addresses)
        for label, data in (button for row in rows for button in row):
            assert apply(settings, data) is not None, (screen, param, label)


# Letters only the other language has: a string of the wrong language shows one of them.
FOREIGN_LETTERS = {
    "uk": re.compile("[ыэъё]", re.IGNORECASE),
    "ru": re.compile("[іїєґ]", re.IGNORECASE),
}


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("settings", [DEFAULTS, RICH], ids=["defaults", "rich"])
@pytest.mark.parametrize("addresses", [ADDRESSES, ()], ids=["addresses", "no-address"])
def test_every_screen_is_drawn_in_the_settings_language(
    lang: Lang, settings: UserSettings, addresses: tuple[Address, ...]
) -> None:
    settings, t = replace(settings, language=lang), tx(lang)

    for screen, param in every_screen():
        text, markup = render(screen, Context(settings, addresses=addresses, param=param))
        rows = unpacked(markup)
        for row in markup.inline_keyboard if markup else []:
            assert all(len(button.callback_data.encode()) <= 64 for button in row)
        if screen not in (Screen.MAIN, Screen.CLOSE):
            assert rows[-1][0][0] == t.BTN_BACK, screen
        # The language screen and button are bilingual; the address is Ukrainian in both.
        if screen is not Screen.LANGUAGE and not addresses:
            shown = [text, *(label for label in labels(rows) if label != t.BTN_SECTION_LANGUAGE)]
            assert not FOREIGN_LETTERS[lang].search("\n".join(shown)), (screen, param, shown)

    assert draw(Screen.REMIND, settings, addresses=addresses)[0] == t.MENU_REMIND
    assert draw(Screen.MAIN, settings, addresses=addresses)[0].startswith(
        t.MENU_MAIN.format(summary="")
    )


@pytest.mark.parametrize("settings", [UserSettings(), replace(RICH, language=None)])
def test_settings_with_no_language_are_drawn_in_ukrainian(settings: UserSettings) -> None:
    for screen, param in every_screen():
        assert draw(screen, settings, param) == draw(
            screen, replace(settings, language="uk"), param
        ), (screen, param)


def test_a_note_goes_above_the_screen() -> None:
    text, _ = draw(Screen.REMIND, note=texts.INPUT_SAVED)

    assert text == f"{texts.INPUT_SAVED}\n\n{texts.MENU_REMIND}"


# --- The main screen ----------------------------------------------------------


def test_main_sums_up_the_defaults() -> None:
    text, _ = draw(Screen.MAIN, addresses=(ADDRESS,))

    assert text == (
        "⚙️ <b>Настройки</b>\n\n"
        "⏰ Напоминания: за 30 мин до отключения и до включения\n"
        "📅 Графики: сразу\n"
        "🚨 Экстренные и аварии: все вкл\n"
        "🌙 Тихие часы: выкл\n"
        "🎨 Оформление: ✅ ❌ ❔, весь день\n"
        "📍 Адрес: вул. Пчілки Олени, 1 · группа 57.1\n"
        + RU.SUMMARY_LANGUAGE.format(value=Texts.LANG_NAMES["ru"])
    )


def test_main_sums_up_changed_settings() -> None:
    text, _ = draw(Screen.MAIN, RICH, addresses=())

    assert text.split("\n")[2:] == [
        "⏰ Напоминания: за 20 мин до отключения",
        "📅 Графики: по времени (06:00, 09:00, 12:00, 15:00, 18:00, 21:00)",
        "🚨 Экстренные и аварии: выкл",
        "🌙 Тихие часы: 23:30–07:00, экстренные со звуком",
        "🎨 Оформление: 🐱 🐶 🐭, только отключения, длительность у всех",
        "📍 Адрес: не указан",
        RU.SUMMARY_LANGUAGE.format(value=Texts.LANG_NAMES["ru"]),
    ]


@pytest.mark.parametrize("settings", [UserSettings(), UserSettings(language="uk")])
def test_main_names_the_ukrainian_language_last_also_while_none_is_stored(
    settings: UserSettings,
) -> None:
    text, _ = draw(Screen.MAIN, settings)

    assert text.startswith(UK.MENU_MAIN.format(summary=""))
    assert text.split("\n")[-1] == UK.SUMMARY_LANGUAGE.format(value=Texts.LANG_NAMES["uk"])


@pytest.mark.parametrize(
    ("settings", "line"),
    [
        (
            ru(remind_off=15, remind_on=5),
            "за 15 мин до отключения, за 5 мин до включения",
        ),
        (ru(remind_off=0, remind_on=60), "за 60 мин до включения"),
        (ru(remind_off=0, remind_on=0), "выкл"),
    ],
)
def test_main_sums_up_reminders(settings: UserSettings, line: str) -> None:
    text, _ = draw(Screen.MAIN, settings)

    assert f"⏰ Напоминания: {line}\n" in text


@pytest.mark.parametrize(
    ("settings", "line"),
    [
        (ru(schedule_mode=ScheduleMode.SCHEDULED), "по времени (не выбрано)"),
        (
            ru(schedule_mode=ScheduleMode.SCHEDULED, digest_times=(time(7),)),
            "по времени (07:00)",
        ),
        (ru(schedule_mode=ScheduleMode.OFF), "выкл"),
    ],
)
def test_main_sums_up_schedules(settings: UserSettings, line: str) -> None:
    text, _ = draw(Screen.MAIN, settings)

    assert f"📅 Графики: {line}\n" in text


def test_main_lists_the_alerts_that_are_on() -> None:
    text, _ = draw(Screen.MAIN, ru(notify_accident_district=False))

    assert "🚨 Экстренные и аварии: экстренные, аварии по городу\n" in text


def test_main_escapes_the_address() -> None:
    address = replace(ADDRESS, street_label="вул. A&B", group_key="<1>")

    text, _ = draw(Screen.MAIN, addresses=(address,))

    assert text.split("\n")[-2] == "📍 Адрес: вул. A&amp;B, 1 · группа &lt;1&gt;"


def test_main_sums_up_no_address_one_address_or_their_names() -> None:
    lines = {n: draw(Screen.MAIN, addresses=ADDRESSES[:n])[0].split("\n")[-2] for n in (0, 1, 2)}

    assert lines[0] == "📍 Адрес: не указан"
    assert lines[1] == "📍 Адрес: вул. Пчілки Олени, 1 · группа 57.1"  # as before v6
    assert lines[2] == "📍 Адреса: 🏠 Дом, 💼 Работа"  # in position order, the primary first
    custom = (CUSTOM, HOME)
    assert draw(Screen.MAIN, addresses=custom)[0].split("\n")[-2] == RU.SUMMARY_ADDRESSES.format(
        value=f"{address_name_html(CUSTOM.name, RU)}, {RU.ADDRESS_NAME_DEFAULT}"
    )
    uk = draw(Screen.MAIN, UserSettings(language="uk"), addresses=ADDRESSES)[0]
    assert uk.split("\n")[-2] == UK.SUMMARY_ADDRESSES.format(value="🏠 Дім, 💼 Работа")


# --- Reminders ------------------------------------------------------------------


def test_reminders_screen() -> None:
    text, rows = draw(Screen.REMIND)

    assert text == texts.MENU_REMIND
    assert rows[:-1] == [
        [("Перед отключением: 30 мин ›", Menu(s=Screen.REMIND_PICK, v="off"))],
        [("Перед включением: 30 мин ›", Menu(s=Screen.REMIND_PICK, v="on"))],
        [("О возможных ❔: вкл", Menu(s=Screen.REMIND, a="rposs", v="0"))],
    ]


def test_reminders_screen_with_custom_marks_and_no_reminder_before_outages() -> None:
    _, rows = draw(Screen.REMIND, replace(RICH, remind_off=10, remind_on=0))
    assert labels(rows)[:3] == [
        "Перед отключением: 10 мин ›",
        "Перед включением: не напоминать ›",
        "О возможных 🐭: выкл",
    ]

    _, rows = draw(Screen.REMIND, ru(remind_off=0))
    assert "О возможных ❔: вкл" not in labels(rows)  # no reminders before outages at all


def test_reminder_picker_marks_the_current_value() -> None:
    _, rows = draw(Screen.REMIND_PICK, ru(remind_off=15), "off")

    assert labels(rows) == [
        "Не напоминать",
        "5 мин",
        "10 мин",
        "✓ 15 мин",
        "30 мин",
        "60 мин",
        "✏️ Своё",
        texts.BTN_BACK,
    ]
    assert [data for _, data in rows[1]] == [
        Menu(s=Screen.REMIND, a="roff", v=v) for v in ("5", "10", "15")
    ]
    assert rows[-2] == [("✏️ Своё", Menu(s=Screen.INPUT, v="roff"))]


def test_reminder_picker_shows_a_custom_value_and_off() -> None:
    _, rows = draw(Screen.REMIND_PICK, ru(remind_on=20), "on")
    assert rows[-2] == [("✓ ✏️ Своё: 20 мин", Menu(s=Screen.INPUT, v="ron"))]
    assert rows[0] == [("Не напоминать", Menu(s=Screen.REMIND, a="ron", v="0"))]

    _, rows = draw(Screen.REMIND_PICK, ru(remind_on=0), "on")
    assert rows[0] == [("✓ Не напоминать", Menu(s=Screen.REMIND, a="ron", v="0"))]


def test_picking_reminder_minutes() -> None:
    applied = apply(DEFAULTS, Menu(s=Screen.REMIND, a="ron", v="0"))

    assert applied == Applied(
        replace(DEFAULTS, remind_on=0), Screen.REMIND, toast=texts.SETTINGS_SAVED
    )


# --- Schedules ------------------------------------------------------------------


def test_schedule_screen() -> None:
    text, rows = draw(Screen.SCHEDULE)

    assert text == texts.MENU_SCHEDULE
    assert rows[:-1] == [
        [("Как присылать: сразу ›", Menu(s=Screen.MODE))],
        [("График на завтра: сразу ›", Menu(s=Screen.TOMORROW))],
        [("Изменения на сегодня: да", Menu(s=Screen.SCHEDULE, a="today", v="0"))],
        [("Возможные ❔: показывать", Menu(s=Screen.SCHEDULE, a="poss", v="0"))],
        [("🕐 Только по расписанию", Menu(s=Screen.SCHEDULE, a="only"))],
    ]


def test_schedule_screen_when_scheduled() -> None:
    _, rows = draw(Screen.SCHEDULE, RICH)

    assert labels(rows)[:-1] == [
        "Как присылать: по времени ›",
        "🕐 Время рассылки: 06:00, 09:00, 12:00… ›",
        "График на завтра: в рассылку ›",
        "Изменения на сегодня: нет",
        "Возможные 🐭: скрывать",
        "✓ 🕐 Только по расписанию",
    ]
    assert rows[1] == [(labels(rows)[1], Menu(s=Screen.TIMES))]
    _, rows = draw(Screen.SCHEDULE, ru(schedule_mode=ScheduleMode.SCHEDULED))
    assert labels(rows)[1] == "🕐 Время рассылки: не выбрано ›"


def test_mode_picker() -> None:
    text, rows = draw(Screen.MODE)

    assert text == texts.MENU_MODE
    assert rows[0] == [
        ("✓ Сразу", Menu(s=Screen.SCHEDULE, a="mode", v="instant")),
        ("По времени", Menu(s=Screen.SCHEDULE, a="mode", v="scheduled")),
        ("Выкл", Menu(s=Screen.SCHEDULE, a="mode", v="off")),
    ]


def test_scheduled_mode_without_times_opens_the_times() -> None:
    scheduled = Menu(s=Screen.SCHEDULE, a="mode", v="scheduled")

    applied = apply(DEFAULTS, scheduled)
    assert applied.settings.schedule_mode is ScheduleMode.SCHEDULED
    assert applied.screen is Screen.TIMES

    with_times = replace(DEFAULTS, digest_times=(time(21),))
    assert apply(with_times, scheduled).screen is Screen.SCHEDULE
    assert apply(DEFAULTS, Menu(s=Screen.SCHEDULE, a="mode", v="off")).screen is Screen.SCHEDULE


def test_only_scheduled_preset() -> None:
    applied = apply(DEFAULTS, Menu(s=Screen.SCHEDULE, a="only"))

    settings = applied.settings
    assert settings.schedule_mode is ScheduleMode.SCHEDULED
    assert settings.today_changes is False
    assert settings.tomorrow_mode is TomorrowMode.DIGEST
    assert applied.screen is Screen.TIMES  # no times yet: pick some
    with_times = replace(DEFAULTS, digest_times=(time(21, 30),))
    assert apply(with_times, Menu(s=Screen.SCHEDULE, a="only")).screen is Screen.SCHEDULE


def test_times_screen() -> None:
    settings = ru(
        schedule_mode=ScheduleMode.SCHEDULED, digest_times=(time(7), time(12, 5), time(21))
    )

    text, rows = draw(Screen.TIMES, settings)

    assert text == texts.MENU_TIMES.format(count=6)
    assert rows[:-1] == [
        [
            ("❌ 07:00", Menu(s=Screen.TIMES, a="tdel", v="420")),
            ("❌ 12:05", Menu(s=Screen.TIMES, a="tdel", v="725")),
            ("❌ 21:00", Menu(s=Screen.TIMES, a="tdel", v="1260")),
        ],
        [
            ("➕ Добавить", Menu(s=Screen.HOURS)),
            ("✏️ Ввести время", Menu(s=Screen.INPUT, v="time")),
        ],
    ]


def test_times_screen_explains_when_empty_or_unused() -> None:
    text, _ = draw(Screen.TIMES)

    assert text == "\n\n".join(
        [texts.MENU_TIMES.format(count=6), texts.TIMES_EMPTY, texts.TIMES_INACTIVE]
    )


def test_hour_then_five_minute_grid() -> None:
    _, rows = draw(Screen.HOURS)
    assert [len(row) for row in rows] == [6, 6, 6, 6, 1]
    assert rows[1][1] == ("07", Menu(s=Screen.MINUTES, v="7"))

    settings = ru(digest_times=(time(7, 30),))
    _, rows = draw(Screen.MINUTES, settings, "7")
    assert [len(row) for row in rows] == [4, 4, 4, 1]
    assert rows[0][1] == ("07:05", Menu(s=Screen.TIMES, a="tadd", v="425"))
    assert rows[1][2] == ("✓ 07:30", Menu(s=Screen.TIMES, a="tadd", v="450"))


def test_digest_times_are_sorted_without_repeats_and_capped() -> None:
    settings = DEFAULTS
    for minute in ("1260", "420", "420"):
        applied = apply(settings, Menu(s=Screen.TIMES, a="tadd", v=minute))
        assert applied.screen is Screen.TIMES
        settings = applied.settings
    assert settings.digest_times == (time(7), time(21))

    full = replace(DEFAULTS, digest_times=SIX_TIMES)
    refused = apply(full, Menu(s=Screen.TIMES, a="tadd", v="1290"))
    assert refused == Applied(
        full, Screen.TIMES, toast=texts.TIMES_FULL.format(count=6), alert=True
    )
    repeated = apply(full, Menu(s=Screen.TIMES, a="tadd", v="1260"))  # chosen already
    assert (repeated.settings, repeated.alert) == (full, False)
    removed = apply(full, Menu(s=Screen.TIMES, a="tdel", v="360"))
    assert removed.settings.digest_times == SIX_TIMES[1:]
    assert apply(full, Menu(s=Screen.TIMES, a="tdel", v="361")).settings == full


def test_times_screen_offers_no_more_than_six() -> None:
    _, rows = draw(Screen.TIMES, replace(RICH, digest_times=SIX_TIMES))

    assert texts.BTN_TIME_ADD not in labels(rows)
    assert texts.BTN_TIME_TYPE not in labels(rows)
    assert [len(row) for row in rows] == [3, 3, 1]


def test_tomorrow_picker() -> None:
    text, rows = draw(Screen.TOMORROW)

    assert text == texts.MENU_TOMORROW
    assert "позднее время" in text
    assert rows[0] == [
        ("✓ Сразу", Menu(s=Screen.SCHEDULE, a="tmr", v="instant")),
        ("В рассылку", Menu(s=Screen.SCHEDULE, a="tmr", v="digest")),
        ("Не присылать", Menu(s=Screen.SCHEDULE, a="tmr", v="off")),
    ]
    text, _ = draw(Screen.TOMORROW, ru(tomorrow_mode=TomorrowMode.DIGEST))
    assert text.endswith(texts.TOMORROW_INSTANT_FOR_NOW)  # no digests yet
    text, _ = draw(Screen.TOMORROW, RICH)
    assert texts.TOMORROW_INSTANT_FOR_NOW not in text


# --- Alerts -------------------------------------------------------------------------


def test_alerts_screen() -> None:
    text, rows = draw(Screen.ALERTS)

    assert text == texts.MENU_ALERTS
    assert rows[:-1] == [
        [("🚨 Экстренные: вкл", Menu(s=Screen.ALERTS, a="em", v="0"))],
        [("⚠️ Аварии в районе: вкл", Menu(s=Screen.ALERTS, a="accd", v="0"))],
        [("⚠️ Аварии по городу: вкл", Menu(s=Screen.ALERTS, a="accc", v="0"))],
    ]


def test_toggles_set_the_value_they_carry() -> None:
    off = apply(DEFAULTS, Menu(s=Screen.ALERTS, a="accd", v="0"))
    assert off.settings == replace(DEFAULTS, notify_accident_district=False)
    assert (off.screen, off.toast) == (Screen.ALERTS, texts.SETTINGS_SAVED)

    again = apply(off.settings, Menu(s=Screen.ALERTS, a="accd", v="0"))  # a double tap
    assert again.settings == off.settings

    _, rows = draw(Screen.ALERTS, off.settings)
    assert rows[1] == [("⚠️ Аварии в районе: выкл", Menu(s=Screen.ALERTS, a="accd", v="1"))]


@pytest.mark.parametrize(
    ("data", "field"),
    [
        (Menu(s=Screen.REMIND, a="rposs", v="0"), "remind_possible"),
        (Menu(s=Screen.SCHEDULE, a="today", v="0"), "today_changes"),
        (Menu(s=Screen.SCHEDULE, a="poss", v="0"), "show_possible"),
        (Menu(s=Screen.ALERTS, a="em", v="0"), "notify_emergency"),
        (Menu(s=Screen.ALERTS, a="accc", v="0"), "notify_accident_city"),
        (Menu(s=Screen.QUIET, a="qsnd", v="1"), "quiet_emergency_sound"),
    ],
)
def test_each_toggle_sets_its_own_field(data: Menu, field: str) -> None:
    applied = apply(DEFAULTS, data)

    assert applied.settings == replace(DEFAULTS, **{field: data.v == "1"})
    assert applied.screen is data.s


# --- Quiet hours ------------------------------------------------------------------


def test_quiet_screen_without_quiet_hours() -> None:
    text, rows = draw(Screen.QUIET)

    assert text == texts.MENU_QUIET.format(quiet="выкл")
    assert rows[:-1] == [
        [
            ("✓ Выкл", Menu(s=Screen.QUIET, a="q", v="off")),
            ("22–07", Menu(s=Screen.QUIET, a="q", v="22-07")),
            ("23–07", Menu(s=Screen.QUIET, a="q", v="23-07")),
        ],
        [
            ("23–08", Menu(s=Screen.QUIET, a="q", v="23-08")),
            ("00–08", Menu(s=Screen.QUIET, a="q", v="00-08")),
        ],
        [("✏️ Своё время", Menu(s=Screen.QUIET_START))],
    ]


def test_quiet_screen_with_custom_hours_offers_the_sound_toggle() -> None:
    text, rows = draw(Screen.QUIET, RICH)

    assert text == texts.MENU_QUIET.format(quiet="23:30–07:00") + "\n\n" + texts.QUIET_SOUND_HINT
    assert "✓ ✏️ Своё: 23:30–07:00" in labels(rows)
    assert rows[-2] == [("🔔 Экстренные со звуком: вкл", Menu(s=Screen.QUIET, a="qsnd", v="0"))]
    _, rows = draw(Screen.QUIET, ru(quiet_start=time(23), quiet_end=time(7)))
    assert "✓ 23–07" in labels(rows)
    assert "🔔 Экстренные со звуком: выкл" in labels(rows)


def test_quiet_presets() -> None:
    applied = apply(DEFAULTS, Menu(s=Screen.QUIET, a="q", v="00-08"))
    assert (applied.settings.quiet_start, applied.settings.quiet_end) == (time(0), time(8))

    cleared = apply(applied.settings, Menu(s=Screen.QUIET, a="q", v="off"))
    assert (cleared.settings.quiet_start, cleared.settings.quiet_end) == (None, None)


def test_quiet_hours_picked_start_then_end() -> None:
    _, rows = draw(Screen.QUIET_START)
    assert rows[5][3] == ("23:00", Menu(s=Screen.QUIET_END, v="1380"))
    assert rows[-2] == [("✏️ Ввести время", Menu(s=Screen.INPUT, v="quiet"))]

    text, rows = draw(Screen.QUIET_END, param="1380")
    assert text == texts.MENU_QUIET_END.format(start="23:00")
    ends = [data for row in rows[:-1] for _, data in row]
    assert len(ends) == 23  # every hour but the start
    assert Menu(s=Screen.QUIET, a="qset", v="1380-1380") not in ends
    assert rows[1][3] == ("07:00", Menu(s=Screen.QUIET, a="qset", v="1380-420"))

    applied = apply(DEFAULTS, Menu(s=Screen.QUIET, a="qset", v="1380-420"))
    assert (applied.settings.quiet_start, applied.settings.quiet_end) == (time(23), time(7))
    assert applied.screen is Screen.QUIET


def test_quiet_hours_cannot_start_and_end_together() -> None:
    assert apply(DEFAULTS, Menu(s=Screen.QUIET, a="qset", v="1380-1380")) is None
    assert apply_input(DEFAULTS, Input.QUIET, "7:00-07:00") is Problem.SAME


# --- Look -----------------------------------------------------------------------


def test_look_screen_previews_the_users_look() -> None:
    text, rows = draw(Screen.LOOK, RICH)

    assert text == texts.MENU_LOOK.format(preview=render_preview(style_for(RICH)))
    assert rows[:-1] == [
        [("Значки: 🐱 🐶 🐭 ›", Menu(s=Screen.MARKS))],
        [("Вид: только отключения", Menu(s=Screen.LOOK, a="view", v="day"))],
        [("Длительность: у всех", Menu(s=Screen.LOOK, a="dur", v="off"))],
    ]


def test_look_buttons_step_through_their_values() -> None:
    settings = DEFAULTS
    seen = []
    for _ in range(3):
        _, rows = draw(Screen.LOOK, settings)
        label, data = rows[2][0]
        seen.append(label)
        settings = apply(settings, data).settings
    assert seen == ["Длительность: выкл", "Длительность: у отключений", "Длительность: у всех"]
    assert settings.durations == "off"
    _, rows = draw(Screen.LOOK)
    assert rows[1] == [("Вид: весь день", Menu(s=Screen.LOOK, a="view", v="outages"))]


def test_marks_screen_marks_the_current_preset() -> None:
    text, rows = draw(Screen.MARKS)

    assert text == texts.MENU_MARKS
    assert rows[:-1] == [
        [
            ("✓ ✅ ❌ ❔", Menu(s=Screen.LOOK, a="marks", v="check")),
            ("🟢 🔴 🟡", Menu(s=Screen.LOOK, a="marks", v="circle")),
        ],
        [
            ("🟩 🟥 🟨", Menu(s=Screen.LOOK, a="marks", v="square")),
            ("💡 🌑 ❔", Menu(s=Screen.LOOK, a="marks", v="bulb")),
        ],
        [("☀️ 🌙 ❔", Menu(s=Screen.LOOK, a="marks", v="sun"))],
        [("✏️ Свои", Menu(s=Screen.INPUT, v="marks"))],
    ]
    _, rows = draw(Screen.MARKS, RICH)
    assert rows[-2] == [("✓ ✏️ Свои: 🐱 🐶 🐭", Menu(s=Screen.INPUT, v="marks"))]
    assert not any(label.startswith("✓") for label in labels(rows[:3]))


def test_mark_presets_store_only_marks_that_differ_from_the_default() -> None:
    bulb = apply(RICH, Menu(s=Screen.LOOK, a="marks", v="bulb")).settings
    assert (bulb.mark_on, bulb.mark_off, bulb.mark_possible) == ("💡", "🌑", None)

    check = apply(RICH, Menu(s=Screen.LOOK, a="marks", v="check"))
    assert (check.settings.mark_on, check.settings.mark_off, check.settings.mark_possible) == (
        None,
        None,
        None,
    )
    assert check.screen is Screen.LOOK


# --- Reset, input prompts ---------------------------------------------------------


def test_reset_asks_first_then_restores_the_defaults() -> None:
    text, rows = draw(Screen.RESET, RICH)
    assert text == texts.MENU_RESET
    assert rows[0] == [("♻️ Да, сбросить", Menu(s=Screen.MAIN, a="reset"))]

    applied = apply(RICH, Menu(s=Screen.MAIN, a="reset"))

    assert applied == Applied(ru(), Screen.MAIN, toast=texts.SETTINGS_RESET)


def test_navigation_keeps_the_settings() -> None:
    applied = apply(RICH, Menu(s=Screen.MINUTES, v="21"))

    assert applied == Applied(RICH, Screen.MINUTES, "21")


@pytest.mark.parametrize("kind", list(Input))
def test_input_screens_show_the_prompt(kind: Input) -> None:
    text, rows = draw(Screen.INPUT, param=kind.value)

    assert text == texts.INPUT_PROMPT[kind].format(min=3, max=240, count=6)
    assert len(rows) == 1  # back only


def test_input_problem_repeats_the_prompt_with_back() -> None:
    text, markup = render_problem(Input.REMIND_ON, InputError.OUT_OF_RANGE, texts)

    assert text == "⚠️ Можно от 3 до 240 минут.\n\n" + texts.INPUT_PROMPT["ron"].format(
        min=3, max=240
    )
    assert unpacked(markup) == [[(texts.BTN_BACK, Menu(s=Screen.REMIND_PICK, v="on"))]]
    text, _ = render_problem(Input.TIME, Problem.FULL, texts)
    assert text.startswith("⚠️ " + texts.TIMES_FULL.format(count=6) + "\n\n")


def test_input_problem_in_ukrainian() -> None:
    text, markup = render_problem(Input.REMIND_ON, InputError.OUT_OF_RANGE, UK)

    assert text == UK.INPUT_FAILED.format(
        error=UK.INPUT_ERROR["out_of_range"].format(min=3, max=240),
        prompt=UK.INPUT_PROMPT["ron"].format(min=3, max=240),
    )
    assert unpacked(markup) == [[(UK.BTN_BACK, Menu(s=Screen.REMIND_PICK, v="on"))]]
    text, _ = render_problem(Input.TIME, Problem.FULL, UK)
    assert text.startswith("⚠️ " + UK.TIMES_FULL.format(count=6) + "\n\n")


# --- 📍 Addresses (v6) --------------------------------------------------------


def test_address_list_screen() -> None:
    text, rows = draw(Screen.ALIST)

    assert address_line(HOME, RU) == "<b>🏠 Дом</b> — вул. Пчілки Олени, 1 · группа 57.1"
    assert text == (
        "📍 <b>Адреса (2 из 5)</b>\n\n"
        + address_line(HOME, RU)
        + " ⭐\n"
        + "<b>💼 Работа</b> — вул. Хрещатик, 22 · группа 1.2 🔕"
    )
    assert rows == [
        [("🏠 Дом ⭐ ›", Menu(s=Screen.ACARD, v="7"))],
        [("💼 Работа 🔕 ›", Menu(s=Screen.ACARD, v="8"))],
        [("➕ Добавить адрес", Menu(s=Screen.ALIST, a="aadd"))],
        [(RU.BTN_BACK, Menu(s=Screen.MAIN))],
    ]


def test_address_list_offers_adding_until_full() -> None:
    text, rows = draw(Screen.ALIST, addresses=())
    assert text == RU.MENU_ADDRESSES_EMPTY
    assert rows == [
        [("✏️ Указать адрес", Menu(s=Screen.ALIST, a="aadd"))],
        [(RU.BTN_BACK, Menu(s=Screen.MAIN))],
    ]

    many = tuple(replace(HOME, id=i, position=i, name=f"Адрес {i}") for i in range(1, 6))
    for n in range(1, MAX_ADDRESSES):
        text, rows = draw(Screen.ALIST, addresses=many[:n])
        assert text.startswith(f"📍 <b>Адреса ({n} из 5)</b>\n\n")
        assert len(rows) == n + 2
        assert rows[-2] == [(RU.BTN_ADDRESS_ADD, Menu(s=Screen.ALIST, a="aadd"))]
    text, rows = draw(Screen.ALIST, addresses=many)
    assert text.startswith("📍 <b>Адреса (5 из 5)</b>\n\n")
    assert len(rows) == 6  # the five addresses and back
    assert RU.BTN_ADDRESS_ADD not in labels(rows)
    assert RU.BTN_ADDRESS_SET not in labels(rows)

    text, rows = draw(Screen.ALIST, addresses=(HOME,))  # a single address shows no ⭐
    assert text == RU.MENU_ADDRESSES.format(count=1, limit=5, items=address_line(HOME, RU))
    assert rows[0] == [("🏠 Дом ›", Menu(s=Screen.ACARD, v="7"))]


def test_address_card() -> None:
    text, rows = draw(Screen.ACARD, param="7")
    assert text == (
        "<b>🏠 Дом</b>\n\n📍 вул. Пчілки Олени, 1\nГруппа: <b>57.1</b>\n🗺 Берег: левый"
        "\n\n" + RU.ADDRESS_PRIMARY_NOTE
    )
    assert rows == [
        [("✏️ Название ›", Menu(s=Screen.ANAME, v="7"))],
        [(RU.BTN_CHANGE_ADDRESS, Menu(s=Screen.ACARD, a="aedit", v="7"))],
        [("🗺 Берег: левый ›", Menu(s=Screen.ABANK, v="7"))],
        [("🔔 Уведомления: вкл", Menu(s=Screen.ACARD, a="anot", v="7-0"))],
        [("📌 Закреплять: вкл", Menu(s=Screen.ACARD, a="apin", v="7-0"))],
        [("🗑 Удалить ›", Menu(s=Screen.ADEL, v="7"))],
        [(RU.BTN_BACK, Menu(s=Screen.ALIST))],
    ]

    text, rows = draw(Screen.ACARD, param="8")
    assert text == (
        "<b>💼 Работа</b>\n\n📍 вул. Хрещатик, 22\nГруппа: <b>1.2</b>\n🗺 Берег: не указан"
        "\n\n" + RU.ADDRESS_MUTED_NOTE
    )
    assert rows[:-1] == [
        [("✏️ Название ›", Menu(s=Screen.ANAME, v="8"))],
        [(RU.BTN_CHANGE_ADDRESS, Menu(s=Screen.ACARD, a="aedit", v="8"))],
        [("🗺 Берег: не указан ›", Menu(s=Screen.ABANK, v="8"))],
        [("🔔 Уведомления: выкл", Menu(s=Screen.ACARD, a="anot", v="8-1"))],
        [("📌 Закреплять: выкл", Menu(s=Screen.ACARD, a="apin", v="8-1"))],
        [("⭐ Сделать основным", Menu(s=Screen.ACARD, a="aprim", v="8"))],
        [("🗑 Удалить ›", Menu(s=Screen.ADEL, v="8"))],
    ]

    text, rows = draw(Screen.ACARD, param="7", addresses=(HOME,))  # the only address
    assert text.endswith("🗺 Берег: левый")
    assert RU.BTN_ADDRESS_PRIMARY not in labels(rows)
    assert rows[-2] == [("🗑 Удалить ›", Menu(s=Screen.ADEL, v="7"))]

    muted = replace(HOME, notify=False)
    text, _ = draw(Screen.ACARD, param="7", addresses=(muted, WORK))
    assert text.endswith(f"\n\n{RU.ADDRESS_MUTED_NOTE}\n\n{RU.ADDRESS_PRIMARY_NOTE}")


def test_a_custom_name_is_escaped_in_text_but_not_in_buttons() -> None:
    addresses = (HOME, WORK, CUSTOM)
    name = address_name_html(CUSTOM.name, RU)
    assert name == "Дача &quot;мами&quot;"

    text, rows = draw(Screen.ALIST, addresses=addresses)
    assert f"\n<b>{name}</b> — вул. Пчілки Олени, 1 · группа 57.1" in text
    assert rows[2] == [('Дача "мами" ›', Menu(s=Screen.ACARD, v="9"))]
    text, _ = draw(Screen.ACARD, param="9", addresses=addresses)
    assert text.startswith(f"<b>{name}</b>\n\n")
    assert draw(Screen.ANAME, param="9", addresses=addresses)[0] == tagged(RU.NAME_PROMPT, name)
    assert draw(Screen.ABANK, param="9", addresses=addresses)[0] == tagged(RU.MENU_BANK, name)
    text, _ = draw(Screen.ADEL, param="9", addresses=addresses)
    assert text == RU.MENU_ADDRESS_DELETE.format(name=name)


def test_address_line_escapes_the_address_and_marks_a_muted_one() -> None:
    address = replace(WORK, street_label="вул. A&B", group_key="<1>")

    assert address_line(address, RU) == (
        "<b>💼 Работа</b> — вул. A&amp;B, 22 · группа &lt;1&gt; 🔕"
    )
    assert address_line(replace(address, notify=True), UK) == UK.ADDRESS_ITEM.format(
        name="💼 Работа", address="вул. A&amp;B, 22", group="&lt;1&gt;"
    )


def test_name_screen() -> None:
    text, rows = draw(Screen.ANAME, param="7")
    assert text == tagged(RU.NAME_PROMPT, "🏠 Дом")
    assert rows == [[(RU.BTN_BACK, Menu(s=Screen.ACARD, v="7"))]]

    text, rows = draw(Screen.ANAME, param="new")
    assert text == RU.NAME_PROMPT_NEW
    assert rows == [[(RU.BTN_BACK, Menu(s=Screen.ALIST))]]


def test_delete_confirmation() -> None:
    text, rows = draw(Screen.ADEL, param="8")
    assert text == RU.MENU_ADDRESS_DELETE.format(name="💼 Работа")
    assert rows == [
        [("🗑 Да, удалить", Menu(s=Screen.ADEL, a="adrm", v="8"))],
        [(RU.BTN_BACK, Menu(s=Screen.ACARD, v="8"))],
    ]

    text, rows = draw(Screen.ADEL, param="7", addresses=(HOME,))  # the last address
    assert text == RU.MENU_ADDRESS_DELETE_LAST.format(name="🏠 Дом")
    assert rows[0] == [("🗑 Да, удалить", Menu(s=Screen.ADEL, a="adrm", v="7"))]


def test_address_bank_picker() -> None:
    text, rows = draw(Screen.ABANK, param="7")
    assert text == tagged(RU.MENU_BANK, address_name_html(HOME.name, RU))
    assert rows == [
        [
            ("✓ Левый", Menu(s=Screen.ABANK, a="abnk", v="7-left")),
            ("Правый", Menu(s=Screen.ABANK, a="abnk", v="7-right")),
            ("Не знаю", Menu(s=Screen.ABANK, a="abnk", v="7-unknown")),
        ],
        [(RU.BTN_BACK, Menu(s=Screen.ACARD, v="7"))],
    ]

    _, rows = draw(Screen.ABANK, param="8")  # no bank
    assert labels(rows)[:3] == ["Левый", "Правый", "✓ Не знаю"]
    text, _ = draw(Screen.ABANK, param="7", addresses=(HOME,))  # one address: no tag
    assert text == RU.MENU_BANK


@pytest.mark.parametrize("screen", [Screen.ACARD, Screen.ABANK, Screen.ADEL, Screen.ANAME])
@pytest.mark.parametrize("param", ["99", "abc", "", "07"])
def test_an_unknown_or_foreign_id_draws_the_list(screen: Screen, param: str) -> None:
    assert draw(screen, param=param) == draw(Screen.ALIST)
    assert draw(screen, param=param, note="✅") == draw(Screen.ALIST, note="✅")
    assert draw(screen, param="7", addresses=()) == draw(Screen.ALIST, addresses=())


def test_context_find() -> None:
    ctx = Context(DEFAULTS, addresses=ADDRESSES)

    assert ctx.find("7") is HOME
    assert ctx.find("8") is WORK
    for param in ("07", "abc", "new", "", "99", "-7", "7 ", "7٠"):
        assert ctx.find(param) is None, param
    assert Context(DEFAULTS).find("7") is None


@pytest.mark.parametrize(
    ("data", "applied"),
    [
        (
            Menu(s=Screen.ALIST, a="aadd"),
            Applied(RICH, Screen.ANAME, "new", address=AddressOp(AddrOp.ADD)),
        ),
        (
            Menu(s=Screen.ACARD, a="aedit", v="7"),
            Applied(RICH, Screen.ACARD, "7", address=AddressOp(AddrOp.EDIT, 7)),
        ),
        (
            Menu(s=Screen.ACARD, a="aprim", v="8"),
            Applied(
                RICH,
                Screen.ACARD,
                "8",
                toast=RU.ADDRESS_PRIMARY_SET,
                address=AddressOp(AddrOp.PRIMARY, 8),
            ),
        ),
        (
            Menu(s=Screen.ACARD, a="anot", v="7-0"),
            Applied(
                RICH,
                Screen.ACARD,
                "7",
                toast=RU.SETTINGS_SAVED,
                address=AddressOp(AddrOp.NOTIFY, 7, "0"),
            ),
        ),
        (
            Menu(s=Screen.ACARD, a="anot", v="8-1"),
            Applied(
                RICH,
                Screen.ACARD,
                "8",
                toast=RU.SETTINGS_SAVED,
                address=AddressOp(AddrOp.NOTIFY, 8, "1"),
            ),
        ),
        (
            Menu(s=Screen.ACARD, a="apin", v="7-0"),
            Applied(
                RICH,
                Screen.ACARD,
                "7",
                toast=RU.SETTINGS_SAVED,
                address=AddressOp(AddrOp.PIN, 7, "0"),
            ),
        ),
        (
            Menu(s=Screen.ACARD, a="apin", v="8-1"),
            Applied(
                RICH,
                Screen.ACARD,
                "8",
                toast=RU.SETTINGS_SAVED,
                address=AddressOp(AddrOp.PIN, 8, "1"),
            ),
        ),
        *(
            (
                Menu(s=Screen.ABANK, a="abnk", v=f"7-{bank}"),
                Applied(
                    RICH,
                    Screen.ACARD,
                    "7",
                    toast=RU.BANK_SAVED,
                    address=AddressOp(AddrOp.BANK, 7, bank),
                ),
            )
            for bank in ("left", "right", "unknown")
        ),
        (
            Menu(s=Screen.ADEL, a="adrm", v="7"),
            Applied(
                RICH, Screen.ALIST, toast=RU.ADDRESS_DELETED, address=AddressOp(AddrOp.DELETE, 7)
            ),
        ),
        (
            Menu(s=Screen.ADEL, a="adrm", v="999999999"),
            Applied(
                RICH,
                Screen.ALIST,
                toast=RU.ADDRESS_DELETED,
                address=AddressOp(AddrOp.DELETE, 999_999_999),
            ),
        ),
    ],
    ids=lambda value: value.pack() if isinstance(value, Menu) else "applied",
)
def test_address_acts_return_an_op_and_keep_the_settings(data: Menu, applied: Applied) -> None:
    result = apply(RICH, data)

    assert result == applied
    assert result.settings is RICH  # nothing for the menu handler to store


@pytest.mark.parametrize(
    ("screen", "param"),
    [
        (Screen.ALIST, ""),
        (Screen.ACARD, "7"),
        (Screen.ABANK, "7"),
        (Screen.ADEL, "999999999"),
        (Screen.ANAME, "7"),
        (Screen.ANAME, "new"),
    ],
)
def test_address_screens_open_with_their_id(screen: Screen, param: str) -> None:
    assert apply(RICH, Menu(s=screen, v=param)) == Applied(RICH, screen, param)


def test_address_buttons_pack_into_64_bytes_with_a_nine_digit_id() -> None:
    big = replace(WORK, id=999_999_999)  # not the primary, so its card offers ⭐ too
    param = str(big.id)
    screens = [
        (Screen.ALIST, ""),
        (Screen.ACARD, param),
        (Screen.ABANK, param),
        (Screen.ADEL, param),
        (Screen.ANAME, param),
        (Screen.ANAME, "new"),
    ]
    acts = set()
    for settings in (DEFAULTS, RICH):
        for screen, value in screens:
            ctx = Context(settings, addresses=(HOME, big), param=value)
            _, markup = render(screen, ctx)
            for button in (button for row in markup.inline_keyboard for button in row):
                packed = button.callback_data
                assert len(packed.encode()) <= 64, packed
                assert packed.count(":") == 3, packed
                data = Menu.unpack(packed)
                assert data.pack() == packed
                assert apply(settings, data) is not None, packed
                acts.add(data.a)
    assert acts == {"", "aadd", "aedit", "aprim", "anot", "apin", "abnk", "adrm"}


@pytest.mark.parametrize("lang", LANGS)
def test_address_screens_follow_the_settings_language(lang: Lang) -> None:
    settings, t = UserSettings(language=lang), tx(lang)
    home = t.ADDRESS_NAME_DEFAULT

    text, rows = draw(Screen.ALIST, settings)
    assert text.startswith(t.MENU_ADDRESSES.format(count=2, limit=MAX_ADDRESSES, items=""))
    assert text.split("\n")[2] == f"{address_line(HOME, t)} {t.PRIMARY_MARK}"
    assert address_line(HOME, t) == t.ADDRESS_ITEM.format(
        name=home, address="вул. Пчілки Олени, 1", group="57.1"
    )
    assert labels(rows) == [
        t.BTN_ADDRESS_OPEN.format(name=f"{home} {t.PRIMARY_MARK}"),
        t.BTN_ADDRESS_OPEN_MUTED.format(name="💼 Работа"),
        t.BTN_ADDRESS_ADD,
        t.BTN_BACK,
    ]
    text, rows = draw(Screen.ACARD, settings, "7")
    assert text == t.MENU_ADDRESS_CARD.format(
        name=home,
        address="вул. Пчілки Олени, 1",
        group="57.1",
        bank=t.BANK_NAMES["left"],
    ) + ("\n\n" + t.ADDRESS_PRIMARY_NOTE)
    assert labels(rows)[:2] == [t.BTN_ADDRESS_RENAME, t.BTN_CHANGE_ADDRESS]
    assert draw(Screen.ANAME, settings, "7")[0] == tagged(t.NAME_PROMPT, home)
    assert draw(Screen.ANAME, settings, "new")[0] == t.NAME_PROMPT_NEW
    assert draw(Screen.ADEL, settings, "7")[0] == t.MENU_ADDRESS_DELETE.format(name=home)
    assert draw(Screen.ABANK, settings, "8")[0] == tagged(t.MENU_BANK, "💼 Работа")
    assert draw(Screen.ALIST, settings, addresses=())[0] == t.MENU_ADDRESSES_EMPTY

    if lang == "uk":  # settings with no language are shown in Ukrainian
        for screen, param in [(Screen.ALIST, ""), (Screen.ACARD, "8"), (Screen.ANAME, "new")]:
            assert draw(screen, UserSettings(), param) == draw(screen, settings, param)


@pytest.mark.parametrize("t", [RU, UK], ids=["ru", "uk"])
@pytest.mark.parametrize("problem", [InputError.NAME_LONG, InputError.NAME_CHARS, Problem.TAKEN])
@pytest.mark.parametrize(
    ("target", "back"),
    [("7", Menu(s=Screen.ACARD, v="7")), ("new", Menu(s=Screen.ALIST))],
)
def test_name_problem_repeats_the_prompt_with_back(
    t: Texts, problem: InputError | Problem, target: str, back: Menu
) -> None:
    text, markup = render_name_problem(target, problem, t)

    assert text == t.INPUT_FAILED.format(error=t.INPUT_ERROR[problem], prompt=t.NAME_PROMPT)
    assert unpacked(markup) == [[(t.BTN_BACK, back)]]


def test_name_problem_in_russian() -> None:
    text, _ = render_name_problem("7", Problem.TAKEN, RU)

    assert text == "⚠️ Такое название уже есть у другого адреса.\n\n" + RU.NAME_PROMPT


# --- v3 address buttons ---------------------------------------------------------

NONE: tuple[Address, ...] = ()
ONE = (HOME,)
ASK = Menu(s=Screen.ADDRESS, a="ask")
PIN_OFF = Menu(s=Screen.SCHEDULE, a="pin", v="0")

UPGRADES = [
    *(
        (Menu(s=Screen.ADDRESS), addresses, Upgraded(Menu(s=Screen.ALIST)))
        for addresses in (NONE, ONE, ADDRESSES)
    ),
    (ASK, NONE, Upgraded(Menu(s=Screen.ALIST, a="aadd"))),
    (ASK, ONE, Upgraded(Menu(s=Screen.ACARD, a="aedit", v="7"))),
    (ASK, ADDRESSES, Upgraded(Menu(s=Screen.ALIST), RU.MENU_UPDATED)),
    *(
        row
        for bank in ("left", "right", "unknown")
        for row in (
            (
                Menu(s=Screen.ADDRESS, a="bank", v=bank),
                NONE,
                Upgraded(None, RU.ADDRESS_NEEDED, alert=True),
            ),
            (
                Menu(s=Screen.ADDRESS, a="bank", v=bank),
                ONE,
                Upgraded(Menu(s=Screen.ABANK, a="abnk", v=f"7-{bank}")),
            ),
            (
                Menu(s=Screen.ADDRESS, a="bank", v=bank),
                ADDRESSES,
                Upgraded(Menu(s=Screen.ALIST), RU.CHOOSE_ADDRESS_FIRST, alert=True),
            ),
        )
    ),
    (Menu(s=Screen.BANK), NONE, Upgraded(Menu(s=Screen.ALIST))),
    (Menu(s=Screen.BANK), ONE, Upgraded(Menu(s=Screen.ABANK, v="7"))),
    (Menu(s=Screen.BANK), ADDRESSES, Upgraded(Menu(s=Screen.ALIST))),
    (PIN_OFF, NONE, Upgraded(Menu(s=Screen.ALIST), RU.MENU_UPDATED)),
    (PIN_OFF, ONE, Upgraded(Menu(s=Screen.ACARD, a="apin", v="7-0"))),
    (
        Menu(s=Screen.SCHEDULE, a="pin", v="1"),
        ONE,
        Upgraded(Menu(s=Screen.ACARD, a="apin", v="7-1")),
    ),
    (PIN_OFF, ADDRESSES, Upgraded(Menu(s=Screen.ALIST), RU.MENU_UPDATED)),
]


def _upgrade_id(data: Menu, addresses: tuple[Address, ...]) -> str:
    return f"{data.pack()}-{len(addresses)}"


@pytest.mark.parametrize(
    ("data", "addresses", "upgraded"),
    UPGRADES,
    ids=[_upgrade_id(data, addresses) for data, addresses, _ in UPGRADES],
)
def test_upgrade_maps_plan3_address_buttons(
    data: Menu, addresses: tuple[Address, ...], upgraded: Upgraded
) -> None:
    assert upgrade(DEFAULTS, data, addresses) == upgraded
    assert upgrade(RICH, data, list(addresses)) == upgraded  # any sequence


@pytest.mark.parametrize(
    ("data", "addresses", "upgraded"),
    [row for row in UPGRADES if row[2].data is not None],
    ids=[_upgrade_id(data, addresses) for data, addresses, up in UPGRADES if up.data is not None],
)
def test_upgraded_taps_are_accepted(
    data: Menu, addresses: tuple[Address, ...], upgraded: Upgraded
) -> None:
    applied = apply(DEFAULTS, upgraded.data)

    assert applied is not None
    assert applied.settings is DEFAULTS
    if addresses == ONE and data != Menu(s=Screen.ADDRESS):  # acts on the only address
        target = applied.address.address_id if applied.address else int(applied.param)
        assert target == HOME.id


@pytest.mark.parametrize(
    "data",
    [
        Menu(s=Screen.REMIND),
        Menu(s=Screen.ACARD, v="7"),
        Menu(s=Screen.ADDRESS, a="bank", v="middle"),
        Menu(s=Screen.ADDRESS, a="bank"),
        Menu(s=Screen.ADDRESS, v="x"),
        Menu(s=Screen.ADDRESS, a="ask", v="1"),
        Menu(s=Screen.ADDRESS, a="nope"),
        Menu(s=Screen.BANK, v="left"),
        Menu(s=Screen.BANK, a="bank", v="left"),
        Menu(s=Screen.SCHEDULE, a="pin", v="2"),
        Menu(s=Screen.SCHEDULE, a="today", v="0"),
        Menu(s=Screen.SCHEDULE),
    ],
    ids=lambda data: data.pack(),
)
@pytest.mark.parametrize("addresses", [NONE, ONE, ADDRESSES], ids=["0", "1", "2"])
def test_upgrade_leaves_other_taps_alone(data: Menu, addresses: tuple[Address, ...]) -> None:
    assert upgrade(DEFAULTS, data, addresses) is None


@pytest.mark.parametrize("settings", [UserSettings(language="uk"), UserSettings()])
def test_upgrade_toasts_follow_the_settings_language(settings: UserSettings) -> None:
    bank = Menu(s=Screen.ADDRESS, a="bank", v="left")

    assert upgrade(settings, ASK, ADDRESSES) == Upgraded(Menu(s=Screen.ALIST), UK.MENU_UPDATED)
    assert upgrade(settings, bank, NONE) == Upgraded(None, UK.ADDRESS_NEEDED, alert=True)
    assert upgrade(settings, bank, ADDRESSES) == Upgraded(
        Menu(s=Screen.ALIST), UK.CHOOSE_ADDRESS_FIRST, alert=True
    )
    assert upgrade(settings, PIN_OFF, ADDRESSES) == Upgraded(Menu(s=Screen.ALIST), UK.MENU_UPDATED)


# --- Language -----------------------------------------------------------------------


def language_row(chosen: Lang) -> list[tuple[str, Menu]]:
    """The language screen's buttons, each language named in itself, ✓ on `chosen`."""
    return [
        (
            Texts.BTN_CHOSEN.format(label=Texts.LANG_NAMES[lang])
            if lang == chosen
            else Texts.LANG_NAMES[lang],
            Menu(s=Screen.LANGUAGE, a="lang", v=lang),
        )
        for lang in ("uk", "ru")
    ]


@pytest.mark.parametrize("settings", [UserSettings(), UserSettings(language="uk")])
def test_language_screen_marks_ukrainian_also_while_none_is_stored(
    settings: UserSettings,
) -> None:
    text, rows = draw(Screen.LANGUAGE, settings)

    assert text == Texts.MENU_LANGUAGE
    assert rows == [language_row("uk"), [(UK.BTN_BACK, Menu(s=Screen.MAIN))]]


def test_language_screen_marks_russian_for_a_russian_user() -> None:
    text, rows = draw(Screen.LANGUAGE, DEFAULTS)

    assert text == Texts.MENU_LANGUAGE
    assert rows == [language_row("ru"), [(RU.BTN_BACK, Menu(s=Screen.MAIN))]]


@pytest.mark.parametrize(("old", "new"), [("uk", "ru"), ("ru", "uk")])
def test_picking_a_language_stores_it_and_answers_in_it(old: Lang, new: Lang) -> None:
    applied = apply(UserSettings(language=old), Menu(s=Screen.LANGUAGE, a="lang", v=new))

    assert applied == Applied(
        UserSettings(language=new), Screen.LANGUAGE, toast=tx(new).SETTINGS_SAVED
    )
    _, rows = draw(applied.screen, applied.settings)
    assert rows == [language_row(new), [(tx(new).BTN_BACK, Menu(s=Screen.MAIN))]]
    text, _ = draw(Screen.MAIN, applied.settings)
    assert text.startswith(tx(new).MENU_MAIN.format(summary=""))
    assert text.endswith(tx(new).SUMMARY_LANGUAGE.format(value=Texts.LANG_NAMES[new]))


def test_picking_a_language_keeps_every_other_setting() -> None:
    assert apply(RICH, Menu(s=Screen.LANGUAGE, a="lang", v="uk")).settings == replace(
        RICH, language="uk"
    )
    assert apply(RICH, Menu(s=Screen.LANGUAGE, a="lang", v="ru")).settings == RICH  # current
    stored = apply(UserSettings(), Menu(s=Screen.LANGUAGE, a="lang", v="uk"))
    assert stored == Applied(UserSettings(language="uk"), Screen.LANGUAGE, toast=UK.SETTINGS_SAVED)


@pytest.mark.parametrize(
    ("settings", "kept"),
    [
        (UserSettings(language="uk", remind_off=5), UserSettings(language="uk")),
        (replace(RICH, language="uk"), UserSettings(language="uk")),
        (UserSettings(remind_off=5), UserSettings()),
    ],
)
def test_reset_keeps_the_language(settings: UserSettings, kept: UserSettings) -> None:
    applied = apply(settings, Menu(s=Screen.MAIN, a="reset"))

    assert applied == Applied(kept, Screen.MAIN, toast=UK.SETTINGS_RESET)


def test_toasts_follow_the_settings_language() -> None:
    full = UserSettings(language="uk", digest_times=SIX_TIMES)
    refused = apply(full, Menu(s=Screen.TIMES, a="tadd", v="1290"))
    assert refused == Applied(full, Screen.TIMES, toast=UK.TIMES_FULL.format(count=6), alert=True)

    uk = UserSettings(language="uk")
    typed = apply_input(uk, Input.REMIND_OFF, "20")
    assert typed == Applied(replace(uk, remind_off=20), Screen.REMIND, toast=UK.SETTINGS_SAVED)
    tapped = apply(UserSettings(), Menu(s=Screen.ALERTS, a="em", v="0"))  # none stored: uk
    assert tapped.toast == UK.SETTINGS_SAVED


# --- Forgeries --------------------------------------------------------------------

FORGED = [
    Menu(s=Screen.MAIN, v="x"),
    Menu(s=Screen.REMIND_PICK),
    Menu(s=Screen.REMIND_PICK, v="both"),
    Menu(s=Screen.MINUTES, v="24"),
    Menu(s=Screen.MINUTES, v="07"),
    Menu(s=Screen.QUIET_END, v="30"),
    Menu(s=Screen.QUIET_END, v="1440"),
    Menu(s=Screen.INPUT, v="password"),
    Menu(s=Screen.REMIND, a="nope"),
    Menu(s=Screen.MAIN, a="roff", v="15"),  # an action from another screen
    Menu(s=Screen.REMIND, a="roff", v="7"),
    Menu(s=Screen.REMIND, a="ron", v="015"),
    Menu(s=Screen.REMIND, a="ron", v="20"),  # typed values only
    Menu(s=Screen.REMIND, a="rposs", v="2"),
    Menu(s=Screen.SCHEDULE, a="mode", v="sometimes"),
    Menu(s=Screen.TIMES, a="tadd", v="421"),  # off the five-minute grid
    Menu(s=Screen.TIMES, a="tadd", v="1440"),
    Menu(s=Screen.TIMES, a="tdel", v="-5"),
    Menu(s=Screen.SCHEDULE, a="tmr", v="later"),
    Menu(s=Screen.SCHEDULE, a="only", v="1"),
    Menu(s=Screen.QUIET, a="q", v="21-06"),
    Menu(s=Screen.QUIET, a="qset", v="1350-420"),  # not whole hours
    Menu(s=Screen.QUIET, a="qset", v="1380"),
    Menu(s=Screen.QUIET, a="qset", v="1380-420-60"),
    Menu(s=Screen.LOOK, a="marks", v="hearts"),
    Menu(s=Screen.LOOK, a="view", v="night"),
    Menu(s=Screen.LOOK, a="dur", v="some"),
    Menu(s=Screen.MAIN, a="reset", v="1"),
    # The one-address screens of v3 and the 📅 pin switch only parse now: `upgrade`
    # maps them before `apply`, which refuses them.
    Menu(s=Screen.ADDRESS),
    Menu(s=Screen.ADDRESS, a="ask"),
    Menu(s=Screen.ADDRESS, a="ask", v="1"),
    Menu(s=Screen.ADDRESS, a="bank", v="left"),
    Menu(s=Screen.ADDRESS, a="bank", v="middle"),
    Menu(s=Screen.BANK),
    Menu(s=Screen.SCHEDULE, a="pin", v="0"),
    Menu(s=Screen.SCHEDULE, a="pin", v="1"),
    Menu(s=Screen.ALERTS, a="em", v="yes"),
    Menu(s=Screen.LANGUAGE, v="uk"),  # the screen takes no parameter
    Menu(s=Screen.LANGUAGE, a="lang", v="de"),
    Menu(s=Screen.LANGUAGE, a="lang", v="UK"),
    Menu(s=Screen.LANGUAGE, a="lang"),
    Menu(s=Screen.MAIN, a="lang", v="uk"),
    # Address screens open with canonical ids only (the list with none, a name with "new").
    Menu(s=Screen.ACARD, v="abc"),
    Menu(s=Screen.ACARD, v="0"),
    Menu(s=Screen.ACARD, v="-1"),
    Menu(s=Screen.ACARD, v="017"),
    Menu(s=Screen.ACARD, v="1234567890"),
    Menu(s=Screen.ACARD, v=""),
    Menu(s=Screen.ACARD, v="7٠"),  # a non-ASCII digit, which int() would accept
    Menu(s=Screen.ABANK, v="new"),
    Menu(s=Screen.ALIST, v="7"),
    Menu(s=Screen.ANAME, v="abc"),
    Menu(s=Screen.ANAME, v=""),
    # Address actions with values the menu never offers.
    Menu(s=Screen.ACARD, a="anot", v="7-2"),
    Menu(s=Screen.ACARD, a="anot", v="7"),
    Menu(s=Screen.ACARD, a="anot", v="07-1"),
    Menu(s=Screen.ACARD, a="anot", v="7-1-1"),
    Menu(s=Screen.ACARD, a="apin", v="new-1"),
    Menu(s=Screen.ABANK, a="abnk", v="7-middle"),
    Menu(s=Screen.ABANK, a="abnk", v="-left"),
    Menu(s=Screen.ADEL, a="adrm", v="7-1"),
    Menu(s=Screen.ADEL, a="adrm", v="new"),
    Menu(s=Screen.ALIST, a="aadd", v="1"),
    Menu(s=Screen.ACARD, a="aedit", v="new"),
    Menu(s=Screen.ACARD, a="aprim", v="new"),
    Menu(s=Screen.ACARD, a="aprim", v="07"),
    Menu(s=Screen.ACARD, a="aprim", v="0"),
    # Address actions on a screen other than their own.
    Menu(s=Screen.ALIST, a="adrm", v="7"),
    Menu(s=Screen.ACARD, a="abnk", v="7-left"),
    Menu(s=Screen.MAIN, a="anot", v="7-1"),
    Menu(s=Screen.ALIST, a="aprim", v="7"),
]


@pytest.mark.parametrize("data", FORGED, ids=[d.pack() for d in FORGED])
def test_apply_refuses_what_the_menu_never_offers(data: Menu) -> None:
    assert apply(DEFAULTS, data) is None
    assert apply(RICH, data) is None


# --- Typed values ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "text", "changes", "screen"),
    [
        (Input.REMIND_OFF, "20", {"remind_off": 20}, Screen.REMIND),
        (Input.REMIND_ON, "45 мин", {"remind_on": 45}, Screen.REMIND),
        (Input.TIME, "7:30", {"digest_times": (time(7, 30),)}, Screen.TIMES),
        (Input.TIME, "21", {"digest_times": (time(21),)}, Screen.TIMES),
        (
            Input.QUIET,
            "23:30-7:00",
            {"quiet_start": time(23, 30), "quiet_end": time(7)},
            Screen.QUIET,
        ),
        (Input.QUIET, "22 – 6", {"quiet_start": time(22), "quiet_end": time(6)}, Screen.QUIET),
        (Input.MARKS, "🟢 🔴", {"mark_on": "🟢", "mark_off": "🔴"}, Screen.LOOK),
        (
            Input.MARKS,
            "🟢/🔴/🟡",
            {"mark_on": "🟢", "mark_off": "🔴", "mark_possible": "🟡"},
            Screen.LOOK,
        ),
        (Input.MARKS, "✅ 🔴 ❔", {"mark_off": "🔴"}, Screen.LOOK),
    ],
)
def test_typed_values_are_stored(
    kind: Input, text: str, changes: dict[str, object], screen: Screen
) -> None:
    applied = apply_input(DEFAULTS, kind, text)

    assert isinstance(applied, Applied)
    assert applied.settings == replace(DEFAULTS, **changes)
    assert applied.screen is screen


@pytest.mark.parametrize(
    ("kind", "text", "problem"),
    [
        (Input.REMIND_OFF, "скоро", InputError.NOT_NUMBER),
        (Input.REMIND_ON, "500", InputError.OUT_OF_RANGE),
        (Input.TIME, "25:00", InputError.NOT_TIME),
        (Input.TIME, "24", InputError.NOT_TIME),
        (Input.QUIET, "23:00", InputError.NOT_TIME),
        (Input.QUIET, "поздно-рано", InputError.NOT_TIME),
        (Input.MARKS, "a b", InputError.NOT_EMOJI),
        (Input.MARKS, "🟢", InputError.COUNT),
        (Input.MARKS, "🟢 🟢", InputError.DUPLICATE),
    ],
)
def test_typed_values_are_refused_with_a_reason(kind: Input, text: str, problem: object) -> None:
    assert apply_input(DEFAULTS, kind, text) is problem


def test_a_typed_time_joins_the_list_up_to_six() -> None:
    settings = replace(DEFAULTS, digest_times=(time(21),))
    applied = apply_input(settings, Input.TIME, "07:05")
    assert applied.settings.digest_times == (time(7, 5), time(21))

    full = replace(DEFAULTS, digest_times=SIX_TIMES)
    assert apply_input(full, Input.TIME, "7:30") is Problem.FULL
    assert apply_input(full, Input.TIME, "21:00").settings == full  # chosen already
