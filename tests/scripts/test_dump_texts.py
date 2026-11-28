"""scripts/dump_texts.py: every uk/ru text side by side, as users see it, for the review."""

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

from svitlo.bot import render
from svitlo.bot.texts import RU, UK, Texts, Tr
from svitlo.engine import jobs

DUMP_PY = Path(__file__).resolve().parents[2] / "scripts" / "dump_texts.py"
# In catalog order, as the dump lists them.
PAIRS = [name for name, value in vars(Texts).items() if isinstance(value, Tr)]


def _load_dump() -> ModuleType:
    spec = importlib.util.spec_from_file_location("dump_texts", DUMP_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


dump = _load_dump()


@pytest.fixture(scope="module")
def written(tmp_path_factory: pytest.TempPathFactory) -> str:
    out = tmp_path_factory.mktemp("dump") / "dump.md"
    assert dump.main(["--out", str(out)]) == 0
    return out.read_text(encoding="utf-8")


def section(text: str, title: str) -> str:
    """The text of the `## title` section, up to the next `## ` heading."""
    start = text.index(f"\n## {title}\n")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def test_the_dump_lists_every_pair_and_marks_none_unrendered(written: str) -> None:
    listed = re.findall(r"^### (\w+)(.*)$", section(written, dump.ALL_KEYS), re.MULTILINE)
    assert [name for name, _ in listed] == PAIRS
    assert [name for name, rest in listed if dump.NOT_RENDERED in rest] == []
    assert f"{dump.NOT_RENDERED}: none" in written


def test_every_pair_is_rendered_somewhere() -> None:
    result = dump.collect()
    assert result.not_rendered == []
    # BANK_WHY has no call site of its own: the texts that embed it cover it.
    assert "BANK_WHY" not in result.used
    assert {"BANK_SUGGESTED", "BANK_ASK", "MENU_BANK"} <= result.used


def test_the_address_texts_are_shown(written: str) -> None:
    addresses = section(written, dump.ADDRESSES)
    assert "<b>💼 Робота</b>" in addresses  # the name tag, in each language
    assert "<b>💼 Работа</b>" in addresses
    for t in (UK, RU):
        assert t.ADDRESS_NAME_DEFAULT in addresses
        assert t.BTN_ADDRESSES in addresses


def item(text: str, title: str) -> str:
    """The text of the `### title` item, up to the next item or section."""
    start = text.index(f"\n### {title}\n")
    ends = [text.find(mark, start + 1) for mark in ("\n### ", "\n## ")]
    return text[start : min([end for end in ends if end != -1], default=len(text))]


def test_the_statistics_screen_is_gone_and_its_button_is_legacy(written: str) -> None:
    """The statistics screen was removed (2026-10-24). The 📊 label is off the reply
    keyboard, where «💡» took its place; old clients still send it, so the dump shows it
    as a legacy label."""
    assert not hasattr(dump, "STATISTICS")
    assert "\n## Statistics" not in written
    keyboard = item(written, "Reply keyboard")
    legacy = item(written, dump.LEGACY_STATS)
    for t in (UK, RU):
        assert f"[{t.BTN_LIGHT}]  [{t.BTN_SETTINGS}]" in keyboard
        assert t.BTN_STATS not in keyboard
        assert t.BTN_STATS in legacy


def test_the_light_answers_are_shown(written: str) -> None:
    """v9: the «💡» answer of one address (no name line) and of several (each under
    its name, the primary first), with the reply keyboard; and the kill switch's."""
    shown = section(written, dump.LIGHT_ANSWER)
    one = item(shown, "One address")
    several = item(shown, "Two addresses")
    for t in (UK, RU):
        assert t.POWER_PLAN_OFF.split("{")[0] in one
        assert t.ADDRESS_NAME_DEFAULT not in one
        assert f"[{t.BTN_LIGHT}]  [{t.BTN_SETTINGS}]" in one
        assert f"<b>{t.ADDRESS_NAME_DEFAULT}</b>" in several
        assert several.index(f"<b>{t.ADDRESS_NAME_DEFAULT}</b>") < several.index(
            f"<b>{dump.SAMPLE_NAME[t.lang]}</b>"
        )
        assert t.POWER_OUTAGE.split("{")[0] in several
        assert t.POWER_NO_DATA in item(shown, "DTEK off (DTEK_HOUSE_ENABLED=false)")


def test_the_admin_report_is_shown_and_fits(written: str) -> None:
    shown = section(written, dump.ADMIN_REPORT)
    for t in (UK, RU):
        assert t.REPORT_TITLE.split(" · ")[0] in shown
        assert t.REPORT_DOWNTIME.split(":")[0] in shown
        assert t.REPORT_NOW in shown
        # Old outages of the retired alert and Ukrenergo collection still render by name.
        assert t.SOURCE_NAMES["alerts"] in shown
        assert t.SOURCE_NAMES["ukrenergo"] in shown
        assert t.REPORT_TOTALS in shown
        assert t.REPORT_FAILED in shown
        # v8: the DTEK per-house block, a day with the marker, one without rows, totals.
        assert t.REPORT_DTEK["day"].split("\n")[1].split(" · ")[0] in shown
        assert t.REPORT_DTEK["marker"].split(":")[0] in shown
        assert t.REPORT_DTEK["none"] in shown
        assert t.REPORT_DTEK_TOTALS.split(" · ")[0] in shown
        assert t.REPORT_DTEK_TYPES.split(":")[0] in shown
        assert t.REPORT_DTEK_CLASSES["emergency_city"] in shown
        assert t.REPORT_DTEK_PLAN["emergency"] in shown
    assert f"/ {dump.TELEGRAM_MESSAGE_UNITS} UTF-16 units" in shown
    assert dump.OVER_BUDGET not in shown


def test_the_power_status_is_shown(written: str) -> None:
    """v9: every «💡» line, with the pin line where one exists and its length."""
    shown = section(written, dump.POWER_STATUS)
    for t in (UK, RU):
        assert t.POWER_ON in shown
        assert t.POWER_STALE["never"] in shown
        assert t.POWER_STALE["time"].split("{")[0] in shown
        assert t.POWER_PLAN["unknown"] in shown
        for reason in t.POWER_REASONS.values():
            assert reason in shown
    assert shown.count("· pin line:") >= 6  # 4 classes, expired with and without an end
    assert f"/ {dump.power.MAX_PIN_UNITS} UTF-16 units" in shown
    assert dump.OVER_BUDGET not in shown


def test_stale_alerts_are_shown_for_every_source_that_raises_one(written: str) -> None:
    """The watched sources after 30 min, and DTEK's per-house status after an hour."""
    stale = re.findall(r"^### Admin: source stale, (\w+)$", written, re.MULTILINE)
    assert stale == [*jobs.SOURCES, jobs.DTEK_HOUSE_SOURCE]


# Each DTEK_CLOSED key by the title of its dump item, with the {until} and {eta} times that
# item renders; every closing is of the dump's accident, from 10:47.
CLOSINGS = {
    "on": ("Closed, the plan on, at 21:04", None, None),
    "off": ("Closed, the plan off, at 11:30", "12:30", None),
    "possible": ("Closed, a possible outage, at 20:10", "20:30", None),
    "unknown": ("Closed, no schedule for now", None, None),
    "emergency": ("Closed, an emergency day", None, None),
    "stabilization": ("Closed, a scheduled outage in its place, at 15:05", None, "17:30"),
}
NOTICE_CLASSES = ("accident", "planned", "emergency_city", "other")  # every class told of


def block(t: Texts, text: str) -> str:
    """`text` as the dump shows it for `t`'s language: alone in its code block."""
    return f"**{t.lang}**\n\n```\n{text}\n```"


def test_the_dtek_notices_are_shown(written: str) -> None:
    """v9: the notices of DTEK's records, each closing case and each class by its item."""
    shown = section(written, dump.DTEK_NOTICES)
    assert set(CLOSINGS) == set(UK.DTEK_CLOSED)
    assert set(NOTICE_CLASSES) == set(UK.DTEK_CLOSED_WHAT) == set(UK.DTEK_REOPENED_WHAT)
    for t in (UK, RU):
        accident = t.DTEK_CLOSED_WHAT["accident"].format(start="10:47")
        for key, (title, until, eta) in CLOSINGS.items():
            text = t.DTEK_CLOSED[key].format(
                what=accident,
                until=Texts.POWER_UNTIL.format(time=until) if until else "",
                eta=t.POWER_ETA.format(time=eta) if eta else "",
            )
            assert block(t, text) in item(shown, title), (t.lang, key)
        for name in NOTICE_CLASSES:
            reason = dump.power.capitalized(t.POWER_REASONS[name])
            eta = t.POWER_ETA.format(time="14:51")
            opened = t.DTEK_OPENED.format(reason=reason, start="10:47", eta=eta)
            assert block(t, opened) in item(shown, f"Opened: {name}"), (t.lang, name)
            what = t.DTEK_CLOSED_WHAT[name].format(start="10:47")
            closed = t.DTEK_CLOSED["on"].format(what=what, until="", eta="")
            title = CLOSINGS["on"][0] if name == "accident" else f"Closed: {name}, the plan on"
            assert block(t, closed) in item(shown, title), (t.lang, name)
            eta = t.POWER_ETA.format(time="19:35")
            back = t.DTEK_REOPENED.format(what=t.DTEK_REOPENED_WHAT[name], eta=eta)
            assert block(t, back) in item(shown, f"Back after DTEK closed it: {name}"), name


PIN_LINES = {  # DTEK's line of the dump's open accident (10:47-14:51) at 13:00
    "uk": "🔴 Аварія (ДТЕК): світла немає, орієнтовно до 14:51",
    "ru": "🔴 Авария (ДТЭК): света нет, ориентировочно до 14:51",
}


def test_the_pinned_message_with_dtek_s_line_is_shown_next_to_the_plain_one(written: str) -> None:
    """v9: while DTEK has an open accident at the address, its pinned message shows
    DTEK's line above the neutral heading; the review sees that layout in both languages,
    right after the pinned message without it."""
    bodies = section(written, dump.SCHEDULES)
    titles = re.findall(r"^### (.+)$", bodies, re.MULTILINE)
    assert titles.index(dump.PINNED_DTEK) == titles.index(dump.PINNED) + 1
    plain, with_line = item(bodies, dump.PINNED), item(bodies, dump.PINNED_DTEK)
    for t in (UK, RU):
        line = PIN_LINES[t.lang]
        assert f"**{t.lang}**\n\n```\n{line}\n{t.PIN_HEADING_NEUTRAL}\n\n" in with_line
        assert f"**{t.lang}**\n\n```\n{t.PIN_HEADING_NEUTRAL}\n\n" in plain
        assert line not in plain
        # The rest of the message is the plain pinned one.
        rest = with_line.split(f"**{t.lang}**\n\n```\n{line}\n", 1)[1].split("```")[0]
        assert rest == plain.split(f"**{t.lang}**\n\n```\n", 1)[1].split("```")[0]


def test_the_worst_case_bodies_fit(written: str) -> None:
    bodies = section(written, dump.SCHEDULES)
    assert bodies.count("48 alternating runs") == 4
    assert dump.OVER_BUDGET not in written
    assert dump.collect().overflows == []


def test_both_languages_are_shown_side_by_side(written: str) -> None:
    for t in (UK, RU):
        assert t.START in written
        assert t.BTN_REFRESH in written
        assert t.PIN_HEADING_NEUTRAL in written
    assert written.count("**uk**") == written.count("**ru**") > 100


def test_a_body_over_the_budget_is_flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(render, "MAX_BODY_UNITS", 500)  # the ladder gives up, so it shows
    out = tmp_path / "dump.md"
    assert dump.main(["--out", str(out)]) == 1
    assert dump.OVER_BUDGET in out.read_text(encoding="utf-8")


def test_a_pair_no_section_renders_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unused = Tr(uk="нікому", ru="никому")
    unused.__set_name__(Texts, "ZZ_UNUSED")
    monkeypatch.setattr(Texts, "ZZ_UNUSED", unused, raising=False)
    out = tmp_path / "dump.md"
    assert dump.main(["--out", str(out)]) == 1
    text = out.read_text(encoding="utf-8")
    assert f"### ZZ_UNUSED {dump.NOT_RENDERED}" in text
    assert f"{dump.NOT_RENDERED}: ZZ_UNUSED" in text


def test_out_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        dump.main([])
    assert "--out" in capsys.readouterr().err
