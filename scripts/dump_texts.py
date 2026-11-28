r"""Write every UI text in Ukrainian and Russian side by side, as users see it.

The translation review reads this dump:

    uv run python scripts/dump_texts.py --out /path/to/scratch/dump.md

Each item is one message, screen or set of labels: the catalog keys it read, then the uk
and the ru version, each as the text the bot sends (HTML as is), its buttons one row per
line, and notes such as a length. Items come from the real renderers (the settings menu,
schedule messages, the notifier's and the address flow's helpers). Where the bot puts a
text together inside an async send path, the item formats the catalog the same way and
names that function. The dump ends with every catalog pair, leaf by leaf, and marks the
pairs no item read, so nothing escapes the review.

Which keys an item reads is recorded while it renders, by watching every pair read
through a catalog (`Tr.__get__`). The exit status is 1 when a pair was not rendered or a
text is over its length budget; the file is written anyway.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardMarkup

from svitlo.analytics.dtek import NO_PLAN, PLAN_STATES, DtekCounts, DtekDay, DtekTotals
from svitlo.analytics.report import Downtime, Report, ReportDay, render_report
from svitlo.bot import keyboards, menu, power, render
from svitlo.bot.handlers.address import (
    _ask_text,
    _chosen_line,
    _confirmation,
    _refusal_text,
    _saved_text,
)
from svitlo.bot.handlers.light import light_text
from svitlo.bot.handlers.refresh import _refresh_text
from svitlo.bot.inputs import InputError
from svitlo.bot.menu import Act, Context, Input, Menu, Problem, Screen
from svitlo.bot.pinned import ShownDays, address_tag, as_emergency
from svitlo.bot.power import PlanNow
from svitlo.bot.render import RenderStyle, format_address, style_for
from svitlo.bot.services import (
    NEW,
    AddressDuplicate,
    AddressesFull,
    AddressGone,
    GroupCheck,
    GroupStatus,
    NameTaken,
    Refreshed,
    SavedAddress,
)
from svitlo.bot.texts import RU, UK, Texts, Tr
from svitlo.emergency.classifier import Classification, Kind, Scope
from svitlo.emergency.dtek_house import DtekRecord, HouseState, OutageClass, Phase
from svitlo.emergency.state import EmergencyEvent, EventKind
from svitlo.engine.jobs import DTEK_HOUSE_SOURCE, SOURCES
from svitlo.engine.notifier import (
    DtekNews,
    DtekNotice,
    Reminder,
    ReminderKind,
    _accident_text,
    _emergency_text,
    _today_notice,
    _Tomorrow,
    _tomorrow_notice,
    dtek_text,
)
from svitlo.geo.bank import BankLookup, BankStatus
from svitlo.schedule.model import DayStatus, ScheduleDay, SlotState, no_data_day
from svitlo.sources.yasno import House, Street
from svitlo.storage.repo import (
    MAX_ADDRESSES,
    MAX_DIGEST_TIMES,
    Address,
    DtekMatch,
    DtekStatus,
    ScheduleMode,
    TomorrowMode,
    UserSettings,
)
from svitlo.timeutil import KYIV, SLOTS_PER_DAY

ALL_KEYS = "All catalog keys"
SCHEDULES = "Schedule bodies"
PINNED = "The pinned message under the neutral heading"
PINNED_DTEK = "The pinned message while DTEK has an open accident at the address"
ADDRESSES = "Addresses (v6)"
ADMIN_REPORT = "Admin report"
POWER_STATUS = "Power status"
DTEK_NOTICES = "DTEK notices"
LIGHT_ANSWER = "The «💡» answer (/light)"
# v7's «📊 Статистика» button: in no keyboard since 2026-10-24, but old clients' reply
# keyboards still send it; it opens the «💡» answer.
LEGACY_STATS = "Legacy reply button: statistics (old keyboards only)"
NOT_RENDERED = "NOT RENDERED"
OVER_BUDGET = "OVER BUDGET"

MAX_MESSAGE_UNITS = 1000  # a schedule message, footer included
TELEGRAM_MESSAGE_UNITS = 4096  # Telegram's limit for any one message
MAX_ALERT_CHARS = 200  # Telegram cuts callback answers there
MAX_COMMAND_CHARS = 256

# Pairs with no call site of their own: the texts that embed them stand in for them.
EMBEDDED = {"BANK_WHY": ("BANK_SUGGESTED", "BANK_ASK", "MENU_BANK")}

TODAY = date(2026, 10, 13)
TOMORROW = date(2026, 10, 14)
NOW = datetime(2026, 10, 13, 13, 0, tzinfo=KYIV)
# The longest day header: today, a two-digit day, «листопада» (the longest uk month).
WORST_DAY = date(2026, 11, 28)
WORST_NOW = datetime(2026, 11, 28, 0, 0, tzinfo=KYIV)
LONG_LABEL = "вул. " + "Д" * 300  # cut to render.MAX_ADDRESS_CHARS
LONGEST_MARKS = ("🟢🟢🟢🟢", "🔴🔴🔴🔴", "🟡🟡🟡🟡")  # custom marks of MAX_MARK_UNITS each

ADDRESS = Address(1, "вул. Пчілки Олени", "1", 450, "57.1", None, NOW, id=1)
ADDRESS_LEFT = replace(ADDRESS, bank="left")
LABEL = format_address(ADDRESS)
STREETS = (Street(450, "вул. Пчілки Олени"), Street(451, "пров. Пчілки Олени"))
HOUSES = (House(1, "1"), House(2, "1А"), House(3, "3"), House(4, "5/7"))
# A custom address name a user of each language would type.
SAMPLE_NAME = {"uk": "💼 Робота", "ru": "💼 Работа"}
# A custom name with characters that HTML messages escape.
QUOTED_NAME = 'Квартира "мами"'


def _work(t: Texts) -> Address:
    """A second address, named as a user of `t`'s language would, notifications off."""
    return replace(ADDRESS, id=2, position=2, name=SAMPLE_NAME[t.lang], notify=False)


def _two(t: Texts) -> tuple[Address, ...]:
    """The primary (the default name), then `_work`."""
    return (ADDRESS, _work(t))


def _five(t: Texts) -> tuple[Address, ...]:
    """A full list: the primary, `_work`, then three named by their house numbers."""
    rest = tuple(
        replace(ADDRESS, id=n, position=n, house_label=str(n), name=f"№{n}") for n in (3, 4, 5)
    )
    return (*_two(t), *rest)


assert len(_five(UK)) == MAX_ADDRESSES

DEFAULT = UserSettings()
RICH = UserSettings(
    remind_off=20,
    remind_on=45,
    schedule_mode=ScheduleMode.SCHEDULED,
    digest_times=(time(7), time(12, 30), time(18), time(21, 30)),
    today_changes=False,
    tomorrow_mode=TomorrowMode.DIGEST,
    show_possible=False,
    notify_accident_district=False,
    quiet_start=time(23, 30),
    quiet_end=time(7),
    quiet_emergency_sound=True,
    mark_on="💚",
    mark_off="💔",
    mark_possible="💛",
    schedule_view="outages",
    durations="outages",
)
FULL_TIMES = tuple(time(hour) for hour in (6, 9, 12, 15, 18, 21))
assert len(FULL_TIMES) == MAX_DIGEST_TIMES

MENU_SCREENS: tuple[tuple[Screen, str], ...] = (
    (Screen.MAIN, ""),
    (Screen.REMIND, ""),
    (Screen.REMIND_PICK, "off"),
    (Screen.REMIND_PICK, "on"),
    (Screen.SCHEDULE, ""),
    (Screen.MODE, ""),
    (Screen.TIMES, ""),
    (Screen.HOURS, ""),
    (Screen.MINUTES, "7"),
    (Screen.TOMORROW, ""),
    (Screen.ALERTS, ""),
    (Screen.QUIET, ""),
    (Screen.QUIET_START, ""),
    (Screen.QUIET_END, "1380"),
    (Screen.LOOK, ""),
    (Screen.MARKS, ""),
    (Screen.ALIST, ""),
    (Screen.ACARD, "1"),
    (Screen.ABANK, "1"),
    (Screen.ANAME, "1"),
    (Screen.ANAME, "new"),
    (Screen.ADEL, "1"),
    (Screen.RESET, ""),
    *((Screen.INPUT, kind.value) for kind in Input),
    (Screen.CLOSE, ""),
    (Screen.LANGUAGE, ""),
)

