import json
import re
from collections.abc import Iterable
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import svitlo.bot.render as render_module
from svitlo.bot.power import MAX_PIN_UNITS
from svitlo.bot.prefs import MARK_PRESETS
from svitlo.bot.render import (
    DEFAULT_STYLE,
    MAX_BODY_UNITS,
    RenderStyle,
    address_name,
    address_name_html,
    format_address,
    length_text,
    name_variants,
    render_day,
    render_day_body,
    render_preview,
    render_schedule_body,
    render_schedule_message,
    style_for,
    tagged,
    utf16_len,
    with_footer,
)
from svitlo.bot.texts import RU, UK, Texts, tx
from svitlo.lang import LANGS
from svitlo.schedule.model import DayStatus, ScheduleDay, SlotState, from_yasno
from svitlo.storage.repo import Address, UserSettings
from svitlo.timeutil import KYIV, SLOTS_PER_DAY

FIXTURES = Path(__file__).parent.parent / "fixtures"
TODAY = date(2026, 10, 13)
TOMORROW = date(2026, 10, 14)
AFTERNOON = datetime(2026, 10, 13, 13, 0, tzinfo=KYIV)
MIDNIGHT = datetime(2026, 10, 13, 0, 0, tzinfo=KYIV)
# «листопада» is the longest uk month name, and a two-digit day the longest date.
NOVEMBER = date(2026, 11, 28)
NOVEMBER_MIDNIGHT = datetime(2026, 11, 28, 0, 0, tzinfo=KYIV)
ONE_DAY = timedelta(days=1)
# The literal expectations below are Russian; DEFAULT_STYLE is Ukrainian.
RU_STYLE = replace(DEFAULT_STYLE, lang="ru")
UK_STYLE = DEFAULT_STYLE
LABEL = "вул. Пчілки Олени, 1"
LONG_LABEL = "вул. " + "Д" * 300
HEAD_TODAY = "<b>📅 Сегодня, 13 октября · группа 57.1</b>\n📍 вул. Пчілки Олени, 1\n\n"
HEAD_TODAY_NO_ADDRESS = "<b>📅 Сегодня, 13 октября · группа 57.1</b>\n\n"
HEAD_TOMORROW = "<b>📅 Завтра, 14 октября · группа 57.1</b>\n📍 вул. Пчілки Олени, 1\n\n"
HEAD_TOMORROW_NO_ADDRESS = "<b>📅 Завтра, 14 октября · группа 57.1</b>\n\n"
FOOTER_13 = "\n\n<i>Обновлено: 13:00</i>"
EMERGENCY_LINE = "🚨 Экстренные отключения — график сейчас не действует"
PLANNED = "\n\nПлановый график:\n"


def make_day(
    status: DayStatus = DayStatus.SCHEDULE_APPLIES,
    day: date = TODAY,
    off: Iterable[int] = (),
    possible: Iterable[int] = (),
    fill: SlotState = SlotState.ON,
    group: str = "57.1",
) -> ScheduleDay:
    slots = [fill] * SLOTS_PER_DAY
    for i in off:
        slots[i] = SlotState.OFF
    for i in possible:
        slots[i] = SlotState.POSSIBLE
    return ScheduleDay(group, day, status, tuple(slots), "test")


def ru(*marks: str, **fields: Any) -> RenderStyle:
    """A Russian RenderStyle: RenderStyle's positional marks and keyword fields."""
    return RenderStyle(*marks, lang="ru", **fields)


@pytest.fixture(scope="module")
def yasno_days() -> dict[tuple[str, date], ScheduleDay]:
    payload = json.loads((FIXTURES / "yasno_planned_outages.json").read_text(encoding="utf-8"))
    return {(d.group_key, d.day): d for d in from_yasno(payload)}


# --- snapshots per status ------------------------------------------------------


def test_schedule_applies_from_yasno_fixture(yasno_days):
    text = render_day(
        yasno_days[("57.1", TODAY)],
        datetime(2026, 10, 13, 8, 0, tzinfo=KYIV),
        LABEL,
        style=RU_STYLE,
    )
    assert text == (
        HEAD_TODAY
        + "✅ 00:00–09:00\n❌ 09:00–12:30\n✅ 12:30–24:00"
        + "\n\n<i>Обновлено: 08:00</i>"
    )


def test_schedule_applies_shows_every_range_without_past_marks():
    day = make_day(off=[*range(18, 25), *range(32, 39)], possible=[40, 41])
    assert render_day(day, AFTERNOON, LABEL, style=RU_STYLE) == (
        HEAD_TODAY
        + "✅ 00:00–09:00\n❌ 09:00–12:30\n✅ 12:30–16:00\n❌ 16:00–19:30\n"
        + "✅ 19:30–20:00\n❔ 20:00–21:00\n✅ 21:00–24:00"
        + "\n\n❔ — возможное отключение"
        + FOOTER_13
    )


def test_no_outages():
    day = make_day(DayStatus.NO_OUTAGES, day=TOMORROW)
    assert (
        render_day(day, AFTERNOON, LABEL, style=RU_STYLE)
        == HEAD_TOMORROW + "✅ 00:00–24:00" + FOOTER_13
    )


def test_no_outages_renders_like_an_all_on_day():
    no_outages = make_day(DayStatus.NO_OUTAGES)
    all_on = make_day()
    assert render_day_body(no_outages, AFTERNOON, LABEL, style=RU_STYLE) == render_day_body(
        all_on, AFTERNOON, LABEL, style=RU_STYLE
    )
    assert (
        render_day_body(all_on, AFTERNOON, LABEL, style=RU_STYLE) == HEAD_TODAY + "✅ 00:00–24:00"
    )


def test_waiting_from_yasno_fixture(yasno_days):
    day = yasno_days[("57.1", TOMORROW)]
    assert day.status is DayStatus.WAITING
    assert render_day(day, AFTERNOON, LABEL, style=RU_STYLE) == (
        HEAD_TOMORROW + "⏳ График ещё не опубликован" + FOOTER_13
    )


def test_emergency_hides_the_schedule():
    day = make_day(DayStatus.EMERGENCY, off=range(18, 25))
    assert render_day(day, AFTERNOON, LABEL, style=RU_STYLE) == (
        HEAD_TODAY + "🚨 Экстренные отключения — график сейчас не действует" + FOOTER_13
    )


def test_unknown_status():
    day = make_day(DayStatus.UNKNOWN, fill=SlotState.UNKNOWN)
    assert (
        render_day(day, AFTERNOON, LABEL, style=RU_STYLE)
        == HEAD_TODAY + "❓ Нет данных о графике" + FOOTER_13
    )


@pytest.mark.parametrize("status", list(DayStatus))
def test_every_status_renders(status):
    text = render_day(make_day(status, off=range(18, 25)), AFTERNOON, LABEL, style=RU_STYLE)
    assert text.startswith(HEAD_TODAY)
    assert text.endswith(FOOTER_13)


# --- ranges --------------------------------------------------------------------