Rows = tuple[tuple[str, ...], ...]


@dataclass(frozen=True, slots=True)
class Shown:
    """What one language shows for an item: the text, its button rows and notes."""

    text: str
    rows: Rows = ()
    notes: tuple[str, ...] = ()
    over: bool = False

    def lines(self) -> list[str]:
        out = self.text.split("\n")
        if self.rows:
            out += ["", *("  ".join(f"[{label}]" for label in row) for row in self.rows)]
        if self.notes:
            out += ["", *(f"· {note}" for note in self.notes)]
        return out


@dataclass(slots=True)
class Result:
    """The dump, the pairs its items read, and what is missing or too long."""

    markdown: str
    used: set[str]
    not_rendered: list[str]
    overflows: list[str]


@dataclass(slots=True)
class _Writer:
    lines: list[str] = field(default_factory=list)
    used: set[str] = field(default_factory=set)
    overflows: list[str] = field(default_factory=list)
    seen: dict[tuple[str, Shown, Shown], str] = field(default_factory=dict)

    def section(self, title: str, intro: str = "") -> None:
        self.lines += ["", f"## {title}", ""]
        if intro:
            self.lines += [intro, ""]

    def item(self, title: str, show: Callable[[Texts], Shown], *, group: str = "") -> None:
        """One item: `show` renders it for a catalog. Within a `group`, an item showing
        exactly what an earlier one showed refers to it instead."""
        keys: set[str] = set()
        with _reads(keys):
            uk, ru = show(UK), show(RU)
        self.used |= keys
        self.lines += [f"### {title}", ""]
        if group:
            first = self.seen.setdefault((group, uk, ru), title)
            if first != title:
                self.lines += [f"Same as «{first}».", ""]
                return
        self.lines += [f"Keys: {', '.join(sorted(keys)) or '—'}", ""]
        for lang, shown in (("uk", uk), ("ru", ru)):
            if shown.over:
                self.overflows.append(f"{title} ({lang})")
            self.lines += [f"**{lang}**", "", "```", *shown.lines(), "```", ""]


@contextmanager
def _reads(keys: set[str]) -> Iterator[None]:
    """Record the name of every pair read through a catalog (`t.X`) meanwhile."""
    original = Tr.__get__

    def get(pair: Tr[Any], obj: Texts | None, owner: type | None = None) -> Any:
        if obj is not None:
            keys.add(pair.name)
        return original(pair, obj, owner)

    Tr.__get__ = get  # type: ignore[method-assign,assignment]
    try:
        yield
    finally:
        Tr.__get__ = original  # type: ignore[method-assign]


# --- helpers ------------------------------------------------------------------------


def _rows(markup: InlineKeyboardMarkup | ReplyKeyboardMarkup | None) -> Rows:
    if isinstance(markup, InlineKeyboardMarkup):
        return tuple(tuple(button.text for button in row) for row in markup.inline_keyboard)
    if isinstance(markup, ReplyKeyboardMarkup):
        return tuple(tuple(button.text for button in row) for row in markup.keyboard)
    return ()


def _shown(
    text: str,
    markup: InlineKeyboardMarkup | ReplyKeyboardMarkup | None = None,
    *,
    limit: int | None = None,
    what: str = "text",
) -> Shown:
    """`text` with its buttons; with `limit`, its UTF-16 length, flagged when over."""
    if limit is None:
        return Shown(text, _rows(markup))
    note, over = _measure(text, limit, what)
    return Shown(text, _rows(markup), (note,), over)


def _measure(text: str, limit: int, what: str) -> tuple[str, bool]:
    units = render.utf16_len(text)
    over = units > limit
    flag = f" ⚠ {OVER_BUDGET}" if over else ""
    return f"{what}: {units} / {limit} UTF-16 units{flag}", over


def _day(
    status: DayStatus = DayStatus.SCHEDULE_APPLIES,
    day: date = TODAY,
    off: Sequence[int] = (),
    possible: Sequence[int] = (),
    fill: SlotState = SlotState.ON,
) -> ScheduleDay:
    slots = [fill] * SLOTS_PER_DAY
    for i in off:
        slots[i] = SlotState.OFF
    for i in possible:
        slots[i] = SlotState.POSSIBLE
    return ScheduleDay("57.1", day, status, tuple(slots), "dump")


PLANNED = _day(off=range(18, 25), possible=[40])  # off 09:00-12:30, possible 20:00-20:30
CHANGED = _day(off=[*range(18, 25), *range(32, 39)], possible=[40])  # + off 16:00-19:30
EMERGENCY = _day(DayStatus.EMERGENCY, fill=SlotState.UNKNOWN)  # YASNO sends no slots
TOMORROW_DAY = _day(day=TOMORROW, off=[*range(0, 8), *range(28, 35)])
TOMORROW_CHANGED = _day(day=TOMORROW, off=[*range(0, 8), *range(36, 43)])
DAYS = ShownDays(PLANNED, TOMORROW_DAY, fetched_at=NOW)

WORST_CASES = {
    "off/on": {"off": range(0, SLOTS_PER_DAY, 2)},
    "off/possible": {"off": range(0, SLOTS_PER_DAY, 2), "possible": range(1, SLOTS_PER_DAY, 2)},
    "on/possible": {"possible": range(1, SLOTS_PER_DAY, 2)},
    "possible/unknown": {"possible": range(0, SLOTS_PER_DAY, 2), "fill": SlotState.UNKNOWN},
}


def _in(settings: UserSettings, t: Texts) -> UserSettings:
    """`settings` of a user whose language is `t`'s."""
    return replace(settings, language=t.lang)


def _style(t: Texts, settings: UserSettings = DEFAULT) -> RenderStyle:
    return style_for(_in(settings, t))


def _plain(text: Callable[[Texts], str]) -> Callable[[Texts], Shown]:
    """A plain message, which brings the reply keyboard (e.g. `_Flow._say`)."""
    return lambda t: _shown(text(t), keyboards.main_menu(t))


def _message(
    t: Texts, heading: str | None, days: ShownDays = DAYS, *, tomorrow_first: bool = False
) -> str:
    """A schedule message under `heading`, as `Notifier._deliver` sends it."""
    return days.message(
        heading,
        LABEL,
        NOW,
        style=_style(t),
        updated_at=days.fetched_at,
        tomorrow_first=tomorrow_first,
    )


# --- sections -------------------------------------------------------------------------


def _onboarding(w: _Writer) -> None:
    w.section("Onboarding, help and the reply keyboard")
    # handlers/start.on_start → address.ask_address(intro=START)
    w.item("/start, new user", _plain(lambda t: f"{t.START}\n\n{t.ASK_ADDRESS}"))

    def known(t: Texts) -> str:  # handlers/start.on_start with a saved address
        current = t.CURRENT_ADDRESS.format(address=LABEL, group="57.1")
        return f"{t.START}\n\n{current}"

    w.item("/start, known user", _plain(known))

    def known_two(t: Texts) -> str:  # handlers/start.on_start with 2+ addresses
        items = "\n".join(menu.address_line(address, t) for address in _two(t))
        return f"{t.START}\n\n{t.CURRENT_ADDRESSES.format(items=items)}"

    w.item("/start, known user with two addresses", _plain(known_two))
    w.item("/help", _plain(lambda t: t.HELP))
    # handlers/refresh.on_refresh without an address → ask_address(intro=ADDRESS_NEEDED)
    w.item("Refresh without an address", _plain(lambda t: f"{t.ADDRESS_NEEDED}\n\n{t.ASK_ADDRESS}"))
    w.item("Other text with an address saved", _plain(lambda t: t.OTHER_TEXT))
    # handlers/settings.on_menu after a language switch (v5)
    w.item("Language switched", _plain(lambda t: t.LANGUAGE_CHANGED))


def _address_flow(w: _Writer) -> None:
    w.section("Address flow", "As `handlers/address._Flow.show` and its handlers send them.")
    w.item("Not an address", _plain(lambda t: f"{t.ADDRESS_NOT_UNDERSTOOD} {t.ASK_ADDRESS}"))
    w.item("Street not found", _plain(lambda t: t.STREET_NOT_FOUND))
    w.item(
        "Streets to choose",
        lambda t: _shown(t.CHOOSE_STREET, keyboards.street_choices(STREETS)),
    )
    w.item(
        "Street suggestions",
        lambda t: _shown(
            t.STREET_SUGGESTIONS.format(query="Пчилки"), keyboards.street_choices(STREETS)
        ),
    )
    # on_street_pick / on_house_pick edit the list message into the choice
    w.item("Street chosen", lambda t: _shown(t.STREET_CHOSEN.format(street=STREETS[0].label)))
    w.item("House number needed", _plain(lambda t: t.ASK_HOUSE.format(street=STREETS[0].label)))
    w.item(
        "Houses to choose",
        lambda t: _shown(
            t.CHOOSE_HOUSE.format(street=STREETS[0].label, house="2"),
            keyboards.house_choices(HOUSES),
        ),
    )
    w.item("House chosen", lambda t: _shown(t.HOUSE_CHOSEN.format(house="1А")))
    w.item(
        "House not found",
        _plain(lambda t: t.HOUSE_NOT_FOUND.format(street=STREETS[0].label, house="999")),
    )

    def no_group(t: Texts) -> str:
        label = t.ADDRESS_LABEL.format(street=STREETS[0].label, house="1")
        return t.GROUP_NOT_FOUND.format(address=label)

    w.item("No group for the address", _plain(no_group))
    w.item("YASNO is down", _plain(lambda t: t.SOURCE_DOWN))

    lookups = {
        "bank detected, one district": BankLookup(
            "left", BankStatus.AUTO, ("Дарницький",), "left"
        ),
        "bank detected, two districts": BankLookup(
            "right", BankStatus.AUTO, ("Печерський", "Шевченківський"), "right"
        ),
        "bank detected, no district": BankLookup("left", BankStatus.OVERRIDE, (), "left"),
        "bank suggested, with districts": BankLookup(
            None, BankStatus.REVIEW, ("Дарницький", "Дніпровський"), "left"
        ),
        "bank suggested, no district": BankLookup(None, BankStatus.OUTSIDE, (), "right"),
        "bank unknown": BankLookup(None, BankStatus.MISSING, (), None),
    }
    for name, lookup in lookups.items():
        saved = SavedAddress(ADDRESS, lookup, DAYS)
        w.item(f"Address saved, {name}", lambda t, saved=saved: _shown(*_confirmation(saved, t)))

    def named(t: Texts) -> Shown:  # a second address, named by the user
        work = replace(ADDRESS, id=2, position=2, name=SAMPLE_NAME[t.lang])
        saved = SavedAddress(work, lookups["bank detected, one district"], DAYS, count=2)
        return _shown(*_confirmation(saved, t))

    w.item("Address saved, with its name (2+ addresses)", named)
    for bank in (None, "left"):
        # on_address_bank: the confirmation rebuilt with the chosen bank
        w.item(
            f"Bank chosen: {bank or 'unknown'}",
            lambda t, bank=bank: _shown(
                _saved_text(ADDRESS, _chosen_line(bank, t), t),
                keyboards.address_bank_edit(t, ADDRESS.id),
            ),
        )
    w.item(
        "The schedule after the confirmation",
        lambda t: _shown(DAYS.message(None, LABEL, NOW, style=_style(t))),
    )
    # ask_address with a target: a new address named by the user, or one of 2+ changed
    w.item(
        "Ask for a new address",
        _plain(lambda t: _ask_text(t, target=NEW, name=SAMPLE_NAME[t.lang])),
    )
    w.item(
        "Ask to change an address",
        _plain(
            lambda t: _ask_text(
                t, target=2, editing=render.address_name_html(SAMPLE_NAME[t.lang], t)
            )
        ),
    )
    # _Flow._refused: nothing saved
    refusals = {
        "same building twice": AddressDuplicate(ADDRESS),
        "the address to change is gone": AddressGone(),
        "every address slot taken": AddressesFull(),
        "the new address's name taken meanwhile": NameTaken(ADDRESS),
    }
    for name, refusal in refusals.items():
        w.item(f"Not saved: {name}", _plain(lambda t, r=refusal: _refusal_text(r, t)))
    # on_address_text / on_house_text: a flow without a target in a chat with addresses
    w.item("An old address input", _plain(lambda t: t.STALE_FLOW))

    moved = replace(ADDRESS, group_key="53.1")
    checks = {
        "group changed, stale data": (GroupCheck(GroupStatus.CHANGED, moved, "57.1"), False),
        "address not found": (GroupCheck(GroupStatus.NOT_FOUND, ADDRESS, "57.1"), True),
    }
    for name, (check, fresh) in checks.items():
        refreshed = Refreshed(check, fresh, DAYS)
        w.item(
            f"Refresh: {name}",
            lambda t, r=refreshed: _shown(_refresh_text(r, NOW, _style(t), t, tag=None)),
        )

    def tagged_refresh(t: Texts) -> Shown:  # one reply per address, each under its name
        work = _work(t)
        refreshed = Refreshed(GroupCheck(GroupStatus.SAME, work, "57.1"), True, DAYS)
        tag = render.address_name_html(work.name, t)
        return _shown(_refresh_text(refreshed, NOW, _style(t), t, tag=tag))

    w.item("Refresh: one of two addresses, under its name", tagged_refresh)


def _addresses(w: _Writer) -> None:
    w.section(
        ADDRESSES,
        "Names, the name tag, and the 📍 Адреса screens via `menu.render` for a chat with "
        "no, one, two or five addresses.",
    )

    def home(t: Texts) -> str:  # the default name
        return render.address_name_html(None, t)

    def work(t: Texts) -> str:
        return render.address_name_html(SAMPLE_NAME[t.lang], t)

    def names(t: Texts) -> Shown:
        quoted = render.address_name_html(QUOTED_NAME, t)
        return _shown(f"{home(t)}\n{work(t)}\n{quoted}")

    w.item("Address names: default, custom, custom with quotes (escaped)", names)
    w.item(
        "A schedule message tagged for an address",
        lambda t: _shown(
            render.render_schedule_message(
                t.TODAY_CHANGED, LABEL, CHANGED, TOMORROW_DAY, NOW, style=_style(t), tag=work(t)
            )
        ),
    )
    reminder = Reminder(ReminderKind.OFF, TODAY, 18, 30, "12:30")
    w.item(
        "A reminder tagged for an address",
        lambda t: _shown(render.tagged(reminder.text(t), work(t))),
    )

    def screen(
        kind: Screen, addresses: Callable[[Texts], tuple[Address, ...]], param: str = ""
    ) -> Callable[[Texts], Shown]:
        return _screen(kind, DEFAULT, addresses, param)

    def none(t: Texts) -> tuple[Address, ...]:
        return ()

    def one(t: Texts) -> tuple[Address, ...]:
        return (ADDRESS,)

    w.item("MAIN with two addresses (their names)", screen(Screen.MAIN, _two))
    w.item("Address list, empty", screen(Screen.ALIST, none))
    w.item("Address list, two (the primary ⭐, one muted)", screen(Screen.ALIST, _two))
    w.item("Address list, full", screen(Screen.ALIST, _five))
    w.item("Address card of the primary", screen(Screen.ACARD, _two, "1"))
    w.item("Address card, not primary, notifications off", screen(Screen.ACARD, _two, "2"))
    w.item("Address card of the only address", screen(Screen.ACARD, one, "1"))
    w.item("Bank of one of two addresses", screen(Screen.ABANK, _two, "2"))
    w.item("Name prompt, renaming", screen(Screen.ANAME, _two, "2"))
    w.item("Name prompt, a new address", screen(Screen.ANAME, _two, "new"))
    w.item("Delete an address", screen(Screen.ADEL, _two, "2"))
    w.item("Delete the last address", screen(Screen.ADEL, one, "1"))

    def refused(t: Texts) -> Shown:  # handlers/settings._on_name → menu.render_name_problem
        texts, markup = [], None
        for problem in (InputError.NAME_LONG, InputError.NAME_CHARS, Problem.TAKEN):
            text, markup = menu.render_name_problem("1", problem, t)
            texts.append(f"[{problem.name}]\n{text}")
        return _shown("\n\n".join(texts), markup)

    w.item("Typed name refused", refused)

    def name_saved(t: Texts) -> Shown:  # handlers/settings._on_name: the card, a note above
        ctx = Context(_in(DEFAULT, t), addresses=_two(t), param="2", note=t.INPUT_SAVED)
        return _shown(*menu.render(Screen.ACARD, ctx))

    w.item("Address renamed", name_saved)

    def name_refused_list(note: Callable[[Texts], str]) -> Callable[[Texts], Shown]:
        def show(t: Texts) -> Shown:  # handlers/settings._list_instead
            ctx = Context(_in(DEFAULT, t), addresses=_five(t), note=note(t))
            return _shown(*menu.render(Screen.ALIST, ctx))

        return show

    w.item(
        "A new address's name when the list is full meanwhile",
        name_refused_list(lambda t: t.ADDRESSES_FULL.format(count=MAX_ADDRESSES)),
    )
    w.item("A name for an address gone meanwhile", name_refused_list(lambda t: t.ADDRESS_GONE))