def test_all_unknown_schedule_applies_day_has_no_data():
    unknown = make_day(fill=SlotState.UNKNOWN)
    assert (
        render_day_body(unknown, AFTERNOON, LABEL, style=RU_STYLE)
        == HEAD_TODAY + "❓ Нет данных о графике"
    )


def test_partly_unknown_day_shows_unknown_ranges():
    day = make_day(off=[0, 1], fill=SlotState.UNKNOWN)
    assert render_day_body(day, AFTERNOON, LABEL, style=RU_STYLE) == (
        HEAD_TODAY + "❌ 00:00–01:00\n❓ 01:00–24:00"
    )


def test_body_is_identical_before_and_after_a_window_ends():
    day = make_day(off=range(18, 25))  # 09:00-12:30
    running = datetime(2026, 10, 13, 12, 29, tzinfo=KYIV)
    ended = datetime(2026, 10, 13, 12, 30, tzinfo=KYIV)
    assert render_day_body(day, running, LABEL, style=RU_STYLE) == render_day_body(
        day, ended, LABEL, style=RU_STYLE
    )
    assert "❌ 09:00–12:30" in render_day_body(day, ended, LABEL, style=RU_STYLE)


def test_end_of_day_window_and_possible_window_at_midnight():
    day = make_day(off=[46, 47], possible=[0, 1])
    assert render_day_body(day, AFTERNOON, LABEL, style=RU_STYLE) == (
        HEAD_TODAY + "❔ 00:00–01:00\n✅ 01:00–23:00\n❌ 23:00–24:00\n\n❔ — возможное отключение"
    )


def test_possible_note_appears_only_with_possible_ranges():
    note = "❔ — возможное отключение"
    assert note not in render_day_body(
        make_day(off=range(18, 25)), AFTERNOON, LABEL, style=RU_STYLE
    )
    assert (
        render_day_body(make_day(possible=[3, 4, 9]), AFTERNOON, LABEL, style=RU_STYLE).count(note)
        == 1
    )


def test_other_days_have_no_relative_label():
    later = make_day(day=date(2026, 10, 15), off=[0])
    assert render_day_body(later, AFTERNOON, style=RU_STYLE).startswith(
        "<b>📅 15 октября · группа 57.1</b>\n\n"
    )
    past = make_day(day=date(2026, 10, 12), off=range(40, 42))
    assert render_day_body(past, AFTERNOON, style=RU_STYLE).endswith(
        "❌ 20:00–21:00\n✅ 21:00–24:00"
    )
    new_year = make_day(day=date(2027, 1, 1))
    assert render_day_body(new_year, AFTERNOON, style=RU_STYLE).startswith(
        "<b>📅 1 января · группа 57.1</b>"
    )


def test_without_address_label():
    assert render_day(make_day(off=[30]), AFTERNOON, style=RU_STYLE) == (
        "<b>📅 Сегодня, 13 октября · группа 57.1</b>\n\n"
        "✅ 00:00–15:00\n❌ 15:00–15:30\n✅ 15:30–24:00" + FOOTER_13
    )


def test_user_and_source_text_is_escaped():
    text = render_day(make_day(group="1<2"), AFTERNOON, 'вул. <b>Тест</b> & "Co"', style=RU_STYLE)
    assert "группа 1&lt;2</b>" in text
    assert "📍 вул. &lt;b&gt;Тест&lt;/b&gt; &amp; &quot;Co&quot;\n" in text


def test_dst_end_day_renders():
    repeated_hour = datetime(2026, 10, 25, 3, 30, fold=1, tzinfo=KYIV)
    day = make_day(day=date(2026, 10, 25), off=[6])  # 03:00-03:30
    text = render_day(day, repeated_hour, LABEL, style=RU_STYLE)
    assert "Сегодня, 25 октября" in text
    assert "❌ 03:00–03:30" in text
    assert text.endswith("<i>Обновлено: 03:30</i>")


def test_utf16_len_counts_what_telegram_counts():
    assert utf16_len("09:00–12:30") == 11
    assert utf16_len("✅❌❔❓") == 4
    assert utf16_len("📅🟢") == 4  # outside the BMP: two units each
    assert utf16_len("☀️") == 2  # the sun and a variation selector


WORST_CASES = {
    "off/on": dict(off=range(0, SLOTS_PER_DAY, 2)),
    "off/possible": dict(off=range(0, SLOTS_PER_DAY, 2), possible=range(1, SLOTS_PER_DAY, 2)),
    "on/possible": dict(possible=range(1, SLOTS_PER_DAY, 2)),
    "possible/unknown": dict(possible=range(0, SLOTS_PER_DAY, 2), fill=SlotState.UNKNOWN),
}


# The longest headers: today (the longest day label) in the month with the longest
# genitive name, «сентября» in ru and «листопада» in uk, on a two-digit day.
WORST_DAYS = {"september": date(2026, 9, 28), "november": NOVEMBER}


def midnight_of(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), KYIV)


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("day", WORST_DAYS.values(), ids=WORST_DAYS.keys())
@pytest.mark.parametrize("runs", WORST_CASES.values(), ids=WORST_CASES.keys())
def test_worst_case_48_alternating_runs_stays_within_1000_chars(runs, day, lang):
    t, style, now = tx(lang), RenderStyle(lang=lang), midnight_of(day)
    worst = make_day(**runs, day=day)
    body = render_day_body(worst, now, LONG_LABEL, style=style)
    text = render_day(worst, now, LONG_LABEL, style=style)
    assert utf16_len(body) <= MAX_BODY_UNITS
    assert utf16_len(text) <= 1000
    lines = text.splitlines()
    when = t.DAY_TODAY.format(
        date=Texts.DATE.format(day=day.day, month=t.MONTHS_GENITIVE[day.month - 1])
    )
    assert lines[0] == t.DAY_HEADER.format(when=when, group="57.1")
    ranges = lines[3 : 3 + SLOTS_PER_DAY]
    assert len(ranges) == SLOTS_PER_DAY
    assert all(re.fullmatch(r"\S+ \d\d:\d\d–\d\d:\d\d", line) for line in ranges)
    assert lines[1].endswith("Д…")


@pytest.mark.parametrize("lang", LANGS)
def test_worst_case_lines(lang):
    style = RenderStyle(lang=lang)
    off_on = make_day(**WORST_CASES["off/on"])
    lines = render_day_body(off_on, AFTERNOON, LABEL, style=style).splitlines()
    assert lines[3] == "❌ 00:00–00:30"
    assert lines[-1] == "✅ 23:30–24:00"
    off_possible = make_day(**WORST_CASES["off/possible"])
    lines = render_day_body(off_possible, AFTERNOON, LABEL, style=style).splitlines()
    assert lines[-3:] == ["❔ 23:30–24:00", "", tx(lang).POSSIBLE_NOTE.format(mark="❔")]


# --- body, footer and address --------------------------------------------------