def _settings_menu(w: _Writer) -> None:
    w.section(
        "Settings menu",
        "Every screen via `menu.render`, for default and rich settings, with and without an "
        "address. Buttons are the inline keyboard, row by row.",
    )
    variants = {
        "default settings": DEFAULT,
        "rich settings": RICH,
    }
    addresses: dict[str, Callable[[Texts], tuple[Address, ...]]] = {
        "no address": lambda t: (),
        "address": lambda t: (ADDRESS,),
        "address on the left bank": lambda t: (ADDRESS_LEFT,),
        "two addresses": _two,
    }
    for screen, param in MENU_SCREENS:
        for settings_name, settings in variants.items():
            for address_name, chat_addresses in addresses.items():
                if address_name == "address on the left bank" and settings is DEFAULT:
                    continue
                if address_name in ("address", "two addresses") and settings is RICH:
                    continue
                title = f"{screen.name}{f' {param}' if param else ''} · {settings_name}"
                w.item(
                    f"{title} · {address_name}",
                    _screen(screen, settings, chat_addresses, param),
                    group=f"{screen}:{param}",
                )

    others = {
        "reminders before outages only": (Screen.MAIN, UserSettings(remind_on=0)),
        "reminders before power returns only": (Screen.MAIN, UserSettings(remind_off=0)),
        "everything off": (
            Screen.MAIN,
            UserSettings(
                remind_off=0,
                remind_on=0,
                schedule_mode=ScheduleMode.OFF,
                notify_emergency=False,
                notify_accident_district=False,
                notify_accident_city=False,
                durations="all",
            ),
        ),
        "reminders off": (Screen.REMIND, UserSettings(remind_off=0, remind_on=0)),
        "schedules only at chosen times": (
            Screen.SCHEDULE,
            UserSettings(
                schedule_mode=ScheduleMode.SCHEDULED,
                digest_times=(time(7),),
                today_changes=False,
                tomorrow_mode=TomorrowMode.DIGEST,
            ),
        ),
        "schedules at chosen times, none chosen yet": (
            Screen.SCHEDULE,
            UserSettings(schedule_mode=ScheduleMode.SCHEDULED),
        ),
        "tomorrow with the digests, no digest time": (
            Screen.TOMORROW,
            UserSettings(tomorrow_mode=TomorrowMode.DIGEST),
        ),
        "every digest time taken": (
            Screen.TIMES,
            UserSettings(schedule_mode=ScheduleMode.SCHEDULED, digest_times=FULL_TIMES),
        ),
        "quiet hours from a preset": (
            Screen.QUIET,
            UserSettings(quiet_start=time(23), quiet_end=time(7)),
        ),
        "whole day with every duration": (Screen.LOOK, UserSettings(durations="all")),
    }
    for name, (screen, settings) in others.items():
        w.item(f"{screen.name} · {name}", _screen(screen, settings, lambda t: (ADDRESS,)))

    def after_input(t: Texts) -> Shown:  # handlers/settings.on_input: the screen, a note above
        settings = _in(UserSettings(remind_off=20), t)
        ctx = Context(settings, addresses=(ADDRESS,), note=t.INPUT_SAVED)
        return _shown(*menu.render(Screen.REMIND, ctx))

    w.item("REMIND after a typed value", after_input)

    problems: list[InputError | Problem] = [*InputError, *Problem]
    for kind in Input:
        w.item(f"Typed value refused: {kind.name}", _problems(kind, problems))


def _screen(
    screen: Screen,
    settings: UserSettings,
    addresses: Callable[[Texts], tuple[Address, ...]],
    param: str = "",
) -> Callable[[Texts], Shown]:
    def show(t: Texts) -> Shown:
        ctx = Context(_in(settings, t), addresses=addresses(t), param=param)
        return _shown(*menu.render(screen, ctx))

    return show


def _problems(kind: Input, problems: Sequence[InputError | Problem]) -> Callable[[Texts], Shown]:
    """Every refusal of typed `kind` (`menu.render_problem`), one after another."""

    def show(t: Texts) -> Shown:
        texts, markup = [], None
        for problem in problems:
            text, markup = menu.render_problem(kind, problem, t)
            texts.append(f"[{problem.name}]\n{text}")
        return _shown("\n\n".join(texts), markup)

    return show


def _alerts(w: _Writer) -> None:
    w.section(
        "Toasts and callback alerts",
        f"Answers to a button tap; Telegram cuts them at {MAX_ALERT_CHARS} characters.",
    )
    taps = {
        "saved": (DEFAULT, Menu(s=Screen.LOOK, a=Act.VIEW, v="outages")),
        "reset": (RICH, Menu(s=Screen.MAIN, a=Act.RESET)),
        "bank saved": (DEFAULT, Menu(s=Screen.ABANK, a=Act.ADDR_BANK, v="1-left")),
        "address deleted": (DEFAULT, Menu(s=Screen.ADEL, a=Act.DELETE, v="1")),
        "primary set": (DEFAULT, Menu(s=Screen.ACARD, a=Act.PRIMARY, v="2")),
        "every digest time taken": (
            UserSettings(schedule_mode=ScheduleMode.SCHEDULED, digest_times=FULL_TIMES),
            Menu(s=Screen.TIMES, a=Act.TIME_ADD, v="1230"),  # 20:30
        ),
    }
    for name, (settings, tap) in taps.items():
        w.item(f"Menu toast: {name}", _toast(settings, tap))
    upgrades = {  # settings.on_menu answers a v3 button of a chat with two addresses
        "change address": Menu(s=Screen.ADDRESS, a=Act.ASK_ADDRESS),
        "bank": Menu(s=Screen.ADDRESS, a=Act.BANK, v="left"),
    }
    for name, tap in upgrades.items():
        w.item(f"v3 button, two addresses: {name}", _upgrade_toast(tap))

    alerts: dict[str, Callable[[Texts], str]] = {
        "an outdated button (fallback.on_unknown_button)": lambda t: t.BUTTON_OUTDATED,
        "the menu message is gone (settings.on_menu)": lambda t: t.MENU_UNAVAILABLE,
        "a value the menu never offers (settings.on_menu)": lambda t: t.SETTINGS_INVALID,
        "a button of the old settings (settings.on_legacy_button)": lambda t: t.MENU_UPDATED,
        "an old street or house list (address._stale)": lambda t: t.STALE_CHOICE,
        "an old list in a chat with addresses (address._stale)": lambda t: t.STALE_LIST,
        "an old address input (address._stale_flow)": lambda t: t.STALE_FLOW,
        "a new address's name taken meanwhile (address._refusal_text)": lambda t: t.NAME_TAKEN,
        "a bank without an address (address.on_bank_pick)": lambda t: t.ADDRESS_NEEDED,
        "an old bank button with 2+ addresses (address.on_bank_pick)": (
            lambda t: t.CHOOSE_ADDRESS_FIRST
        ),
        "a bank for a gone address (address.on_address_bank)": lambda t: t.ADDRESS_GONE,
        "an address that is not the chat's (addresses.run_op, settings.on_menu)": (
            lambda t: t.ADDRESS_GONE
        ),
        "every address slot taken (addresses.run_op)": (
            lambda t: t.ADDRESSES_FULL.format(count=MAX_ADDRESSES)
        ),
    }
    for name, text in alerts.items():
        w.item(
            f"Alert: {name}",
            lambda t, text=text: _shown(text(t), limit=MAX_ALERT_CHARS, what="alert"),
        )


def _upgrade_toast(tap: Menu) -> Callable[[Texts], Shown]:
    def show(t: Texts) -> Shown:
        upgraded = menu.upgrade(_in(DEFAULT, t), tap, _two(t))
        assert upgraded is not None and upgraded.toast is not None, tap
        return _shown(upgraded.toast, limit=MAX_ALERT_CHARS, what="toast")

    return show


def _toast(settings: UserSettings, tap: Menu) -> Callable[[Texts], Shown]:
    def show(t: Texts) -> Shown:
        applied = menu.apply(_in(settings, t), tap)
        assert applied is not None and applied.toast is not None, tap
        return _shown(applied.toast, limit=MAX_ALERT_CHARS, what="toast")

    return show


def _kyiv(day: int, hour: int, minute: int = 0) -> datetime:
    """A Kyiv time in October 2026, for the synthetic admin report."""
    return datetime(2026, 10, day, hour, minute, tzinfo=KYIV)


def _report_day(day: int, **lines: Any) -> ReportDay:
    return ReportDay(date(2026, 10, day), **lines)


# A week of the admin report with every kind of line: quiet days, outages of the sources
# (old ones of the alert and Ukrenergo collection, which stopped on 24.10, among them), the
# clock change and today. The DTEK per-house collection (v8) answered from 24.10, saw
# the emergency-outage marker and a 403, and left no trace on 26.10.
DTEK_BUSY = DtekDay(
    date(2026, 10, 24),
    DtekCounts(
        requests=96,
        stub=2,
        forbidden=1,
        bad_request=1,
        unknown_street=1,
        discarded=1,
        houses=14,
        unmatched=1,
        ambiguous_houses=0,
        never_seen=1,
        group_mismatch=1,
        opened=6,
        changed=1,
        expired=1,
        reopened=1,
        closed=1,
        outages=2,
        longest=timedelta(minutes=45),
    ),
    rows=30,
    markers=(_kyiv(23, 23, 50), _kyiv(24, 13, 40)),
)
DTEK_QUIET = DtekDay(
    date(2026, 10, 25),
    DtekCounts(
        requests=104,
        houses=14,
        unmatched=1,
        ambiguous_houses=0,
        never_seen=0,
        group_mismatch=0,
        opened=3,
        closed=1,
    ),
    rows=26,
)
DTEK_TODAY = DtekDay(
    date(2026, 10, 27),
    DtekCounts(
        requests=52,
        houses=15,
        unmatched=1,
        ambiguous_houses=1,
        never_seen=0,
        group_mismatch=0,
        opened=1,
    ),
    rows=13,
)
DTEK_TOTALS = DtekTotals(
    DtekCounts(
        requests=252,
        stub=2,
        forbidden=1,
        bad_request=1,
        unknown_street=1,
        discarded=1,
        houses=15,
        unmatched=1,
        ambiguous_houses=1,
        never_seen=0,
        group_mismatch=0,
        opened=10,
        changed=1,
        expired=1,
        reopened=1,
        closed=2,
        outages=2,
        longest=timedelta(minutes=45),
    ),
    by_class=tuple(zip(OutageClass, (2, 1, 1, 0, 6), strict=True)),  # accident … other
    by_plan=tuple(zip((*PLAN_STATES, NO_PLAN), (2, 5, 0, 0, 1, 2), strict=True)),
    sub_types=(
        "Аварійне відключення через пошкодження кабельної лінії 10 кВ на ділянці ТП-1234",
        "Позапланові роботи",
        "Відключення за заявкою споживача",
        "Огляд обладнання",
        "Ремонт кабельної лінії",
        "Перемикання в мережі",
    ),
)
REPORT_WEEK = Report(
    date(2026, 10, 21),
    date(2026, 10, 27),
    (
        _report_day(21),
        _report_day(
            22,
            downtime=(Downtime("alerts", _kyiv(22, 3, 10), _kyiv(22, 3, 25), False, "HTTP 503"),),
        ),
        _report_day(
            23,
            downtime=(
                Downtime("ukrenergo", _kyiv(23, 18, 5), _kyiv(23, 18, 15), False, "ConnectError"),
            ),
        ),
        _report_day(
            24,
            downtime=(
                Downtime(
                    "mirror",
                    _kyiv(24, 20, 7),
                    _kyiv(24, 20, 37),
                    False,
                    "Client error '422 Unprocessable Entity' for url "
                    "'https://raw.githubusercontent.com/.../kyiv.json'",
                ),
            ),
            dtek=DTEK_BUSY,
        ),
        _report_day(25, dtek=DTEK_QUIET),
        _report_day(
            26,
            downtime=(Downtime("yasno", _kyiv(26, 23, 50), _kyiv(27, 0, 20), False, None),),
            dtek=DtekDay(date(2026, 10, 26)),
        ),
        _report_day(
            27,
            downtime=(Downtime("tg", _kyiv(27, 12, 51), _kyiv(27, 13), True, "HTTP 503"),),
            dtek=DTEK_TODAY,
        ),
    ),
    DTEK_TOTALS,
)
# Three days before the DTEK collection: no source failed, the totals say there is no data.
REPORT_QUIET = Report(
    date(2026, 10, 19), date(2026, 10, 21), tuple(_report_day(d) for d in (19, 20, 21))
)


def _admin_report(w: _Writer) -> None:
    w.section(
        ADMIN_REPORT,
        "As `handlers/admin.on_report` sends them (`analytics.report.render_report`) in a "
        "private admin chat, from a synthetic report with every kind of line; each message "
        "is measured against Telegram's limit. No other chat gets these.",
    )

    def messages(report: Report) -> Callable[[Texts], Shown]:
        def show(t: Texts) -> Shown:
            sent = render_report(report, t)
            measured = [
                _measure(text, TELEGRAM_MESSAGE_UNITS, f"message {n} of {len(sent)}")
                for n, text in enumerate(sent, start=1)
            ]
            return Shown(
                "\n\n".join(sent),
                _rows(keyboards.main_menu(t)),  # on the last message only
                tuple(note for note, _ in measured),
                any(over for _, over in measured),
            )

        return show

    w.item("A week with every kind of line", messages(REPORT_WEEK))
    w.item("Three quiet days without DTEK data", messages(REPORT_QUIET))
    w.item("The report failed (on_report)", lambda t: _shown(t.REPORT_FAILED))