def test_body_excludes_footer_and_ignores_the_clock_within_a_slot():
    day = make_day(off=range(18, 25))
    at_8 = datetime(2026, 10, 13, 8, 0, tzinfo=KYIV)
    at_805 = datetime(2026, 10, 13, 8, 5, tzinfo=KYIV)
    assert render_day_body(day, at_8, LABEL, style=RU_STYLE) == render_day_body(
        day, at_805, LABEL, style=RU_STYLE
    )
    assert "Обновлено" not in render_day_body(day, at_8, LABEL, style=RU_STYLE)
    body = render_day_body(day, at_805, LABEL, style=RU_STYLE)
    assert render_day(day, at_805, LABEL, style=RU_STYLE) == with_footer(body, at_805, "ru")
    assert with_footer(body, at_805, "ru") == body + "\n\n<i>Обновлено: 08:05</i>"


def test_format_address():
    address = Address(1, "вул. Пчілки Олени", "1", 450, "57.1", None, AFTERNOON)
    assert format_address(address) == LABEL


# --- styles --------------------------------------------------------------------

SAMPLE = dict(off=range(18, 25), possible=[40])  # off 09:00-12:30, possible 20:00-20:30
EIGHT_UNITS = ("🟢🟢🟢🟢", "🔴🔴🔴🔴", "🟡🟡🟡🟡")  # the longest custom marks


def test_default_style_is_the_classic_look():
    assert DEFAULT_STYLE == RenderStyle("✅", "❌", "❔", "❓", "day", "off", True, "uk")
    day = make_day(**SAMPLE)
    assert render_day_body(day, AFTERNOON, LABEL, style=DEFAULT_STYLE) == (
        render_day_body(day, AFTERNOON, LABEL)
    )


@pytest.mark.parametrize("key", ["circle", "square", "bulb", "sun"])
def test_mark_presets(key):
    on, off, possible = MARK_PRESETS[key]
    style = ru(on=on, off=off, possible=possible)
    assert render_day_body(make_day(**SAMPLE), AFTERNOON, LABEL, style=style) == (
        HEAD_TODAY
        + f"{on} 00:00–09:00\n{off} 09:00–12:30\n{on} 12:30–20:00\n"
        + f"{possible} 20:00–20:30\n{on} 20:30–24:00\n\n{possible} — возможное отключение"
    )


def test_circle_marks():
    style = ru(on="🟢", off="🔴", possible="🟡")
    assert render_day_body(make_day(**SAMPLE), AFTERNOON, LABEL, style=style) == (
        HEAD_TODAY
        + "🟢 00:00–09:00\n🔴 09:00–12:30\n🟢 12:30–20:00\n🟡 20:00–20:30\n🟢 20:30–24:00"
        + "\n\n🟡 — возможное отключение"
    )


def test_custom_marks_are_escaped():
    style = ru(on="<b>", off='"', possible="'", unknown="&")
    day = make_day(off=[0], possible=[1])
    day = replace(day, slots=(*day.slots[:2], SlotState.UNKNOWN, *day.slots[3:]))
    assert render_day_body(day, AFTERNOON, style=style).endswith(
        "&quot; 00:00–00:30\n&#x27; 00:30–01:00\n&amp; 01:00–01:30\n&lt;b&gt; 01:30–24:00"
        "\n\n&#x27; — возможное отключение"
    )
    outages = replace(style, view="outages")
    assert render_day_body(make_day(), AFTERNOON, style=outages).endswith(
        "&lt;b&gt; Отключений нет"
    )


def test_outages_view_leaves_out_power_on_ranges():
    style = ru(view="outages")
    day = make_day(off=[*range(18, 25), *range(32, 39)], possible=[40, 41])
    assert render_day_body(day, AFTERNOON, LABEL, style=style) == (
        HEAD_TODAY + "❌ 09:00–12:30\n❌ 16:00–19:30\n❔ 20:00–21:00\n\n❔ — возможное отключение"
    )


def test_outages_view_keeps_unknown_ranges():
    day = make_day(off=[0, 1], fill=SlotState.UNKNOWN)
    assert render_day_body(day, AFTERNOON, LABEL, style=ru(view="outages")) == (
        HEAD_TODAY + "❌ 00:00–01:00\n❓ 01:00–24:00"
    )


@pytest.mark.parametrize("status", [DayStatus.SCHEDULE_APPLIES, DayStatus.NO_OUTAGES])
def test_outages_view_of_a_day_without_outages(status):
    style = ru(on="💡", view="outages")
    assert render_day_body(make_day(status), AFTERNOON, LABEL, style=style) == (
        HEAD_TODAY + "💡 Отключений нет"
    )


def test_hidden_possible_ranges_read_as_power_on_without_the_note():
    style = ru(show_possible=False)
    day = make_day(off=range(18, 25), possible=[40, 41])
    assert render_day_body(day, AFTERNOON, LABEL, style=style) == (
        HEAD_TODAY + "✅ 00:00–09:00\n❌ 09:00–12:30\n✅ 12:30–24:00"
    )
    outages = ru(view="outages", show_possible=False)
    assert render_day_body(make_day(possible=[3, 4]), AFTERNOON, LABEL, style=outages) == (
        HEAD_TODAY + "✅ Отключений нет"
    )


def test_durations_of_outages():
    style = ru(durations="outages")
    assert render_day_body(make_day(**SAMPLE), AFTERNOON, LABEL, style=style) == (
        HEAD_TODAY
        + "✅ 00:00–09:00\n❌ 09:00–12:30 (3,5 ч)\n✅ 12:30–20:00\n"
        + "❔ 20:00–20:30 (30 мин)\n✅ 20:30–24:00\n\n❔ — возможное отключение"
    )


def test_durations_of_every_range():
    style = ru(durations="all")
    assert render_day_body(make_day(**SAMPLE), AFTERNOON, LABEL, style=style) == (
        HEAD_TODAY
        + "✅ 00:00–09:00 (9 ч)\n❌ 09:00–12:30 (3,5 ч)\n✅ 12:30–20:00 (7,5 ч)\n"
        + "❔ 20:00–20:30 (30 мин)\n✅ 20:30–24:00 (3,5 ч)\n\n❔ — возможное отключение"
    )
    no_outages = make_day(DayStatus.NO_OUTAGES)
    assert render_day_body(no_outages, AFTERNOON, style=style).endswith("✅ 00:00–24:00 (24 ч)")
    unknown = make_day(off=[0, 1], fill=SlotState.UNKNOWN)
    assert render_day_body(unknown, AFTERNOON, style=style).endswith(
        "❌ 00:00–01:00 (1 ч)\n❓ 01:00–24:00 (23 ч)"
    )


@pytest.mark.parametrize("t", [UK, RU], ids=["uk", "ru"])
def test_length_text_is_minutes_under_an_hour_else_hours_with_a_decimal_comma(t: Texts) -> None:
    assert length_text(30, t) == t.LENGTH_MINUTES.format(minutes=30)
    assert length_text(60, t) == t.LENGTH_HOURS.format(hours="1")
    assert length_text(210, t) == t.LENGTH_HOURS.format(hours="3,5")
    assert length_text(1440, t) == t.LENGTH_HOURS.format(hours="24")


@pytest.mark.parametrize("status", [DayStatus.WAITING, DayStatus.EMERGENCY, DayStatus.UNKNOWN])
def test_status_lines_ignore_the_style(status):
    style = ru(*EIGHT_UNITS, view="outages", durations="all", show_possible=False)
    day = make_day(status, off=range(18, 25))
    assert render_day_body(day, AFTERNOON, LABEL, style=style) == (
        render_day_body(day, AFTERNOON, LABEL, style=RU_STYLE)
    )
    unknown = make_day(fill=SlotState.UNKNOWN)
    assert render_day_body(unknown, AFTERNOON, LABEL, style=style) == (
        HEAD_TODAY + "❓ Нет данных о графике"
    )


def test_style_for_default_settings_is_the_default_style():
    assert style_for(UserSettings()) == DEFAULT_STYLE


def test_style_for_carries_the_look_settings():
    settings = UserSettings(
        mark_on="🟢",
        mark_off='"',
        schedule_view="outages",
        durations="all",
        show_possible=False,
        language="ru",
    )
    assert style_for(settings) == ru(
        on="🟢",
        off='"',
        possible="❔",
        unknown="❓",
        view="outages",
        durations="all",
        show_possible=False,
    )


def test_preview_shows_a_sample_day():
    assert render_preview(RU_STYLE) == (
        "✅ 00:00–08:00\n❌ 08:00–11:30\n✅ 11:30–18:00\n❔ 18:00–18:30\n✅ 18:30–24:00"
        "\n\n❔ — возможное отключение"
    )


def test_preview_follows_the_style():
    style = ru(on="🟢", off="🔴", possible="🟡", view="outages", durations="outages")
    assert render_preview(style) == (
        "🔴 08:00–11:30 (3,5 ч)\n🟡 18:00–18:30 (30 мин)\n\n🟡 — возможное отключение"
    )
    hidden = ru(durations="all", show_possible=False)
    assert render_preview(hidden) == (
        "✅ 00:00–08:00 (8 ч)\n❌ 08:00–11:30 (3,5 ч)\n✅ 11:30–24:00 (12,5 ч)"
    )


# --- planned schedule during an emergency ---------------------------------------


def emergency_day(day: date = TODAY) -> ScheduleDay:
    return make_day(DayStatus.EMERGENCY, day=day, fill=SlotState.UNKNOWN)  # YASNO sends no slots


def test_emergency_shows_the_planned_schedule():
    planned = make_day(off=range(18, 25))
    assert render_day_body(emergency_day(), AFTERNOON, LABEL, planned=planned, style=RU_STYLE) == (
        HEAD_TODAY + EMERGENCY_LINE + PLANNED + "✅ 00:00–09:00\n❌ 09:00–12:30\n✅ 12:30–24:00"
    )


def test_emergency_planned_schedule_is_styled():
    style = ru(on="🟢", off="🔴", possible="🟡", durations="outages")
    body = render_day_body(
        emergency_day(), AFTERNOON, LABEL, style=style, planned=make_day(**SAMPLE)
    )
    assert body == (
        HEAD_TODAY
        + EMERGENCY_LINE
        + PLANNED
        + "🟢 00:00–09:00\n🔴 09:00–12:30 (3,5 ч)\n🟢 12:30–20:00\n"
        + "🟡 20:00–20:30 (30 мин)\n🟢 20:30–24:00\n\n🟡 — возможное отключение"
    )


def test_emergency_planned_no_outages_day():
    planned = make_day(DayStatus.NO_OUTAGES)
    assert render_day_body(emergency_day(), AFTERNOON, LABEL, planned=planned, style=RU_STYLE) == (
        HEAD_TODAY + EMERGENCY_LINE + PLANNED + "✅ 00:00–24:00"
    )


def test_emergency_without_planned_schedule_shows_the_status_line_only():
    assert (
        render_day_body(emergency_day(), AFTERNOON, LABEL, style=RU_STYLE)
        == HEAD_TODAY + EMERGENCY_LINE
    )


@pytest.mark.parametrize(
    "planned",
    [
        make_day(day=TOMORROW, off=[0]),
        make_day(group="58.1", off=[0]),
        make_day(DayStatus.EMERGENCY, off=[0]),
        make_day(DayStatus.WAITING, fill=SlotState.UNKNOWN),
        make_day(fill=SlotState.UNKNOWN),
    ],
    ids=["another-date", "another-group", "emergency", "waiting", "nothing-known"],
)
def test_planned_schedule_that_does_not_fit_is_ignored(planned):
    assert render_day_body(emergency_day(), AFTERNOON, LABEL, planned=planned, style=RU_STYLE) == (
        HEAD_TODAY + EMERGENCY_LINE
    )


def test_planned_schedule_is_only_for_an_emergency():
    day = make_day(off=range(18, 25))
    planned = make_day(off=[0, 1])
    assert render_day_body(day, AFTERNOON, LABEL, planned=planned, style=RU_STYLE) == (
        render_day_body(day, AFTERNOON, LABEL, style=RU_STYLE)
    )


# --- schedule messages -----------------------------------------------------------


def test_schedule_message_with_today_only():
    today = make_day(off=range(18, 25))
    text = render_schedule_message(
        "⚡ <b>График на сегодня изменился</b>", LABEL, today, None, AFTERNOON, style=RU_STYLE
    )
    assert text == (
        "⚡ <b>График на сегодня изменился</b>\n\n"
        + HEAD_TODAY
        + "✅ 00:00–09:00\n❌ 09:00–12:30\n✅ 12:30–24:00"
        + FOOTER_13
    )
    plain = render_schedule_message(None, LABEL, today, None, AFTERNOON, style=RU_STYLE)
    assert plain == render_day(today, AFTERNOON, LABEL, style=RU_STYLE)
    pinned = render_schedule_message(
        RU.PIN_HEADING_NEUTRAL, LABEL, today, None, AFTERNOON, style=RU_STYLE
    )
    assert pinned == "📅 <b>График</b>\n\n" + plain


def test_schedule_message_puts_today_before_tomorrow():
    today = make_day(off=range(18, 25))
    tomorrow = make_day(day=TOMORROW, off=range(24))
    text = render_schedule_message(
        "📅 <b>Опубликован график на завтра</b>",
        LABEL,
        today,
        tomorrow,
        AFTERNOON,
        style=RU_STYLE,
    )
    assert text == (
        "📅 <b>Опубликован график на завтра</b>\n\n"
        + HEAD_TODAY
        + "✅ 00:00–09:00\n❌ 09:00–12:30\n✅ 12:30–24:00\n\n"
        + HEAD_TOMORROW_NO_ADDRESS
        + "❌ 00:00–12:00\n✅ 12:00–24:00"
        + FOOTER_13
    )