def _notifications(w: _Writer) -> None:
    w.section(
        "Notifications",
        "Headings come from the notifier's helpers and sit on top of the schedule as "
        "`Notifier._deliver` renders it.",
    )
    today_cases = {
        "Today changed": (PLANNED, CHANGED, ShownDays(CHANGED, fetched_at=NOW)),
        "YASNO group emergency started": (
            PLANNED,
            EMERGENCY,
            ShownDays(EMERGENCY, planned_today=PLANNED, fetched_at=NOW),
        ),
        "YASNO group emergency ended": (EMERGENCY, PLANNED, ShownDays(PLANNED, fetched_at=NOW)),
    }
    for name, (old, new, days) in today_cases.items():
        w.item(name, _today(old, new, days))

    tomorrow_cases = {
        "Tomorrow published": (None, TOMORROW_DAY),
        "Tomorrow changed": (TOMORROW_DAY, TOMORROW_CHANGED),
    }
    for name, (old, new) in tomorrow_cases.items():
        w.item(name, _tomorrow(old, new))

    started = datetime(2026, 10, 13, 7, 30, tzinfo=KYIV)
    for kind in EventKind:
        for scope in Scope:
            event = EmergencyEvent(kind, scope, started, 4601)
            w.item(
                f"Channel emergency {kind.value}, {scope.value}",
                lambda t, e=event: _shown(_emergency_text(e, None, t)),
            )
            if scope is Scope.KYIV:
                continue
            bank = "left" if scope is Scope.LEFT else "right"
            w.item(
                f"Channel emergency {kind.value}, {scope.value}, bank unknown",
                lambda t, e=event, b=bank: _shown(
                    _emergency_text(e, b, t), keyboards.notice_bank_choice(t, ADDRESS.id)
                ),
            )
    kyiv_on = EmergencyEvent(EventKind.ON, Scope.KYIV, started, 4601)
    w.item(
        "Channel emergency on, Kyiv, the whole message",
        lambda t: _shown(
            _message(t, _emergency_text(kyiv_on, None, t), as_emergency(ShownDays(PLANNED)))
        ),
    )

    unknown_street = replace(ADDRESS_LEFT, street_label="вул. Невідома")
    centre = replace(ADDRESS, street_label="вул. Хрещатик")  # two districts
    accidents = {
        "your district": (ADDRESS, {"Дарницький", "Дніпровський"}, False),
        "your districts": (centre, {"Печерський", "Шевченківський"}, False),
        "part of the districts, yours among them": (ADDRESS, {"Дарницький"}, True),
        "one of your street's districts": (centre, {"Печерський"}, False),
        "districts of your bank": (unknown_street, {"Дарницький", "Деснянський"}, False),
    }
    for name, (address, districts, partial) in accidents.items():
        found = Classification(Kind.DISTRICT_ACCIDENT, None, frozenset(districts), partial)
        w.item(f"Accident: {name}", _accident(found, address))
    # Notifier.district_accident for a post naming every district
    w.item("Accident: all of Kyiv", lambda t: _shown(t.ACCIDENT_CITY))

    reminders = {
        "outage with its end": Reminder(ReminderKind.OFF, TODAY, 18, 30, "12:30"),
        "outage, end not known": Reminder(ReminderKind.OFF, TODAY, 46, 15),
        "possible outage": Reminder(ReminderKind.POSSIBLE, TODAY, 40, 5),
        "power returns": Reminder(ReminderKind.ON, TODAY, 25, 60),
    }
    for name, reminder in reminders.items():
        w.item(f"Reminder: {name}", lambda t, r=reminder: _shown(r.text(t)))

    # Notifier.digest, Notifier.group_changed and Notifier.announce
    w.item("Scheduled digest", lambda t: _shown(_message(t, t.DIGEST_HEADING.format(time="07:00"))))
    w.item(
        "Group changed",
        lambda t: _shown(_message(t, t.GROUP_CHANGED.format(old="57.1", new="53.1"))),
    )
    w.item("Bot updated", lambda t: _shown(t.ANNOUNCE_PLAN6, keyboards.main_menu(t)))
    for source in SOURCES:
        w.item(f"Admin: source stale, {source}", _stale(source, ever_ok=True))
    # DTEK's per-house status: after an hour, while it fails or has a street to ask.
    w.item(
        f"Admin: source stale, {DTEK_HOUSE_SOURCE}",
        _stale(DTEK_HOUSE_SOURCE, ever_ok=True, minutes=61),
    )
    w.item("Admin: source never answered, yasno", _stale("yasno", ever_ok=False))


def _today(old: ScheduleDay, new: ScheduleDay, days: ShownDays) -> Callable[[Texts], Shown]:
    def show(t: Texts) -> Shown:
        notice = _today_notice(old, new, NOW, _in(DEFAULT, t))
        assert notice is not None
        return _shown(_message(t, notice.heading, days))

    return show


def _tomorrow(old: ScheduleDay | None, new: ScheduleDay) -> Callable[[Texts], Shown]:
    def show(t: Texts) -> Shown:  # the heading as Notifier.schedule_changes picks it
        news = _tomorrow_notice(old, new)
        assert news is not None
        heading = t.TOMORROW_PUBLISHED if news is _Tomorrow.PUBLISHED else t.TOMORROW_CHANGED
        days = ShownDays(PLANNED, new, fetched_at=NOW)
        return _shown(_message(t, heading, days, tomorrow_first=True))  # the changed day first

    return show


def _accident(found: Classification, address: Address) -> Callable[[Texts], Shown]:
    def show(t: Texts) -> Shown:
        text = _accident_text(found, address, t)
        assert text is not None, found
        return _shown(text)

    return show


def _stale(source: str, *, ever_ok: bool, minutes: int = 31) -> Callable[[Texts], Shown]:
    def show(t: Texts) -> Shown:  # as Notifier.source_stale formats it
        since = "13.10 12:29" if ever_ok else t.ADMIN_NEVER_OK
        error = "ReadTimeout" if ever_ok else t.ADMIN_NO_ERROR
        text = t.ADMIN_SOURCE_STALE.format(
            source=t.SOURCE_NAMES[source], minutes=minutes, since=since, error=error
        )
        return _shown(text)

    return show


def _power_status(w: _Writer) -> None:
    w.section(
        POWER_STATUS,
        "The «💡» line of one address (`power.status_line`), from a stored DTEK row and the "
        f"stored schedule (off 09:00-12:30, possible 20:00-20:30) at {NOW:%H:%M} unless said "
        "otherwise; the pin line (`power.pin_line`) follows where one exists.",
    )
    accident = DtekRecord(_at(10, 47), _at(14, 51), "2", OutageClass.ACCIDENT)
    for outage_class in OutageClass:
        if outage_class is OutageClass.STABILIZATION:  # its own item below
            continue
        found = replace(accident, outage_class=outage_class)
        w.item(f"Open record: {outage_class.value}", _power(_dtek_row(Phase.OPEN, found)))
    no_end = replace(accident, end_est=None)
    w.item("Open record without an estimated end", _power(_dtek_row(Phase.OPEN, no_end)))
    stabilization = DtekRecord(_at(8, 13), _at(10, 30), "2", OutageClass.STABILIZATION)
    w.item(
        "Open stabilization record (a scheduled outage), at 10:00",
        _power(_dtek_row(Phase.OPEN, stabilization, now=_at(10)), now=_at(10)),
    )
    expired = _dtek_row(Phase.EXPIRED_UNCLEAR, accident, now=_at(15))
    w.item("Estimated end passed, at 15:00", _power(expired, now=_at(15)))
    w.item(
        "Record gone without an estimated end",
        _power(_dtek_row(Phase.EXPIRED_UNCLEAR, no_end)),
    )
    w.item("No record, the plan on", _power(_dtek_row(Phase.CLOSED, accident)))
    w.item("No record, the plan off, at 10:00", _power(_dtek_row(now=_at(10)), now=_at(10)))
    w.item(
        "No record, a possible outage, at 20:00",
        _power(_dtek_row(now=_at(20)), now=_at(20)),
    )
    waiting = _day(DayStatus.WAITING, fill=SlotState.UNKNOWN)
    w.item("No record, no schedule published", _power(_dtek_row(), today=waiting))
    w.item(
        "No record, an emergency day",
        _power(_dtek_row(), today=EMERGENCY, planned=PLANNED),
    )
    for match in (DtekMatch.NO_STREET, DtekMatch.NO_HOUSE, DtekMatch.AMBIGUOUS):
        w.item(
            f"DTEK does not know the house ({match.value})",
            _power(_dtek_row(match=match)),
            group="unknown house",
        )
    w.item(
        "DTEK does not watch the house, at 10:00",
        _power(_dtek_row(match=DtekMatch.NOT_WATCHED, now=_at(10)), now=_at(10)),
    )
    w.item("No row: never polled, or DTEK off, at 20:00", _power(None, now=_at(20)))
    old = _dtek_row(Phase.OPEN, accident, now=_at(12, 30))
    w.item("Stale data, no schedule published", _power(old, today=waiting))
    w.item(
        "Stale data on an emergency day",
        _power(old, today=EMERGENCY, planned=PLANNED),
    )
    days_ago = _dtek_row(Phase.OPEN, accident, now=NOW - timedelta(days=2))
    w.item("Stale data from another day", _power(days_ago))
    never = DtekStatus(ADDRESS.id, DtekMatch.OK, NOW, HouseState(), None, None)
    w.item("Stale data: never answered with a readable value", _power(never))
    w.item(
        "The plan's end past midnight, at 23:00",
        _power(
            _dtek_row(now=_at(23)),
            today=_day(off=range(44, SLOTS_PER_DAY)),
            now=_at(23),
            tomorrow=_day(day=TOMORROW, off=range(4)),
        ),
    )
    far = datetime(2026, 11, 28, 14, 51, tzinfo=KYIV)  # «листопада»: the longest uk month
    longest = DtekRecord(far - timedelta(hours=4), far, "2", OutageClass.EMERGENCY_CITY)
    later = far + timedelta(days=2)
    for phase in (Phase.OPEN, Phase.EXPIRED_UNCLEAR):
        w.item(
            f"Times on other days carry their date: the longest pin line, {phase.value}",
            _power(_dtek_row(phase, longest, now=later), now=later),
        )