def test_a_tomorrow_notice_puts_tomorrow_first_with_the_address_line():
    today = make_day(off=range(18, 25))
    tomorrow = make_day(day=TOMORROW, off=range(24))
    text = render_schedule_message(
        "📅 <b>Опубликован график на завтра</b>",
        LABEL,
        today,
        tomorrow,
        AFTERNOON,
        style=RU_STYLE,
        tomorrow_first=True,
    )
    assert text == (
        "📅 <b>Опубликован график на завтра</b>\n\n"
        + HEAD_TOMORROW
        + "❌ 00:00–12:00\n✅ 12:00–24:00\n\n"
        + HEAD_TODAY_NO_ADDRESS
        + "✅ 00:00–09:00\n❌ 09:00–12:30\n✅ 12:30–24:00"
        + FOOTER_13
    )


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("heading", [None, "📅 <b>Опубликован график на завтра</b>"])
@pytest.mark.parametrize("tag", [None, "💼 Работа"])
def test_tomorrow_first_reorders_the_same_blocks(lang, heading, tag):
    style = RenderStyle(lang=lang)
    today, tomorrow = make_day(off=range(18, 25)), make_day(day=TOMORROW, off=[0], possible=[1])
    args = (heading, LABEL, today, tomorrow, AFTERNOON)
    top = [heading] if heading else []

    body = render_schedule_body(*args, style=style, tag=tag, tomorrow_first=True)
    default = render_schedule_body(*args, style=style, tag=tag)

    first = render_day_body(tomorrow, AFTERNOON, LABEL, style=style)  # it takes the address
    then = render_day_body(today, AFTERNOON, style=style)
    assert body == tagged("\n\n".join([*top, first, then]), tag)
    assert sorted(body.splitlines()) == sorted(default.splitlines())  # only the order moved
    assert utf16_len(body) == utf16_len(default)
    assert body.count(LABEL) == 1
    tomorrow_at, label_at = body.index(tx(lang).DAY_TOMORROW.format(date="")), body.index(LABEL)
    assert tomorrow_at < label_at < body.index(tx(lang).DAY_TODAY.format(date=""))
    if tag:
        assert body.startswith(tagged(heading or "", tag))  # the name line, then the heading
    message = render_schedule_message(*args, style=style, tag=tag, tomorrow_first=True)
    assert message == with_footer(body, AFTERNOON, lang)  # the footer stays last


@pytest.mark.parametrize("heading", [None, "⚡ <b>График на сегодня изменился</b>"])
def test_tomorrow_first_without_a_tomorrow_changes_nothing(heading):
    args = (heading, LABEL, make_day(off=range(18, 25)), None, AFTERNOON)
    assert render_schedule_body(*args, style=RU_STYLE, tomorrow_first=True) == (
        render_schedule_body(*args, style=RU_STYLE)
    )
    assert render_schedule_message(*args, style=RU_STYLE, tomorrow_first=True) == (
        render_schedule_message(*args, style=RU_STYLE)
    )


def test_tomorrow_first_keeps_each_planned_schedule_with_its_day():
    text = render_schedule_message(
        None,
        LABEL,
        emergency_day(),
        emergency_day(TOMORROW),
        AFTERNOON,
        style=RU_STYLE,
        planned_today=make_day(off=[0]),
        planned_tomorrow=make_day(day=TOMORROW, off=[47]),
        tomorrow_first=True,
    )
    assert text == (
        HEAD_TOMORROW
        + EMERGENCY_LINE
        + PLANNED
        + "✅ 00:00–23:30\n❌ 23:30–24:00\n\n"
        + HEAD_TODAY_NO_ADDRESS
        + EMERGENCY_LINE
        + PLANNED
        + "❌ 00:00–00:30\n✅ 00:30–24:00"
        + FOOTER_13
    )


def test_schedule_message_without_heading_keeps_the_refresh_layout():
    today = make_day(off=range(18, 25))
    tomorrow = make_day(DayStatus.NO_OUTAGES, day=TOMORROW)
    expected = with_footer(
        render_day_body(today, AFTERNOON, LABEL, style=RU_STYLE)
        + "\n\n"
        + render_day_body(tomorrow, AFTERNOON, style=RU_STYLE),
        AFTERNOON,
        "ru",
    )
    text = render_schedule_message(None, LABEL, today, tomorrow, AFTERNOON, style=RU_STYLE)
    assert text == expected


def test_schedule_message_styles_both_days_and_plans_each_emergency():
    style = ru(on="🟢", off="🔴")
    text = render_schedule_message(
        None,
        LABEL,
        emergency_day(),
        emergency_day(TOMORROW),
        AFTERNOON,
        style=style,
        planned_today=make_day(off=[0]),
        planned_tomorrow=make_day(day=TOMORROW, off=[47]),
    )
    assert text == (
        HEAD_TODAY
        + EMERGENCY_LINE
        + PLANNED
        + "🔴 00:00–00:30\n🟢 00:30–24:00\n\n"
        + HEAD_TOMORROW_NO_ADDRESS
        + EMERGENCY_LINE
        + PLANNED
        + "🟢 00:00–23:30\n🔴 23:30–24:00"
        + FOOTER_13
    )


def test_schedule_message_footer_shows_when_the_data_was_fetched():
    fetched = datetime(2026, 10, 13, 12, 45, tzinfo=KYIV)
    text = render_schedule_message(
        None, LABEL, make_day(), None, AFTERNOON, style=RU_STYLE, updated_at=fetched
    )
    assert text == HEAD_TODAY + "✅ 00:00–24:00\n\n<i>Обновлено: 12:45</i>"


def test_schedule_body_is_the_message_without_the_footer():
    today = make_day(off=range(18, 25))
    tomorrow = make_day(day=TOMORROW, off=[0])
    style = ru(durations="all")
    later = AFTERNOON + timedelta(minutes=7)
    body = render_schedule_body("⚡", LABEL, today, tomorrow, AFTERNOON, style=style)
    message = render_schedule_message("⚡", LABEL, today, tomorrow, later, style=style)
    assert message == with_footer(body, later, "ru")
    assert "Обновлено" not in body


# --- length budget ---------------------------------------------------------------

STYLES = {
    "default": RU_STYLE,
    **{key: ru(*marks) for key, marks in MARK_PRESETS.items()},
    "custom": ru(*EIGHT_UNITS),
    "durations": ru(durations="all"),
    "custom-durations": ru(*EIGHT_UNITS, durations="all"),
    "outages-durations": ru(*EIGHT_UNITS, view="outages", durations="all"),
    "hidden-possible": ru(*EIGHT_UNITS, durations="all", show_possible=False),
}


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("worst_day", WORST_DAYS.values(), ids=WORST_DAYS.keys())
@pytest.mark.parametrize("style", STYLES.values(), ids=STYLES.keys())
@pytest.mark.parametrize("runs", WORST_CASES.values(), ids=WORST_CASES.keys())
def test_every_style_keeps_a_day_body_within_the_budget(style, runs, worst_day, lang):
    style, now = replace(style, lang=lang), midnight_of(worst_day)
    day = make_day(**runs, day=worst_day)
    bodies = [
        render_day_body(day, now, LONG_LABEL, style=style),
        render_day_body(emergency_day(worst_day), now, LONG_LABEL, style=style, planned=day),
    ]
    assert all(utf16_len(body) <= MAX_BODY_UNITS <= 1000 for body in bodies)


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("worst_day", WORST_DAYS.values(), ids=WORST_DAYS.keys())
@pytest.mark.parametrize("style", STYLES.values(), ids=STYLES.keys())
@pytest.mark.parametrize("runs", WORST_CASES.values(), ids=WORST_CASES.keys())
def test_tomorrow_first_keeps_each_day_body_within_the_budget(style, runs, worst_day, lang):
    # Tomorrow carries the address line here; today goes below it without one.
    style, now = replace(style, lang=lang), midnight_of(worst_day)
    today, tomorrow = make_day(**runs, day=worst_day), make_day(**runs, day=worst_day + ONE_DAY)
    cases = [
        (today, tomorrow, None, None),
        (emergency_day(worst_day), emergency_day(worst_day + ONE_DAY), today, tomorrow),
    ]
    for shown_today, shown_tomorrow, planned_today, planned_tomorrow in cases:
        first = render_day_body(
            shown_tomorrow, now, LONG_LABEL, style=style, planned=planned_tomorrow
        )
        then = render_day_body(shown_today, now, style=style, planned=planned_today)
        body = render_schedule_body(
            None,
            LONG_LABEL,
            shown_today,
            shown_tomorrow,
            now,
            style=style,
            planned_today=planned_today,
            planned_tomorrow=planned_tomorrow,
            tomorrow_first=True,
        )
        assert body == first + "\n\n" + then
        assert utf16_len(first) <= MAX_BODY_UNITS
        assert utf16_len(then) <= MAX_BODY_UNITS