def _dtek_notices(w: _Writer) -> None:
    w.section(
        DTEK_NOTICES,
        "What `Notifier.dtek_changes` sends the addresses of a house about DTEK's records "
        f"(`notifier.dtek_text`), at {NOW:%H:%M} unless said otherwise: text only, never "
        "pinned. A closing reads the plan now from the stored schedule (off 09:00-12:30, "
        "possible 20:00-20:30); with 2 or more addresses each starts with its name.",
    )
    accident = DtekRecord(_at(10, 47), _at(14, 51), "2", OutageClass.ACCIDENT)
    for outage_class in OutageClass:
        if outage_class is OutageClass.STABILIZATION:  # never told of on its own
            continue
        found = replace(accident, outage_class=outage_class)
        w.item(f"Opened: {outage_class.value}", _dtek(DtekNews.OPENED, found))
    no_end = replace(accident, end_est=None)
    w.item("Opened, no estimated end", _dtek(DtekNews.OPENED, no_end))
    city = DtekRecord(_at(11, 36), _at(19, 35), "2", OutageClass.EMERGENCY_CITY)
    w.item(
        "Estimated end moved by 30 min or more",
        _dtek(DtekNews.MOVED, city, end_prev=_at(15, 47)),
    )
    w.item("Cause changed: a record of another class in its place", _dtek(DtekNews.CAUSE, city))
    plans = {
        "the plan on, at 21:04": (PlanNow(SlotState.ON), _at(21, 4)),
        "the plan off, at 11:30": (PlanNow(SlotState.OFF, _at(12, 30)), _at(11, 30)),
        "a possible outage, at 20:10": (PlanNow(SlotState.POSSIBLE, _at(20, 30)), _at(20, 10)),
        "no schedule for now": (PlanNow(), NOW),
        "an emergency day": (PlanNow(emergency=True), NOW),
    }
    for name, (plan, now) in plans.items():
        w.item(f"Closed, {name}", _dtek(DtekNews.CLOSED, accident, plan=plan, now=now))
    for outage_class in (OutageClass.PLANNED, OutageClass.EMERGENCY_CITY, OutageClass.OTHER):
        found = replace(accident, outage_class=outage_class)
        w.item(
            f"Closed: {outage_class.value}, the plan on",
            _dtek(DtekNews.CLOSED, found, plan=PlanNow(SlotState.ON), now=_at(21, 4)),
        )
    scheduled = DtekRecord(_at(15), _at(17, 30), "2", OutageClass.STABILIZATION)
    w.item(
        "Closed, a scheduled outage in its place, at 15:05",
        _dtek(DtekNews.SCHEDULED, accident, then=scheduled, now=_at(15, 5)),
    )
    for outage_class in OutageClass:  # told whatever its estimated end
        if outage_class is OutageClass.STABILIZATION:  # never told of on its own
            continue
        found = replace(city, outage_class=outage_class)
        w.item(f"Back after DTEK closed it: {outage_class.value}", _dtek(DtekNews.REOPENED, found))
    old = DtekRecord(_at(22, 33) - timedelta(days=1), _at(2, 30), "2", OutageClass.ACCIDENT)
    w.item(
        "Closed: a start more than 12 h ago on another day, the plan on, at 23:00",
        _dtek(DtekNews.CLOSED, old, plan=PlanNow(SlotState.ON), now=_at(23)),
    )
    w.item(
        "Opened, for one of 2 addresses",
        _dtek(DtekNews.OPENED, accident, tagged=True),
    )


def _dtek(
    news: DtekNews,
    record: DtekRecord,
    *,
    end_prev: datetime | None = None,
    then: DtekRecord | None = None,
    plan: PlanNow | None = None,
    now: datetime = NOW,
    tagged: bool = False,
) -> Callable[[Texts], Shown]:
    """A DTEK notice as `Notifier._deliver` sends it (with a name line when `tagged`)."""
    notice = DtekNotice(news, "dtek:dump", record, end_prev=end_prev, then=then)

    def show(t: Texts) -> Shown:
        text = dtek_text(notice, plan, now, t)
        if tagged:
            text = render.tagged(text, address_tag(ADDRESS, 2, t.lang))
        return _shown(text)

    return show


def _light_answers(w: _Writer) -> None:
    w.section(
        LIGHT_ANSWER,
        "As `handlers/light.on_light` answers «💡», /light, a light word and the legacy "
        "«📊», /stats and «статистика» (`light.light_text`): one block per address, the "
        "primary first, each under its name with 2 or more; every address on the stored "
        "schedule of «Power status». Every line a block can hold is in «Power status».",
    )
    accident = DtekRecord(_at(9, 30), _at(13, 30), "2", OutageClass.ACCIDENT)
    w.item("One address", _light(lambda t: (ADDRESS,), [_dtek_row(now=_at(10))], now=_at(10)))
    w.item(
        "Two addresses",
        _light(
            _two,
            [
                _dtek_row(Phase.OPEN, accident, now=_at(10)),
                _dtek_row(match=DtekMatch.NO_HOUSE, now=_at(10)),
            ],
            now=_at(10),
        ),
    )
    w.item(
        "Five addresses",
        _light(
            _five,
            [
                _dtek_row(),
                _dtek_row(Phase.OPEN, accident),
                _dtek_row(now=NOW - power.STALE_AFTER),
                _dtek_row(match=DtekMatch.NOT_WATCHED),
                _dtek_row(match=DtekMatch.NO_STREET),
            ],
        ),
    )
    w.item("DTEK off (DTEK_HOUSE_ENABLED=false)", _light(_two, [None, None], now=_at(10)))


def _light(
    addresses: Callable[[Texts], Sequence[Address]],
    rows: Sequence[DtekStatus | None],
    *,
    now: datetime = NOW,
) -> Callable[[Texts], Shown]:
    """The answer for `addresses`, `rows[i]` being the stored row of the i-th (None for
    none, as with DTEK off), with the reply keyboard it brings, and its length."""

    def show(t: Texts) -> Shown:
        statuses = [power.power_status(row, PLANNED, None, now) for row in rows]
        text = light_text(addresses(t), statuses, t)
        markup = keyboards.main_menu(t)
        return _shown(text, markup, limit=TELEGRAM_MESSAGE_UNITS, what="message")

    return show


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime.combine(TODAY, time(hour, minute), tzinfo=KYIV)


def _dtek_row(
    phase: Phase = Phase.NONE,
    found: DtekRecord | None = None,
    *,
    match: DtekMatch = DtekMatch.OK,
    now: datetime = NOW,
) -> DtekStatus:
    """A DTEK row as the poller stores it: answered 4 minutes before `now`, DTEK's stamp
    2 minutes earlier."""
    checked = now - timedelta(minutes=4)
    stamp = checked - timedelta(minutes=2)
    return DtekStatus(ADDRESS.id, match, checked, HouseState(phase, found), checked, stamp)


def _power(
    row: DtekStatus | None,
    *,
    today: ScheduleDay = PLANNED,
    planned: ScheduleDay | None = None,
    now: datetime = NOW,
    tomorrow: ScheduleDay | None = None,
) -> Callable[[Texts], Shown]:
    def show(t: Texts) -> Shown:
        status = power.power_status(row, today, planned, now, tomorrow=tomorrow)
        text = power.status_line(status, t)
        pin = power.pin_line(status, t)
        if pin is None:
            return _shown(text)
        note, over = _measure(pin, power.MAX_PIN_UNITS, "pin line length")
        return Shown(text, (), (f"pin line: {pin}", note), over)

    return show