def test_ladder_keeps_a_style_that_fits():
    style = ru(*EIGHT_UNITS, durations="all")
    body = render_day_body(make_day(**SAMPLE), AFTERNOON, LABEL, style=style)
    assert "🔴🔴🔴🔴 09:00–12:30 (3,5 ч)" in body


def test_ladder_keeps_a_ukrainian_style_that_fits():
    style = RenderStyle(*EIGHT_UNITS, durations="all", lang="uk")
    body = render_day_body(make_day(**SAMPLE), AFTERNOON, LABEL, style=style)
    hours = Texts.DURATION.format(length=UK.LENGTH_HOURS.format(hours="3,5"))
    minutes = Texts.DURATION.format(length=UK.LENGTH_MINUTES.format(minutes=30))
    assert f"🔴🔴🔴🔴 09:00–12:30{hours}" in body
    assert f"🟡🟡🟡🟡 20:00–20:30{minutes}" in body
    assert body.endswith(UK.POSSIBLE_NOTE.format(mark="🟡🟡🟡🟡"))


def test_ladder_drops_durations_before_custom_marks():
    style = ru(on="🟢", off="🔴", durations="all")
    day = make_day(**WORST_CASES["off/on"])
    body = render_day_body(day, MIDNIGHT, LONG_LABEL, style=style)
    assert body == render_day_body(day, MIDNIGHT, LONG_LABEL, style=replace(style, durations="off"))
    assert "🔴 00:00–00:30\n🟢 00:30–01:00\n" in body


def test_ladder_falls_back_to_the_default_marks():
    day = make_day(**WORST_CASES["off/on"])
    style = ru(*EIGHT_UNITS, durations="all")
    assert render_day_body(day, MIDNIGHT, LONG_LABEL, style=style) == (
        render_day_body(day, MIDNIGHT, LONG_LABEL, style=RU_STYLE)
    )
    possible = make_day(**WORST_CASES["off/possible"])
    hidden = ru(*EIGHT_UNITS, show_possible=False)  # the view settings stay
    assert render_day_body(possible, MIDNIGHT, LONG_LABEL, style=hidden) == (
        render_day_body(possible, MIDNIGHT, LONG_LABEL, style=ru(show_possible=False))
    )


def test_ladder_also_covers_the_planned_schedule():
    planned = make_day(**WORST_CASES["off/on"])
    style = ru(*EIGHT_UNITS, durations="all")
    body = render_day_body(emergency_day(), MIDNIGHT, LONG_LABEL, style=style, planned=planned)
    assert body == render_day_body(
        emergency_day(), MIDNIGHT, LONG_LABEL, planned=planned, style=RU_STYLE
    )
    assert "Плановый график:\n❌ 00:00–00:30\n✅ 00:30–01:00\n" in body


def test_ladder_never_raises_when_nothing_fits():
    label = "&" * 300  # escaping makes even the default body too long
    day = make_day(**WORST_CASES["off/possible"])
    style = ru(*EIGHT_UNITS, durations="all")
    body = render_day_body(day, MIDNIGHT, label, style=style)
    assert body == render_day_body(day, MIDNIGHT, label, style=RU_STYLE)
    assert utf16_len(body) > MAX_BODY_UNITS


# --- languages -------------------------------------------------------------------
# Ukrainian is asserted through the catalog (UK.X), never through literals.

CATALOGS = pytest.mark.parametrize("t", [UK, RU], ids=["uk", "ru"])


def dated(t: Texts, day: date) -> str:
    return Texts.DATE.format(day=day.day, month=t.MONTHS_GENITIVE[day.month - 1])


@CATALOGS
def test_a_day_renders_in_the_language_of_its_style(t):
    style = RenderStyle(lang=t.lang)
    text = render_day(make_day(), AFTERNOON, LABEL, style=style)
    today = t.DAY_TODAY.format(date=dated(t, TODAY))
    assert text.startswith(t.DAY_HEADER.format(when=today, group="57.1") + "\n")
    assert text.endswith("\n\n" + t.UPDATED_AT.format(time="13:00"))
    tomorrow = render_day(make_day(day=TOMORROW), AFTERNOON, style=style)
    when = t.DAY_TOMORROW.format(date=dated(t, TOMORROW))
    assert tomorrow.startswith(t.DAY_HEADER.format(when=when, group="57.1") + "\n\n")
    later = render_day_body(make_day(day=date(2026, 11, 2)), AFTERNOON, style=style)
    assert later.startswith(t.DAY_HEADER.format(when=dated(t, date(2026, 11, 2)), group="57.1"))


def test_a_ukrainian_day_starts_with_the_ukrainian_header():
    text = render_day(make_day(), AFTERNOON, LABEL, style=UK_STYLE)
    when = UK.DAY_TODAY.format(date=Texts.DATE.format(day=13, month=UK.MONTHS_GENITIVE[9]))
    assert text.startswith(UK.DAY_HEADER.format(when=when, group="57.1"))
    assert text.endswith(UK.UPDATED_AT.format(time="13:00"))
    assert RU.DAY_TODAY.format(date=dated(RU, TODAY)) not in text


STATUS_KEYS = {
    DayStatus.WAITING: "STATUS_WAITING",
    DayStatus.EMERGENCY: "STATUS_EMERGENCY",
    DayStatus.UNKNOWN: "STATUS_UNKNOWN",
}


@CATALOGS
@pytest.mark.parametrize(("status", "key"), STATUS_KEYS.items(), ids=str)
def test_status_lines_follow_the_language(t, status, key):
    other = RU if t is UK else UK
    day = make_day(status, fill=SlotState.UNKNOWN)
    body = render_day_body(day, AFTERNOON, LABEL, style=RenderStyle(lang=t.lang))
    assert body.endswith("\n\n" + getattr(t, key))
    assert getattr(other, key) not in body


@CATALOGS
def test_a_day_without_data_says_so_in_its_language(t):
    unknown = make_day(fill=SlotState.UNKNOWN)  # the schedule applies, but no slot is known
    body = render_day_body(unknown, AFTERNOON, LABEL, style=RenderStyle(lang=t.lang))
    assert body.endswith("\n\n" + t.STATUS_UNKNOWN)


def test_a_ukrainian_emergency_shows_the_planned_schedule_in_ukrainian():
    planned = make_day(**SAMPLE)
    body = render_day_body(emergency_day(), AFTERNOON, LABEL, style=UK_STYLE, planned=planned)
    _, lines = body.split("\n\n", 1)
    assert lines.startswith(f"{UK.STATUS_EMERGENCY}\n\n{UK.PLANNED_HEADING}\n✅ 00:00–09:00\n")
    assert body.endswith("\n\n" + UK.POSSIBLE_NOTE.format(mark="❔"))
    assert RU.PLANNED_HEADING not in body
    outages = replace(UK_STYLE, view="outages")
    calm = make_day(DayStatus.NO_OUTAGES)
    body = render_day_body(emergency_day(), AFTERNOON, LABEL, style=outages, planned=calm)
    assert body.endswith(f"{UK.PLANNED_HEADING}\n" + UK.NO_OUTAGES_LINE.format(mark="✅"))


def test_ukrainian_durations():
    style = replace(UK_STYLE, durations="all")
    body = render_day_body(make_day(**SAMPLE), AFTERNOON, LABEL, style=style)
    hours = Texts.DURATION.format(length=UK.LENGTH_HOURS.format(hours="3,5"))
    minutes = Texts.DURATION.format(length=UK.LENGTH_MINUTES.format(minutes=30))
    assert f"❌ 09:00–12:30{hours}\n" in body
    assert f"❔ 20:00–20:30{minutes}\n" in body
    assert RU.LENGTH_HOURS.format(hours="3,5") not in body


def test_the_ukrainian_preview():
    assert render_preview(UK_STYLE).endswith("\n\n" + UK.POSSIBLE_NOTE.format(mark="❔"))
    outages = replace(UK_STYLE, view="outages", durations="outages")
    minutes = Texts.DURATION.format(length=UK.LENGTH_MINUTES.format(minutes=30))
    assert f"❔ 18:00–18:30{minutes}\n" in render_preview(outages)


def test_the_footer_is_in_the_given_language():
    body = render_day_body(make_day(), AFTERNOON, LABEL, style=UK_STYLE)
    assert with_footer(body, AFTERNOON, "uk") == body + "\n\n" + UK.UPDATED_AT.format(time="13:00")
    assert with_footer(body, AFTERNOON, "uk") != with_footer(body, AFTERNOON, "ru")


@CATALOGS
def test_a_schedule_message_is_in_the_language_of_its_style(t):
    style = RenderStyle(lang=t.lang)
    today, tomorrow = make_day(off=range(18, 25)), make_day(day=TOMORROW, off=[0])
    text = render_schedule_message(
        t.PIN_HEADING_NEUTRAL, LABEL, today, tomorrow, AFTERNOON, style=style
    )
    assert text.startswith(t.PIN_HEADING_NEUTRAL + "\n\n")
    assert t.DAY_TOMORROW.format(date=dated(t, TOMORROW)) in text
    assert text.endswith("\n\n" + t.UPDATED_AT.format(time="13:00"))


def test_style_for_carries_the_language():
    assert style_for(UserSettings()).lang == "uk"  # not known yet
    assert style_for(UserSettings(language="uk")).lang == "uk"
    assert style_for(UserSettings(language="ru")).lang == "ru"
    # settings._follow_pin refreshes the pin when the style differs, so a switch must.
    assert style_for(UserSettings(language="ru")) != style_for(UserSettings(language="uk"))


def test_the_language_is_kept_by_the_ladder():
    style = RenderStyle(*EIGHT_UNITS, durations="all", lang="uk")
    day = make_day(**WORST_CASES["off/on"])
    body = render_day_body(day, MIDNIGHT, LONG_LABEL, style=style)
    assert body == render_day_body(day, MIDNIGHT, LONG_LABEL, style=UK_STYLE)
    assert body.startswith(
        UK.DAY_HEADER.format(when=UK.DAY_TODAY.format(date=dated(UK, TODAY)), group="57.1")
    )


def test_no_status_text_is_captured_at_import():
    assert not hasattr(render_module, "_STATUS_LINE")


# The only Ukrainian literals: glossary terms fixed by the translation review.


def test_ukrainian_glossary_terms_in_a_day():
    text = render_day(make_day(**SAMPLE), AFTERNOON, style=RenderStyle(lang="uk"))
    assert text.startswith("<b>📅 Сьогодні, 13 жовтня · група 57.1</b>\n\n")
    assert "Оновлено: 13:00" in text.splitlines()[-1]
    body = render_day_body(
        make_day(**SAMPLE), AFTERNOON, style=RenderStyle(lang="uk", durations="all")
    )
    assert "❌ 09:00–12:30 (3,5 год)\n" in body
    assert "❔ 20:00–20:30 (30 хв)\n" in body


# --- address names and the name tag (v6) ---------------------------------------


@CATALOGS
def test_the_default_name_is_in_the_language_of_the_catalog(t):
    assert address_name(None, t) == t.ADDRESS_NAME_DEFAULT
    assert address_name_html(None, t) == t.ADDRESS_NAME_DEFAULT
    assert address_name("Офіс", t) == "Офіс"


def test_a_name_is_escaped_for_html_only():
    assert address_name_html('Дача "Мами"', UK) == "Дача &quot;Мами&quot;"
    assert address_name('Дача "Мами"', UK) == 'Дача "Мами"'


def test_name_variants_are_every_text_a_name_can_show():
    assert name_variants(None) == {UK.ADDRESS_NAME_DEFAULT, RU.ADDRESS_NAME_DEFAULT}
    assert name_variants("Офіс") == {"Офіс"}


def test_tagged_puts_the_name_on_its_own_first_line():
    assert tagged("x", None) == tagged("x", "") == "x"
    assert tagged("x", "💼 Робота") == "<b>💼 Робота</b>\nx"
    assert tagged("x", "💼 Робота") == Texts.ADDRESS_TAG.format(name="💼 Робота") + "\nx"


def test_a_tag_sits_above_the_heading_and_the_footer_stays_last():
    today, tomorrow = make_day(off=range(18, 25)), make_day(day=TOMORROW, off=[0])
    heading, tag = RU.TODAY_CHANGED, "💼 Работа"
    text = render_schedule_message(
        heading, LABEL, today, tomorrow, AFTERNOON, style=RU_STYLE, tag=tag
    )
    untagged = render_schedule_body(heading, LABEL, today, tomorrow, AFTERNOON, style=RU_STYLE)
    assert text.startswith("<b>💼 Работа</b>\n" + heading)
    assert text == tagged(untagged, tag) + FOOTER_13
    body = render_schedule_body(heading, LABEL, today, tomorrow, AFTERNOON, style=RU_STYLE, tag=tag)
    assert body == tagged(untagged, tag)