def _schedules(w: _Writer) -> None:
    w.section(
        SCHEDULES,
        f"Whole messages via `render.render_schedule_message`. The worst cases have the "
        f"longest header (today, {WORST_DAY:%d.%m}) and a cut address: a body must fit "
        f"`render.MAX_BODY_UNITS`, a message {MAX_MESSAGE_UNITS} UTF-16 units. While DTEK has "
        "an open accident at the address, its line (`power.pin_line`) goes above the heading, "
        "outside the body.",
    )
    waiting = _day(DayStatus.WAITING, day=TOMORROW, fill=SlotState.UNKNOWN)
    calm = _day(DayStatus.NO_OUTAGES)
    cases: dict[str, tuple[ScheduleDay, ScheduleDay | None, UserSettings, ScheduleDay | None]] = {
        "Today and tomorrow": (PLANNED, TOMORROW_DAY, DEFAULT, None),
        "Emergency with the planned schedule": (EMERGENCY, None, DEFAULT, PLANNED),
        "Emergency, nothing planned": (EMERGENCY, None, DEFAULT, None),
        "Tomorrow not published yet": (PLANNED, waiting, DEFAULT, None),
        "No data": (no_data_day("57.1", TODAY), None, DEFAULT, None),
        "No outages, outages only": (calm, None, UserSettings(schedule_view="outages"), None),
        "Every duration": (CHANGED, TOMORROW_DAY, UserSettings(durations="all"), None),
    }
    for name, (today, tomorrow, settings, planned) in cases.items():
        w.item(name, _schedule(None, today, tomorrow, settings, planned))

    def pinned(t: Texts) -> Shown:  # pinned._body: the neutral heading on a new day
        return _schedule(t.PIN_HEADING_NEUTRAL, PLANNED, TOMORROW_DAY, DEFAULT, None)(t)

    w.item(PINNED, pinned)

    def pinned_dtek(t: Texts) -> Shown:  # ShownDays.message: DTEK's line above the heading
        accident = DtekRecord(_at(10, 47), _at(14, 51), "2", OutageClass.ACCIDENT)
        days = ShownDays(PLANNED, TOMORROW_DAY, dtek=_dtek_row(Phase.OPEN, accident))
        return _shown(days.message(t.PIN_HEADING_NEUTRAL, LABEL, NOW, style=_style(t)))

    w.item(PINNED_DTEK, pinned_dtek)

    for name, runs in WORST_CASES.items():
        worst = _day(day=WORST_DAY, **runs)  # type: ignore[arg-type]
        w.item(f"48 alternating runs: {name}", _worst(worst, None))
        w.item(f"Emergency over a planned day: {name}", _worst(_emergency_of(worst), worst))


def _emergency_of(day: ScheduleDay) -> ScheduleDay:
    """`day` suspended by YASNO's emergency status, which carries no slots."""
    return replace(day, status=DayStatus.EMERGENCY, slots=(SlotState.UNKNOWN,) * SLOTS_PER_DAY)


def _schedule(
    heading: str | None,
    today: ScheduleDay,
    tomorrow: ScheduleDay | None,
    settings: UserSettings,
    planned: ScheduleDay | None,
) -> Callable[[Texts], Shown]:
    def show(t: Texts) -> Shown:
        text = render.render_schedule_message(
            heading, LABEL, today, tomorrow, NOW, style=_style(t, settings), planned_today=planned
        )
        return _shown(text)

    return show


def _worst(day: ScheduleDay, planned: ScheduleDay | None) -> Callable[[Texts], Shown]:
    """The default style's message, as tests/bot/test_render.py builds the worst cases, with
    the length of its body and of the longest style's body (`render` drops durations, then
    the custom marks, until a body fits)."""

    def show(t: Texts) -> Shown:
        def body(style: RenderStyle) -> str:
            return render.render_day_body(day, WORST_NOW, LONG_LABEL, style=style, planned=planned)

        plain = body(RenderStyle(lang=t.lang))
        longest = body(RenderStyle(*LONGEST_MARKS, durations="all", lang=t.lang))
        message = render.with_footer(plain, WORST_NOW, t.lang)
        measured = [
            _measure(plain, render.MAX_BODY_UNITS, "body"),
            _measure(longest, render.MAX_BODY_UNITS, "body in the longest style"),
            _measure(message, MAX_MESSAGE_UNITS, "message"),
        ]
        notes = tuple(note for note, _ in measured)
        return Shown(message, (), notes, any(over for _, over in measured))

    return show


def _keyboards(w: _Writer) -> None:
    w.section("Keyboards")
    w.item("Reply keyboard", lambda t: _shown("", keyboards.main_menu(t)))
    w.item(LEGACY_STATS, lambda t: _shown(t.BTN_STATS))
    for suggested in (None, "left", "right"):
        w.item(
            f"Address bank buttons, suggested: {suggested or 'none'}",
            lambda t, s=suggested: _shown("", keyboards.address_bank_choice(t, ADDRESS.id, s)),
        )
    w.item(
        "Address bank change button",
        lambda t: _shown("", keyboards.address_bank_edit(t, ADDRESS.id)),
    )
    w.item(
        "Bank buttons under a notice",
        lambda t: _shown("", keyboards.notice_bank_choice(t, ADDRESS.id)),
    )
    w.item("The «/» command menu (BOT_COMMANDS)", _commands(lambda t: t.BOT_COMMANDS))


def _commands(menu_of: Callable[[Texts], Mapping[str, str]]) -> Callable[[Texts], Shown]:
    """A command menu, each description with its length (3-256 characters)."""

    def show(t: Texts) -> Shown:
        lines, over = [], False
        for command, description in menu_of(t).items():
            over |= not 3 <= len(description) <= MAX_COMMAND_CHARS
            lines.append(f"/{command} — {description} ({len(description)} chars)")
        return Shown("\n".join(lines), over=over)

    return show


def _all_keys(w: _Writer, not_rendered: Sequence[str]) -> None:
    w.section(
        ALL_KEYS,
        f"Every pair in catalog order, leaf by leaf. {NOT_RENDERED}: "
        f"{', '.join(not_rendered) or 'none'}.",
    )
    for name, pair in _pairs():
        w.lines += [f"### {name}{f' {NOT_RENDERED}' if name in not_rendered else ''}", ""]
        uk, ru = dict(_leaves("", pair.uk)), dict(_leaves("", pair.ru))
        table: list[str] = []
        for path in uk:  # one line each in a table, longer texts in a block
            if "\n" in uk[path] or "\n" in ru[path]:
                block = ["uk:", uk[path], "", "ru:", ru[path]]
                w.lines += [f"`{name}{path}`", "", "```", *block, "```", ""]
            else:
                table.append(f"| `{name}{path}` | {_cell(uk[path])} | {_cell(ru[path])} |")
        if table:
            w.lines += ["| key | uk | ru |", "|---|---|---|", *table, ""]


def _cell(text: str) -> str:
    return "`" + text.replace("|", "\\|") + "`"


def _pairs() -> list[tuple[str, Tr[Any]]]:
    return [(name, value) for name, value in vars(Texts).items() if isinstance(value, Tr)]


def _leaves(path: str, value: object) -> Iterator[tuple[str, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, tuple):
        for index, item in enumerate(value):
            yield from _leaves(f"{path}[{index}]", item)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _leaves(f"{path}[{key!r}]", item)


# --- main -------------------------------------------------------------------------------


def collect() -> Result:
    """Render every section, then list the catalog and what no section rendered."""
    w = _Writer(lines=["# UI texts, uk | ru", ""])
    for section in (
        _onboarding,
        _address_flow,
        _addresses,
        _settings_menu,
        _alerts,
        _admin_report,
        _notifications,
        _dtek_notices,
        _power_status,
        _light_answers,
        _schedules,
        _keyboards,
    ):
        section(w)
    covered = set(w.used)
    for name, embedders in EMBEDDED.items():
        if covered.intersection(embedders):
            covered.add(name)
    not_rendered = [name for name, _ in _pairs() if name not in covered]
    _all_keys(w, not_rendered)
    return Result("\n".join(w.lines) + "\n", w.used, not_rendered, w.overflows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True, help="the markdown file to write")
    args = parser.parse_args(argv)
    result = collect()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(result.markdown, encoding="utf-8")
    print(f"Wrote {args.out}", file=sys.stderr)
    for name in result.not_rendered:
        print(f"{NOT_RENDERED}: {name}", file=sys.stderr)
    for title in result.overflows:
        print(f"{OVER_BUDGET}: {title}", file=sys.stderr)
    return 1 if result.not_rendered or result.overflows else 0


if __name__ == "__main__":
    raise SystemExit(main())