def test_without_a_heading_the_tag_sits_right_above_the_day_header():
    today, tag = make_day(off=range(18, 25)), "💼 Работа"
    text = render_schedule_message(None, LABEL, today, None, AFTERNOON, style=RU_STYLE, tag=tag)
    assert text == (
        "<b>💼 Работа</b>\n"
        + HEAD_TODAY
        + "✅ 00:00–09:00\n❌ 09:00–12:30\n✅ 12:30–24:00"
        + FOOTER_13
    )


@pytest.mark.parametrize("heading", [None, "⚡ <b>График на сегодня изменился</b>"])
def test_no_tag_renders_byte_identically(heading):
    today, tomorrow = make_day(off=range(18, 25)), make_day(day=TOMORROW, off=[0])
    args = (heading, LABEL, today, tomorrow, AFTERNOON)
    assert render_schedule_body(*args, style=RU_STYLE, tag=None) == render_schedule_body(
        *args, style=RU_STYLE
    )
    assert render_schedule_message(*args, style=RU_STYLE, tag=None) == render_schedule_message(
        *args, style=RU_STYLE
    )


@pytest.mark.parametrize("tomorrow_first", [False, True], ids=["today-first", "tomorrow-first"])
@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("runs", WORST_CASES.values(), ids=WORST_CASES.keys())
def test_a_tagged_worst_case_message_fits_in_a_telegram_message(runs, lang, tomorrow_first):
    # The tag sits outside the day bodies, so only the whole message grows.
    t = tx(lang)
    style = replace(STYLES["custom-durations"], lang=lang)
    tag = address_name_html("🏠" * 24, t)
    heading = t.GROUP_EMERGENCY_ON.format(group="57.1")
    today = make_day(**runs, day=NOVEMBER)
    tomorrow = make_day(**runs, day=NOVEMBER + timedelta(days=1))
    message = render_schedule_message(
        heading,
        LONG_LABEL,
        today,
        tomorrow,
        NOVEMBER_MIDNIGHT,
        style=style,
        tag=tag,
        tomorrow_first=tomorrow_first,
    )
    assert message.startswith(Texts.ADDRESS_TAG.format(name=tag) + "\n" + heading + "\n\n")
    assert utf16_len(message) <= 4096


# --- the DTEK pin line (v9): above the heading, outside the day bodies ----------

POWER_LINE = "🔴 Авария (ДТЭК): света нет, ориентировочно до 14:51"
# A pin line as long as `power.pin_line` ever makes one: power.MAX_PIN_UNITS UTF-16 units.
LONGEST_POWER_LINE = "🔴 " + "Д" * (MAX_PIN_UNITS - 3)


def test_the_power_line_sits_under_the_tag_and_above_the_heading():
    today, tomorrow = make_day(off=range(18, 25)), make_day(day=TOMORROW, off=[0])
    heading, tag = RU.TODAY_CHANGED, "💼 Работа"
    args = (heading, LABEL, today, tomorrow, AFTERNOON)

    body = render_schedule_body(*args, style=RU_STYLE, tag=tag, power_line=POWER_LINE)
    message = render_schedule_message(*args, style=RU_STYLE, tag=tag, power_line=POWER_LINE)

    days = render_schedule_body(None, LABEL, today, tomorrow, AFTERNOON, style=RU_STYLE)
    assert body == f"<b>💼 Работа</b>\n{POWER_LINE}\n{heading}\n\n{days}"
    assert message == with_footer(body, AFTERNOON, "ru")  # the footer stays last


def test_without_a_heading_the_power_line_sits_right_above_the_day_header():
    today = make_day(off=range(18, 25))
    text = render_schedule_message(
        None, LABEL, today, None, AFTERNOON, style=RU_STYLE, power_line=POWER_LINE
    )
    assert text == (
        POWER_LINE
        + "\n\n"
        + HEAD_TODAY
        + "✅ 00:00–09:00\n❌ 09:00–12:30\n✅ 12:30–24:00"
        + FOOTER_13
    )
    tagged_text = render_schedule_message(
        None, LABEL, today, None, AFTERNOON, style=RU_STYLE, tag="💼 Работа", power_line=POWER_LINE
    )
    assert tagged_text == "<b>💼 Работа</b>\n" + text


@pytest.mark.parametrize("tomorrow_first", [False, True], ids=["today-first", "tomorrow-first"])
@pytest.mark.parametrize("heading", [None, "⚡ <b>График на сегодня изменился</b>"])
def test_no_power_line_renders_byte_identically(heading, tomorrow_first):
    today, tomorrow = make_day(off=range(18, 25)), make_day(day=TOMORROW, off=[0])
    args = (heading, LABEL, today, tomorrow, AFTERNOON)
    for empty in (None, ""):
        assert render_schedule_body(
            *args, style=RU_STYLE, tag="💼", tomorrow_first=tomorrow_first, power_line=empty
        ) == render_schedule_body(*args, style=RU_STYLE, tag="💼", tomorrow_first=tomorrow_first)
        assert render_schedule_message(
            *args, style=RU_STYLE, tomorrow_first=tomorrow_first, power_line=empty
        ) == render_schedule_message(*args, style=RU_STYLE, tomorrow_first=tomorrow_first)


@pytest.mark.parametrize("tomorrow_first", [False, True], ids=["today-first", "tomorrow-first"])
@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("runs", WORST_CASES.values(), ids=WORST_CASES.keys())
def test_a_worst_case_message_with_the_power_line_fits_and_keeps_its_day_bodies(
    runs, lang, tomorrow_first
):
    # The pin line sits outside the day bodies: each keeps MAX_BODY_UNITS, only the
    # whole message grows, and it still fits one Telegram message.
    assert utf16_len(LONGEST_POWER_LINE) == MAX_PIN_UNITS
    t = tx(lang)
    style = replace(STYLES["custom-durations"], lang=lang)
    tag = address_name_html("🏠" * 24, t)
    heading = t.GROUP_EMERGENCY_ON.format(group="57.1")
    today = make_day(**runs, day=NOVEMBER)
    tomorrow = make_day(**runs, day=NOVEMBER + timedelta(days=1))
    args = (heading, LONG_LABEL, today, tomorrow, NOVEMBER_MIDNIGHT)

    message = render_schedule_message(
        *args, style=style, tag=tag, tomorrow_first=tomorrow_first, power_line=LONGEST_POWER_LINE
    )
    without = render_schedule_message(*args, style=style, tag=tag, tomorrow_first=tomorrow_first)

    top = Texts.ADDRESS_TAG.format(name=tag) + "\n"
    assert message.startswith(top + LONGEST_POWER_LINE + "\n" + heading + "\n\n")
    assert message == without.replace(top, top + LONGEST_POWER_LINE + "\n", 1)
    first, then = (tomorrow, today) if tomorrow_first else (today, tomorrow)
    for body in (
        render_day_body(first, NOVEMBER_MIDNIGHT, LONG_LABEL, style=style),
        render_day_body(then, NOVEMBER_MIDNIGHT, style=style),
    ):
        assert body in message
        assert utf16_len(body) <= MAX_BODY_UNITS
    assert utf16_len(message) <= 4096
