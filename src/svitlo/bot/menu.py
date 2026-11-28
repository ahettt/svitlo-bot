"""The settings menu: its screens, their buttons and what each tap changes. No I/O.

Every button carries a `Menu` callback: the screen it opens or acts on (``s``), an action
(``a``, empty to just open the screen) and a value (``v``). A tap carries all it needs,
so a button keeps working after a restart; only typed values (custom minutes, a time,
quiet hours, emojis) wait in the FSM, which the handlers keep (`Screen.INPUT`).

`apply` checks a tap against what the menu offers and returns the settings to store and
the screen to show next, or None for anything the menu never offers; `apply_input` does
the same for typed text, and `render` draws a screen. Toggles carry the value they set,
so a repeated or stale tap never flips a setting back. No value contains ":" (times are
minutes of the day), and every packed button fits Telegram's 64 bytes.

MAIN sums up the chat's addresses (`Context.addresses`, the primary first) and opens
📍 Адреса: the list, an address's card, its name prompt, bank and delete confirmation.
Those screens name an address by its stored id in the value: a canonical positive
integer of at most nine digits, never a name, so "<id>-<value>" still fits. An address
tap stores no settings: `Applied.address` carries an `AddressOp` for the handler, which
checks the id against the chat's addresses before it writes anything (and starts the
address flow, or waits for a typed name, itself). `render` is total: an id the chat does
not have (deleted, another chat's, malformed) draws the address list instead. Each
address has its own pinned-message switch on its card; 📅 Графики has none.

`upgrade` maps the buttons of the one-address settings of v3 (`LEGACY_SCREENS`, the
📅 pin switch) onto these screens. Their screens and actions stay enum members only so
those buttons still parse; `apply` refuses them.

Screens are drawn in the language of the settings they show (`lang_of`: Ukrainian while
none is stored), and a toast is in the language of the settings a tap results in, so
the answer to a language switch is already in the new language.
"""

import html
import re
from collections.abc import Callable, Container, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import time
from enum import StrEnum
from itertools import batched
from typing import Literal

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from svitlo.bot.inputs import InputError, parse_marks, parse_minutes, parse_time
from svitlo.bot.prefs import (
    MARK_PRESETS,
    QUIET_PRESETS,
    digests_on,
    lang_of,
    mark_preset,
    quiet_preset,
)
from svitlo.bot.render import (
    RenderStyle,
    address_name,
    address_name_html,
    format_address,
    render_preview,
    style_for,
    tagged,
)
from svitlo.bot.texts import Texts, tx
from svitlo.lang import LANGS, Lang
from svitlo.storage.repo import (
    DURATIONS,
    MAX_ADDRESSES,
    MAX_DIGEST_TIMES,
    REMIND_MAX,
    REMIND_MIN,
    REMIND_PRESETS,
    SCHEDULE_VIEWS,
    Address,
    ScheduleMode,
    TomorrowMode,
    UserSettings,
)
from svitlo.timeutil import MINUTES_PER_DAY


class Screen(StrEnum):
    """A settings screen; the value is a callback's ``s``."""

    MAIN = "main"
    REMIND = "rem"
    REMIND_PICK = "rpick"  # parameter: "off" or "on", the reminder to pick minutes for
    SCHEDULE = "sch"
    MODE = "mode"
    TIMES = "times"
    HOURS = "hours"
    MINUTES = "mins"  # parameter: the hour picked, "0" to "23"
    TOMORROW = "tmr"
    ALERTS = "alerts"
    QUIET = "quiet"
    QUIET_START = "qstart"
    QUIET_END = "qend"  # parameter: the start picked, a whole hour as a minute of the day
    LOOK = "look"
    MARKS = "marks"
    ADDRESS = "addr"
    BANK = "bank"
    ALIST = "alist"  # the chat's addresses
    ACARD = "acard"  # parameter: an address id
    ABANK = "abank"  # parameter: an address id
    ANAME = "aname"  # parameter: an address id or "new"; the handler waits for the name
    ADEL = "adel"  # parameter: an address id
    RESET = "reset"
    LANGUAGE = "lang"
    INPUT = "input"  # parameter: an Input; the handler waits for the typed value
    CLOSE = "close"  # the main screen's text without buttons


LEGACY_SCREENS = frozenset({Screen.ADDRESS, Screen.BANK})
"""The one-address screens of v3. Old buttons still carry them, so they must stay
members (or `Menu.filter()` would not match those buttons and the fallback would answer
them as outdated); only `upgrade` reads them, and `apply` refuses them."""


class Input(StrEnum):
    """What typed text is for while the menu waits for it."""

    REMIND_OFF = "roff"  # minutes before an outage
    REMIND_ON = "ron"  # minutes before power returns
    TIME = "time"  # a digest time to add
    QUIET = "quiet"  # quiet hours, start and end
    MARKS = "marks"  # custom emojis


class Problem(StrEnum):
    """Why typed text was refused, besides an `InputError`."""

    FULL = "full"  # MAX_DIGEST_TIMES are set already
    SAME = "same"  # quiet hours would start and end at once
    TAKEN = "taken"  # another address of the chat has the typed name


class Act(StrEnum):
    """What a tap changes; the value is a callback's ``a``."""

    REMIND_OFF = "roff"  # value: 0 or one of REMIND_PRESETS (other minutes are typed)
    REMIND_ON = "ron"
    REMIND_POSSIBLE = "rposs"  # value: "1" or "0", as for every switch
    MODE = "mode"  # value: a ScheduleMode
    TIME_ADD = "tadd"  # value: a minute of the day on the five-minute grid
    TIME_DEL = "tdel"  # value: a minute of the day
    TOMORROW = "tmr"  # value: a TomorrowMode
    TODAY = "today"
    POSSIBLE = "poss"
    PIN = "pin"  # v3's 📅 pin switch: parse-only, for `upgrade`
    ONLY_SCHEDULED = "only"  # no value: digests only
    EMERGENCY = "em"
    ACCIDENT_DISTRICT = "accd"
    ACCIDENT_CITY = "accc"
    QUIET = "q"  # value: a QUIET_PRESETS key
    QUIET_SET = "qset"  # value: "start-end", whole hours as minutes of the day
    QUIET_SOUND = "qsnd"
    MARKS = "marks"  # value: a MARK_PRESETS key
    VIEW = "view"  # value: a ScheduleView
    DURATIONS = "dur"  # value: a Durations
    RESET = "reset"
    ASK_ADDRESS = "ask"  # v3 (Screen.ADDRESS): parse-only, for `upgrade`
    BANK = "bank"  # v3, value "left", "right" or "unknown": parse-only, for `upgrade`
    LANGUAGE = "lang"  # value: a Lang
    # The 📍 address screens; the handler runs each one (`AddressOp`).
    ADD = "aadd"  # no value
    EDIT = "aedit"  # value: an address id; the handler starts the address flow for it
    PRIMARY = "aprim"  # value: an address id
    NOTIFY = "anot"  # value: "<id>-1" or "<id>-0"
    ADDR_PIN = "apin"  # value: "<id>-1" or "<id>-0"
    ADDR_BANK = "abnk"  # value: "<id>-left", "<id>-right" or "<id>-unknown"
    DELETE = "adrm"  # value: an address id


class Menu(CallbackData, prefix="m"):
    """A settings button: the screen ``s``, the action ``a`` ("" opens the screen) and its
    value ``v`` (the screen's parameter when there is no action)."""

    s: Screen
    a: str = ""
    v: str = ""


BankChoice = Literal["left", "right", "unknown"]


class AddrOp(StrEnum):
    """What an address tap asks the handler to do (never packed into a button)."""

    ADD = "add"
    EDIT = "edit"
    PRIMARY = "primary"
    NOTIFY = "notify"
    PIN = "pin"
    BANK = "bank"
    DELETE = "delete"


@dataclass(frozen=True, slots=True)
class AddressOp:
    """An address operation for the handler: its kind, the address id it names (None
    for ADD) and its value: "1"/"0" for NOTIFY and PIN, "left"/"right"/"unknown" for
    BANK, None otherwise. The id is only what the button carried: the handler checks
    that the chat has that address before it touches anything."""

    kind: AddrOp
    address_id: int | None = None
    value: str | None = None


_ID = re.compile(r"[1-9]\d{0,8}", re.ASCII)
"""A canonical address id in a value: no sign, no leading zero, ASCII digits only."""


def address_id(value: str) -> int | None:
    """The address id that `value` canonically writes, as the address screens carry it;
    None for anything else ("07", "new", "-1", non-ASCII digits)."""
    return int(value) if _ID.fullmatch(value) else None


@dataclass(frozen=True, slots=True)
class Context:
    """What a screen is drawn for: the user's settings, the chat's addresses (the primary
    first), the screen's parameter and a note (HTML) shown above it. Callers pass
    everything after the settings by keyword."""

    settings: UserSettings
    addresses: tuple[Address, ...] = ()
    param: str = ""
    note: str | None = None

    def find(self, param: str) -> Address | None:
        """The address whose id `param` is, canonically written; None for any other."""
        wanted = address_id(param)
        return next((a for a in self.addresses if a.id == wanted), None)


@dataclass(frozen=True, slots=True)
class Applied:
    """What a tap or typed value does: the settings to store, then the screen to show.

    ``toast`` answers the tap, as an alert when ``alert``, in the language of
    ``settings``. ``address`` is an address operation for the handler to run first (the
    settings are then the very object it passed in, so nothing is stored for them);
    ``screen`` and ``param`` are what to show if it succeeds.
    """

    settings: UserSettings
    screen: Screen
    param: str = ""
    toast: str | None = None
    alert: bool = False
    address: AddressOp | None = None


Row = list[InlineKeyboardButton]

_LIMITS = {"min": REMIND_MIN, "max": REMIND_MAX, "count": MAX_DIGEST_TIMES}
_SWITCH = {"1": True, "0": False}
_REMIND_CHOICES = {str(minutes): minutes for minutes in (0, *REMIND_PRESETS)}
_MODES = frozenset(mode.value for mode in ScheduleMode)
_TOMORROW_MODES = frozenset(mode.value for mode in TomorrowMode)
_BANK_CHOICES: dict[str, BankChoice] = {"left": "left", "right": "right", "unknown": "unknown"}
_LANG_CHOICES: dict[str, Lang] = {lang: lang for lang in LANGS}
_GRID_STEP = 5  # minutes between the times offered after an hour is picked
NEW_ADDRESS = "new"
"""The name prompt's parameter (and the name wait's target) for an address yet to be added."""
_ADDRESS_SCREENS = frozenset({Screen.ACARD, Screen.ABANK, Screen.ADEL})
"""Screens whose parameter is always an address id."""
_ADDRESS_ACTS = frozenset(
    {Act.ADD, Act.EDIT, Act.PRIMARY, Act.NOTIFY, Act.ADDR_PIN, Act.ADDR_BANK, Act.DELETE}
)
"""Actions the handler runs on an address (`AddressOp`); they store no settings."""


def _clock(minute: int) -> time:
    return time(*divmod(minute, 60))


def _minute(at: time) -> int:
    return at.hour * 60 + at.minute


# Minutes of the day as callback values: any minute, the five-minute grid, whole hours.
_ANY_TIME = {str(minute): _clock(minute) for minute in range(MINUTES_PER_DAY)}
_GRID_TIME = {k: at for k, at in _ANY_TIME.items() if at.minute % _GRID_STEP == 0}
_WHOLE_HOUR = {k: at for k, at in _ANY_TIME.items() if at.minute == 0}
_HOUR = {str(hour): hour for hour in range(24)}

_SWITCHES: dict[Act, tuple[str, Screen]] = {
    Act.REMIND_POSSIBLE: ("remind_possible", Screen.REMIND),
    Act.TODAY: ("today_changes", Screen.SCHEDULE),
    Act.POSSIBLE: ("show_possible", Screen.SCHEDULE),
    Act.EMERGENCY: ("notify_emergency", Screen.ALERTS),
    Act.ACCIDENT_DISTRICT: ("notify_accident_district", Screen.ALERTS),
    Act.ACCIDENT_CITY: ("notify_accident_city", Screen.ALERTS),
    Act.QUIET_SOUND: ("quiet_emergency_sound", Screen.QUIET),
}
"""On/off settings: the field each switch sets, and its screen."""

_ONLY_SCHEDULED: dict[str, object] = {
    "schedule_mode": ScheduleMode.SCHEDULED,
    "today_changes": False,
    "tomorrow_mode": TomorrowMode.DIGEST,
}
"""«🕐 Только по расписанию»: the schedule comes with the digests only."""

_HOME: dict[Act, Screen] = {
    Act.REMIND_OFF: Screen.REMIND,
    Act.REMIND_ON: Screen.REMIND,
    Act.MODE: Screen.SCHEDULE,
    Act.ONLY_SCHEDULED: Screen.SCHEDULE,
    Act.TIME_ADD: Screen.TIMES,
    Act.TIME_DEL: Screen.TIMES,
    Act.TOMORROW: Screen.SCHEDULE,
    Act.QUIET: Screen.QUIET,
    Act.QUIET_SET: Screen.QUIET,
    Act.MARKS: Screen.LOOK,
    Act.VIEW: Screen.LOOK,
    Act.DURATIONS: Screen.LOOK,
    Act.RESET: Screen.MAIN,
    Act.LANGUAGE: Screen.LANGUAGE,
    Act.ADD: Screen.ALIST,
    Act.EDIT: Screen.ACARD,
    Act.PRIMARY: Screen.ACARD,
    Act.NOTIFY: Screen.ACARD,
    Act.ADDR_PIN: Screen.ACARD,
    Act.ADDR_BANK: Screen.ABANK,
    Act.DELETE: Screen.ADEL,
    **{act: screen for act, (_, screen) in _SWITCHES.items()},
}
"""The screen an action's buttons name, and usually the one shown after the tap. The
parse-only acts of v3 (PIN, ASK_ADDRESS, BANK) have none, so `apply` refuses them."""

_PARENT: dict[Screen, Screen] = {
    Screen.REMIND: Screen.MAIN,
    Screen.REMIND_PICK: Screen.REMIND,
    Screen.SCHEDULE: Screen.MAIN,
    Screen.MODE: Screen.SCHEDULE,
    Screen.TIMES: Screen.SCHEDULE,
    Screen.HOURS: Screen.TIMES,
    Screen.MINUTES: Screen.HOURS,
    Screen.TOMORROW: Screen.SCHEDULE,
    Screen.ALERTS: Screen.MAIN,
    Screen.QUIET: Screen.MAIN,
    Screen.QUIET_START: Screen.QUIET,
    Screen.QUIET_END: Screen.QUIET_START,
    Screen.LOOK: Screen.MAIN,
    Screen.MARKS: Screen.LOOK,
    Screen.RESET: Screen.MAIN,
    Screen.LANGUAGE: Screen.MAIN,
    Screen.ALIST: Screen.MAIN,
}
"""Where «← Назад» leads; MAIN and CLOSE have none, and INPUT and the screens of one
address go by their parameter (`_back`)."""

_INPUT_BACK = {
    Input.REMIND_OFF: Menu(s=Screen.REMIND_PICK, v="off"),
    Input.REMIND_ON: Menu(s=Screen.REMIND_PICK, v="on"),
    Input.TIME: Menu(s=Screen.TIMES),
    Input.QUIET: Menu(s=Screen.QUIET_START),
    Input.MARKS: Menu(s=Screen.MARKS),
}


# --- Taps and typed values ------------------------------------------------------


def apply(settings: UserSettings, data: Menu) -> Applied | None:
    """What a tap on `data` does to `settings`, or None if the menu never offers it.

    A tap without an action opens its screen, with a parameter the screen takes. An
    action must name its own screen and carry a value offered there; it shows its screen
    afterwards, except that choosing scheduled delivery without any time set opens the
    times. The v3 screens and acts are refused: the handler `upgrade`s them first.
    """
    if data.s in LEGACY_SCREENS:
        return None
    if not data.a:
        return Applied(settings, data.s, data.v) if _takes(data.s, data.v) else None
    try:
        act = Act(data.a)
    except ValueError:
        return None
    if data.s is not _HOME.get(act):
        return None
    return _act(settings, act, data.v)


def apply_input(settings: UserSettings, kind: Input, text: str) -> Applied | InputError | Problem:
    """What typed `text` does to `settings` as `kind`, or why it is refused.

    Minutes go from REMIND_MIN to REMIND_MAX; a time is «7:30», «0730» or a bare hour
    («21»); quiet hours are two times with «-» or a space between them; emojis follow
    `parse_marks`.
    """
    match kind:
        case Input.REMIND_OFF | Input.REMIND_ON:
            minutes = parse_minutes(text)
            if isinstance(minutes, InputError):
                return minutes
            field = "remind_off" if kind is Input.REMIND_OFF else "remind_on"
            return _saved(replace(settings, **{field: minutes}), Screen.REMIND)
        case Input.TIME:
            at = _parse_clock(text)
            if isinstance(at, InputError):
                return at
            times = _with_time(settings.digest_times, at)
            if times is None:
                return Problem.FULL
            return _saved(replace(settings, digest_times=times), Screen.TIMES)
        case Input.QUIET:
            window = _parse_window(text)
            if isinstance(window, InputError):
                return window
            start, end = window
            if start == end:
                return Problem.SAME
            return _saved(replace(settings, quiet_start=start, quiet_end=end), Screen.QUIET)
        case Input.MARKS:
            marks = parse_marks(text)
            if isinstance(marks, InputError):
                return marks
            return _saved(_with_marks(settings, marks), Screen.LOOK)


def _takes(screen: Screen, param: str) -> bool:
    """Whether `screen` opens with `param`."""
    match screen:
        case Screen.REMIND_PICK:
            return param in ("off", "on")
        case Screen.MINUTES:
            return param in _HOUR
        case Screen.QUIET_END:
            return param in _WHOLE_HOUR
        case Screen.INPUT:
            return param in _INPUT_BACK
        case Screen.ACARD | Screen.ABANK | Screen.ADEL:
            return _ID.fullmatch(param) is not None
        case Screen.ANAME:
            return param == NEW_ADDRESS or _ID.fullmatch(param) is not None
        case _:  # the address list included
            return not param


def _act(settings: UserSettings, act: Act, value: str) -> Applied | None:
    """`act` with `value` applied to `settings`; None for a value the menu never offers."""
    match act:
        case Act.REMIND_OFF | Act.REMIND_ON if value in _REMIND_CHOICES:
            field = "remind_off" if act is Act.REMIND_OFF else "remind_on"
            return _saved(replace(settings, **{field: _REMIND_CHOICES[value]}), Screen.REMIND)
        case Act.MODE if value in _MODES:
            return _scheduled(replace(settings, schedule_mode=ScheduleMode(value)))
        case Act.ONLY_SCHEDULED if not value:
            return _scheduled(replace(settings, **_ONLY_SCHEDULED))
        case Act.TIME_ADD if value in _GRID_TIME:
            times = _with_time(settings.digest_times, _GRID_TIME[value])
            if times is None:
                full = _limits(_texts(settings).TIMES_FULL)
                return Applied(settings, Screen.TIMES, toast=full, alert=True)
            return _saved(replace(settings, digest_times=times), Screen.TIMES)
        case Act.TIME_DEL if value in _ANY_TIME:
            times = tuple(at for at in settings.digest_times if at != _ANY_TIME[value])
            return _saved(replace(settings, digest_times=times), Screen.TIMES)
        case Act.TOMORROW if value in _TOMORROW_MODES:
            return _saved(replace(settings, tomorrow_mode=TomorrowMode(value)), Screen.SCHEDULE)
        case Act.QUIET if value in QUIET_PRESETS:
            start, end = QUIET_PRESETS[value] or (None, None)
            return _saved(replace(settings, quiet_start=start, quiet_end=end), Screen.QUIET)
        case Act.QUIET_SET if (window := _hour_window(value)) is not None:
            start, end = window
            return _saved(replace(settings, quiet_start=start, quiet_end=end), Screen.QUIET)
        case Act.MARKS if value in MARK_PRESETS:
            return _saved(_with_marks(settings, MARK_PRESETS[value]), Screen.LOOK)
        case Act.VIEW if value in SCHEDULE_VIEWS:
            return _saved(replace(settings, schedule_view=value), Screen.LOOK)
        case Act.DURATIONS if value in DURATIONS:
            return _saved(replace(settings, durations=value), Screen.LOOK)
        case Act.RESET if not value:  # everything but the language
            kept = UserSettings(language=settings.language)
            return Applied(kept, Screen.MAIN, toast=_texts(kept).SETTINGS_RESET)
        case Act.LANGUAGE if value in _LANG_CHOICES:
            return _saved(replace(settings, language=_LANG_CHOICES[value]), Screen.LANGUAGE)
        case _ if act in _ADDRESS_ACTS:
            return _address_act(settings, act, value)
        case _ if act in _SWITCHES and value in _SWITCH:
            field, screen = _SWITCHES[act]
            return _saved(replace(settings, **{field: _SWITCH[value]}), screen)
    return None


def _address_act(settings: UserSettings, act: Act, value: str) -> Applied | None:
    """An address action for the handler to run, with the screen to show after it.

    The settings come back as they are (the same object), so nothing is stored for them.
    """
    t = _texts(settings)
    match act:
        case Act.ADD if not value:  # the handler picks the flow by the number of addresses
            return Applied(settings, Screen.ANAME, NEW_ADDRESS, address=AddressOp(AddrOp.ADD))
        case Act.EDIT if _ID.fullmatch(value):
            return Applied(
                settings, Screen.ACARD, value, address=AddressOp(AddrOp.EDIT, int(value))
            )
        case Act.PRIMARY if _ID.fullmatch(value):
            op = AddressOp(AddrOp.PRIMARY, int(value))
            return Applied(settings, Screen.ACARD, value, toast=t.ADDRESS_PRIMARY_SET, address=op)
        case Act.NOTIFY | Act.ADDR_PIN if (target := _target(value, _SWITCH)) is not None:
            address_id, on = target
            kind = AddrOp.NOTIFY if act is Act.NOTIFY else AddrOp.PIN
            op = AddressOp(kind, address_id, on)
            return Applied(
                settings, Screen.ACARD, str(address_id), toast=t.SETTINGS_SAVED, address=op
            )
        case Act.ADDR_BANK if (target := _target(value, _BANK_CHOICES)) is not None:
            address_id, bank = target
            op = AddressOp(AddrOp.BANK, address_id, bank)
            return Applied(settings, Screen.ACARD, str(address_id), toast=t.BANK_SAVED, address=op)
        case Act.DELETE if _ID.fullmatch(value):
            op = AddressOp(AddrOp.DELETE, int(value))
            return Applied(settings, Screen.ALIST, toast=t.ADDRESS_DELETED, address=op)
    return None


def _target(value: str, allowed: Container[str]) -> tuple[int, str] | None:
    """The address id and the choice of an "<id>-<choice>" value; None unless the id is
    canonical and the choice is `allowed`."""
    head, separator, tail = value.partition("-")
    if not separator or not _ID.fullmatch(head) or tail not in allowed:
        return None
    return int(head), tail


def _texts(settings: UserSettings) -> Texts:
    """The catalog of the language `settings` are shown in."""
    return tx(lang_of(settings))


def _saved(settings: UserSettings, screen: Screen) -> Applied:
    return Applied(settings, screen, toast=_texts(settings).SETTINGS_SAVED)


def _scheduled(settings: UserSettings) -> Applied:
    """Saved; the times open instead of the schedule screen when digests need one."""
    needs_times = settings.schedule_mode is ScheduleMode.SCHEDULED and not settings.digest_times
    return _saved(settings, Screen.TIMES if needs_times else Screen.SCHEDULE)


def _with_time(times: tuple[time, ...], at: time) -> tuple[time, ...] | None:
    """`times` with `at` added, sorted and without repeats; None if that is too many."""
    if at in times:
        return times
    if len(times) >= MAX_DIGEST_TIMES:
        return None
    return tuple(sorted((*times, at)))


def _with_marks(settings: UserSettings, marks: Sequence[str | None]) -> UserSettings:
    """Settings showing `marks` (on, off, possible); a default mark is stored as None."""
    on, off, possible = (
        None if mark == default else mark
        for mark, default in zip(marks, MARK_PRESETS["check"], strict=True)
    )
    return replace(settings, mark_on=on, mark_off=off, mark_possible=possible)


def _hour_window(value: str) -> tuple[time, time] | None:
    """Quiet hours from a "start-end" value of two different whole hours, else None."""
    start, separator, end = value.partition("-")
    if not separator or start == end or start not in _WHOLE_HOUR or end not in _WHOLE_HOUR:
        return None
    return _WHOLE_HOUR[start], _WHOLE_HOUR[end]


_BARE_HOUR = re.compile(r"\d{1,2}")
_WINDOW_SEPARATOR = re.compile(r"\s*[-–—]\s*|\s+")


def _parse_clock(text: str) -> time | InputError:
    """A typed time of day as `parse_time` reads it, or a bare hour («7», «21»)."""
    text = text.strip()
    if _BARE_HOUR.fullmatch(text):
        hour = int(text)
        return time(hour) if hour < 24 else InputError.NOT_TIME
    return parse_time(text)


def _parse_window(text: str) -> tuple[time, time] | InputError:
    """Typed quiet hours: two times with «-», «–» or spaces between them."""
    parts = _WINDOW_SEPARATOR.split(text.strip())
    if len(parts) != 2:
        return InputError.NOT_TIME
    start, end = (_parse_clock(part) for part in parts)
    if isinstance(start, InputError) or isinstance(end, InputError):
        return InputError.NOT_TIME
    return start, end


# --- v3 address buttons -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Upgraded:
    """What an old address button does now: the tap to apply in its place (``data``),
    or None to answer with ``toast`` only (as an alert when ``alert``) and store
    nothing. A toast set here answers the tap instead of the applied one."""

    data: Menu | None
    toast: str | None = None
    alert: bool = False


def upgrade(settings: UserSettings, data: Menu, addresses: Sequence[Address]) -> Upgraded | None:
    """The address screens' tap for a button of the one-address settings of v3.

    `addresses` are the chat's, the primary first. A button acts on the only address
    when there is exactly one and never guesses among several: it opens the list, with
    a toast saying why when it meant to change something. None for anything but these
    exact v3 values (m:addr::, m:addr:ask:, m:addr:bank:<bank>, m:bank::, and the
    📅 pin switch m:sch:pin:<0|1>), so `apply` refuses a malformed one as usual. Toasts
    are in the language of `settings`.

    The contract with the settings handler:
    - It calls `upgrade` before `apply` for a legacy tap (``Screen.ADDRESS`` or
      ``Screen.BANK``, or ``Act.PIN`` on ``Screen.SCHEDULE``), then applies
      ``upgraded.data`` and answers ``upgraded.toast or applied.toast``.
    - ``Screen.ADDRESS``/``BANK`` and ``Act.ASK_ADDRESS``/``BANK``/``PIN`` must stay enum
      members, parse-only, or old buttons stop unpacking through ``Menu.filter()`` and
      never get here.
    - The name wait starts when the screen to show (after an address operation, or
      ``applied.screen`` for a plain open) is ``Screen.ANAME``, with its target ("new"
      or an address id) in the parameter.
    """
    t = _texts(settings)
    only = addresses[0] if len(addresses) == 1 else None
    match (data.s, data.a, data.v):
        case (Screen.ADDRESS, "", ""):
            return Upgraded(Menu(s=Screen.ALIST))
        case (Screen.ADDRESS, Act.ASK_ADDRESS, ""):
            if not addresses:
                return Upgraded(Menu(s=Screen.ALIST, a=Act.ADD))
            if only is not None:
                return Upgraded(Menu(s=Screen.ACARD, a=Act.EDIT, v=str(only.id)))
            return Upgraded(Menu(s=Screen.ALIST), t.MENU_UPDATED)
        case (Screen.ADDRESS, Act.BANK, bank) if bank in _BANK_CHOICES:
            if not addresses:
                return Upgraded(None, t.ADDRESS_NEEDED, alert=True)
            if only is not None:
                return Upgraded(Menu(s=Screen.ABANK, a=Act.ADDR_BANK, v=f"{only.id}-{bank}"))
            return Upgraded(Menu(s=Screen.ALIST), t.CHOOSE_ADDRESS_FIRST, alert=True)
        case (Screen.BANK, "", ""):
            if only is not None:
                return Upgraded(Menu(s=Screen.ABANK, v=str(only.id)))
            return Upgraded(Menu(s=Screen.ALIST))
        case (Screen.SCHEDULE, Act.PIN, on) if on in _SWITCH:  # the pin is per address now
            if only is not None:
                return Upgraded(Menu(s=Screen.ACARD, a=Act.ADDR_PIN, v=f"{only.id}-{on}"))
            return Upgraded(Menu(s=Screen.ALIST), t.MENU_UPDATED)
    return None


# --- Drawing --------------------------------------------------------------------


def render(screen: Screen, ctx: Context) -> tuple[str, InlineKeyboardMarkup | None]:
    """The text (HTML) and buttons of `screen` drawn for `ctx`; CLOSE has no buttons.

    ``ctx.param`` must be one the screen takes (see `apply`). A screen of one address
    whose id is not among ``ctx.addresses`` draws the address list instead. Every screen
    but MAIN and CLOSE ends with «← Назад» to the screen it is opened from. All of it is
    in the language of ``ctx.settings``.
    """
    screen, ctx = _resolve(screen, ctx)
    t = _texts(ctx.settings)
    text, rows = _SCREENS[screen](ctx, t)
    back = _back(screen, ctx.param)
    if back is not None:
        rows.append([_button(t.BTN_BACK, back)])
    if ctx.note:
        text = f"{ctx.note}\n\n{text}"
    return text, InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def render_problem(
    kind: Input, problem: InputError | Problem, t: Texts
) -> tuple[str, InlineKeyboardMarkup]:
    """The answer to refused typed text, in `t`: what is wrong, the prompt again, «← Назад»."""
    error = _limits(t.INPUT_ERROR[problem])
    text = t.INPUT_FAILED.format(error=error, prompt=_limits(t.INPUT_PROMPT[kind]))
    back = [[_button(t.BTN_BACK, _INPUT_BACK[kind])]]
    return text, InlineKeyboardMarkup(inline_keyboard=back)


def render_name_problem(
    target: str, problem: InputError | Problem, t: Texts
) -> tuple[str, InlineKeyboardMarkup]:
    """The answer to a refused address name (an `inputs.parse_name` error, or
    `Problem.TAKEN`), in `t`: what is wrong, the name prompt again, and «← Назад» to the
    card of `target` (an address id) or to the list (`target` "new")."""
    error = _limits(t.INPUT_ERROR[problem])
    text = t.INPUT_FAILED.format(error=error, prompt=t.NAME_PROMPT)
    back = [[_button(t.BTN_BACK, _back(Screen.ANAME, target))]]
    return text, InlineKeyboardMarkup(inline_keyboard=back)


def address_line(address: Address, t: Texts) -> str:
    """One address as a line of the address list (and of /start), HTML in `t`: its name,
    its label and its group, marked 🔕 when its notifications are off."""
    line = t.ADDRESS_ITEM.format(
        name=address_name_html(address.name, t),
        address=html.escape(format_address(address)),
        group=html.escape(address.group_key),
    )
    return line if address.notify else t.ADDRESS_ITEM_MUTED.format(item=line)


def missing_address(screen: Screen, ctx: Context) -> bool:
    """Whether `screen` shows one address that the chat does not have (deleted, another
    chat's or malformed); `render` draws the address list instead."""
    names_one = screen in _ADDRESS_SCREENS or (screen is Screen.ANAME and ctx.param != NEW_ADDRESS)
    return names_one and ctx.find(ctx.param) is None


def _resolve(screen: Screen, ctx: Context) -> tuple[Screen, Context]:
    """The screen to draw: the address list instead of a screen of one address whose id
    the chat does not have (`missing_address`), so drawing is total."""
    if missing_address(screen, ctx):
        return Screen.ALIST, replace(ctx, param="")
    return screen, ctx


def _back(screen: Screen, param: str) -> Menu | None:
    """Where «← Назад» leads from `screen` opened with `param`; None for MAIN and CLOSE."""
    match screen:
        case Screen.INPUT:
            return _INPUT_BACK[Input(param)]
        case Screen.ACARD:
            return Menu(s=Screen.ALIST)
        case Screen.ABANK | Screen.ADEL:
            return Menu(s=Screen.ACARD, v=param)
        case Screen.ANAME:  # a new address goes back to the list, a rename to its card
            return Menu(s=Screen.ACARD, v=param) if _ID.fullmatch(param) else Menu(s=Screen.ALIST)
    parent = _PARENT.get(screen)
    return None if parent is None else Menu(s=parent)


def _main(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    rows = [
        [
            _open(t.BTN_SECTION_REMIND, Screen.REMIND),
            _open(t.BTN_SECTION_SCHEDULE, Screen.SCHEDULE),
        ],
        [_open(t.BTN_SECTION_ALERTS, Screen.ALERTS)],
        [_open(t.BTN_SECTION_QUIET, Screen.QUIET), _open(t.BTN_SECTION_LOOK, Screen.LOOK)],
        [_open(t.BTN_ADDRESSES, Screen.ALIST), _open(t.BTN_RESET, Screen.RESET)],
        [_open(t.BTN_SECTION_LANGUAGE, Screen.LANGUAGE)],
        [_open(t.BTN_CLOSE, Screen.CLOSE)],
    ]
    return _summary(ctx, t), rows


def _close(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    return _summary(ctx, t), []


def _summary(ctx: Context, t: Texts) -> str:
    """The main screen's text: one line per section, then the language."""
    s = ctx.settings
    lines = [
        t.SUMMARY_REMIND.format(value=_remind_summary(s, t)),
        t.SUMMARY_SCHEDULE.format(value=_schedule_summary(s, t)),
        t.SUMMARY_ALERTS.format(value=_alerts_summary(s, t)),
        t.SUMMARY_QUIET.format(value=_quiet_summary(s, t)),
        t.SUMMARY_LOOK.format(value=_look_summary(s, t)),
        _address_summary(ctx.addresses, t),
        t.SUMMARY_LANGUAGE.format(value=t.LANG_NAMES[lang_of(s)]),
    ]
    return t.MENU_MAIN.format(summary="\n".join(lines))


def _remind_summary(s: UserSettings, t: Texts) -> str:
    off, on = s.remind_off, s.remind_on
    if off and on:
        if off == on:
            return t.SUMMARY_REMIND_BOTH.format(minutes=off)
        return t.SUMMARY_REMIND_SPLIT.format(off=off, on=on)
    if off:
        return t.SUMMARY_REMIND_OFF.format(minutes=off)
    if on:
        return t.SUMMARY_REMIND_ON.format(minutes=on)
    return t.VALUE_OFF


def _schedule_summary(s: UserSettings, t: Texts) -> str:
    if s.schedule_mode is ScheduleMode.SCHEDULED:
        return t.SUMMARY_SCHEDULED.format(times=_times(s.digest_times, t))
    return t.MODE_NAMES[s.schedule_mode]


def _alerts_summary(s: UserSettings, t: Texts) -> str:
    switches = (s.notify_emergency, s.notify_accident_district, s.notify_accident_city)
    if all(switches):
        return t.SUMMARY_ALERTS_ALL
    if not any(switches):
        return t.VALUE_OFF
    return ", ".join(name for name, on in zip(t.ALERT_NAMES, switches, strict=True) if on)


def _quiet_summary(s: UserSettings, t: Texts) -> str:
    window = _quiet_window(s, t)
    if window is None:
        return t.QUIET_OFF
    return t.SUMMARY_QUIET_LOUD.format(window=window) if s.quiet_emergency_sound else window


def _look_summary(s: UserSettings, t: Texts) -> str:
    parts = [html.escape(_marks(style_for(s))), t.VIEW_NAMES[s.schedule_view]]
    if s.durations != "off":
        parts.append(t.SUMMARY_DURATIONS.format(value=t.DURATION_NAMES[s.durations]))
    return ", ".join(parts)


def _address_summary(addresses: Sequence[Address], t: Texts) -> str:
    """The addresses line: none, the only address with its group (as before v6), or
    the names of 2 or more in their order, the primary first."""
    if len(addresses) >= 2:
        names = ", ".join(address_name_html(a.name, t) for a in addresses)
        return t.SUMMARY_ADDRESSES.format(value=names)
    if not addresses:
        return t.SUMMARY_ADDRESS.format(value=t.ADDRESS_NONE)
    (address,) = addresses
    value = t.SUMMARY_ADDRESS_VALUE.format(
        address=html.escape(format_address(address)), group=html.escape(address.group_key)
    )
    return t.SUMMARY_ADDRESS.format(value=value)


def _remind(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    s = ctx.settings
    before_off = t.BTN_REMIND_OFF_PICK.format(value=_minutes(s.remind_off, t))
    before_on = t.BTN_REMIND_ON_PICK.format(value=_minutes(s.remind_on, t))
    rows = [
        [_open(before_off, Screen.REMIND_PICK, "off")],
        [_open(before_on, Screen.REMIND_PICK, "on")],
    ]
    if s.remind_off:  # possible outages are reminded of with the outage minutes
        possible = t.BTN_REMIND_POSSIBLE.format(
            mark=style_for(s).possible, value=_on_off(s.remind_possible, t)
        )
        rows.append([_switch(possible, Act.REMIND_POSSIBLE, s.remind_possible)])
    return t.MENU_REMIND, rows


def _remind_pick(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    s, which = ctx.settings, ctx.param
    if which == "off":
        act, kind, current = Act.REMIND_OFF, Input.REMIND_OFF, s.remind_off
    else:
        act, kind, current = Act.REMIND_ON, Input.REMIND_ON, s.remind_on

    def choice(label: str, minutes: int) -> InlineKeyboardButton:
        return _set(_chosen(label, current == minutes, t), act, str(minutes))

    presets = [choice(t.REMIND_MINUTES.format(minutes=m), m) for m in REMIND_PRESETS]
    custom = t.BTN_CUSTOM
    if current not in _REMIND_CHOICES.values():
        custom = _chosen(t.BTN_CUSTOM_VALUE.format(value=_minutes(current, t)), True, t)
    rows = [
        [choice(t.BTN_REMIND_NONE, 0)],
        *_rows(presets, 3),
        [_open(custom, Screen.INPUT, kind)],
    ]
    return t.MENU_REMIND_PICK[which], rows


def _schedule(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    s = ctx.settings
    mode = t.BTN_SCHEDULE_MODE.format(value=t.MODE_NAMES[s.schedule_mode])
    tomorrow = t.BTN_SCHEDULE_TOMORROW.format(value=t.TOMORROW_NAMES[s.tomorrow_mode])
    today = t.BTN_SCHEDULE_TODAY.format(value=_yes_no(s.today_changes, t))
    possible = t.BTN_SCHEDULE_POSSIBLE.format(
        mark=style_for(s).possible,
        value=t.VALUE_SHOW if s.show_possible else t.VALUE_HIDE,
    )
    only = all(getattr(s, field) == value for field, value in _ONLY_SCHEDULED.items())
    rows = [[_open(mode, Screen.MODE)]]
    if s.schedule_mode is ScheduleMode.SCHEDULED:
        times = t.BTN_SCHEDULE_TIMES.format(value=_times(s.digest_times, t, limit=3))
        rows.append([_open(times, Screen.TIMES)])
    rows += [
        [_open(tomorrow, Screen.TOMORROW)],
        [_switch(today, Act.TODAY, s.today_changes)],
        [_switch(possible, Act.POSSIBLE, s.show_possible)],
        [_set(_chosen(t.BTN_ONLY_SCHEDULED, only, t), Act.ONLY_SCHEDULED)],
    ]
    return t.MENU_SCHEDULE, rows


def _mode(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    current = ctx.settings.schedule_mode
    row = [
        _set(_chosen(t.BTN_MODE[mode], mode is current, t), Act.MODE, mode.value)
        for mode in ScheduleMode
    ]
    return t.MENU_MODE, [row]


def _times_screen(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    s = ctx.settings
    parts = [_limits(t.MENU_TIMES)]
    if not s.digest_times:
        parts.append(t.TIMES_EMPTY)
    if s.schedule_mode is not ScheduleMode.SCHEDULED:
        parts.append(t.TIMES_INACTIVE)
    remove = [
        _set(t.BTN_TIME_REMOVE.format(time=f"{at:%H:%M}"), Act.TIME_DEL, str(_minute(at)))
        for at in s.digest_times
    ]
    rows = _rows(remove, 3)
    if len(s.digest_times) < MAX_DIGEST_TIMES:
        rows.append(
            [
                _open(t.BTN_TIME_ADD, Screen.HOURS),
                _open(t.BTN_TIME_TYPE, Screen.INPUT, Input.TIME),
            ]
        )
    return "\n\n".join(parts), rows


def _hours(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    hours = [_open(f"{hour:02d}", Screen.MINUTES, str(hour)) for hour in range(24)]
    return t.MENU_HOURS, _rows(hours, 6)


def _minutes_screen(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    hour = int(ctx.param)
    chosen = set(ctx.settings.digest_times)
    times = [time(hour, minute) for minute in range(0, 60, _GRID_STEP)]
    buttons = [
        _set(_chosen(f"{at:%H:%M}", at in chosen, t), Act.TIME_ADD, str(_minute(at)))
        for at in times
    ]
    return t.MENU_MINUTES, _rows(buttons, 4)


def _tomorrow(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    s = ctx.settings
    text = t.MENU_TOMORROW
    if s.tomorrow_mode is TomorrowMode.DIGEST and not digests_on(s):
        text += "\n\n" + t.TOMORROW_INSTANT_FOR_NOW
    row = [
        _set(_chosen(t.BTN_TOMORROW[mode], mode is s.tomorrow_mode, t), Act.TOMORROW, mode.value)
        for mode in TomorrowMode
    ]
    return text, [row]


def _alerts(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    s = ctx.settings
    switches = [
        (t.BTN_ALERT_EMERGENCY, Act.EMERGENCY, s.notify_emergency),
        (t.BTN_ALERT_DISTRICT, Act.ACCIDENT_DISTRICT, s.notify_accident_district),
        (t.BTN_ALERT_CITY, Act.ACCIDENT_CITY, s.notify_accident_city),
    ]
    rows = [[_switch(label.format(value=_on_off(on, t)), act, on)] for label, act, on in switches]
    return t.MENU_ALERTS, rows


def _quiet(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    s = ctx.settings
    window = _quiet_window(s, t)
    text = t.MENU_QUIET.format(quiet=window or t.QUIET_OFF)
    preset = quiet_preset(s)
    presets = [
        _set(_chosen(t.BTN_QUIET[key], key == preset, t), Act.QUIET, key) for key in QUIET_PRESETS
    ]
    custom = t.BTN_QUIET_CUSTOM
    if preset is None:
        custom = _chosen(t.BTN_QUIET_CUSTOM_VALUE.format(window=window), True, t)
    rows = [*_rows(presets, 3), [_open(custom, Screen.QUIET_START)]]
    if window is not None:
        text += "\n\n" + t.QUIET_SOUND_HINT
        label = t.BTN_QUIET_SOUND.format(value=_on_off(s.quiet_emergency_sound, t))
        rows.append([_switch(label, Act.QUIET_SOUND, s.quiet_emergency_sound)])
    return text, rows


def _quiet_start(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    starts = [_open(f"{hour:02d}:00", Screen.QUIET_END, str(hour * 60)) for hour in range(24)]
    rows = [*_rows(starts, 4), [_open(t.BTN_TIME_TYPE, Screen.INPUT, Input.QUIET)]]
    return t.MENU_QUIET_START, rows


def _quiet_end(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    start = int(ctx.param)
    ends = [
        _set(f"{hour:02d}:00", Act.QUIET_SET, f"{start}-{hour * 60}")
        for hour in range(24)
        if hour * 60 != start
    ]
    return t.MENU_QUIET_END.format(start=f"{_clock(start):%H:%M}"), _rows(ends, 4)


def _look(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    s = ctx.settings
    style = style_for(s)
    view = t.BTN_LOOK_VIEW.format(value=t.VIEW_NAMES[s.schedule_view])
    durations = t.BTN_LOOK_DURATIONS.format(value=t.DURATION_NAMES[s.durations])
    rows = [
        [_open(t.BTN_LOOK_MARKS.format(marks=_marks(style)), Screen.MARKS)],
        [_set(view, Act.VIEW, _next(SCHEDULE_VIEWS, s.schedule_view))],
        [_set(durations, Act.DURATIONS, _next(DURATIONS, s.durations))],
    ]
    return t.MENU_LOOK.format(preview=render_preview(style)), rows


def _marks_screen(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    s = ctx.settings
    current = mark_preset(s)
    presets = [
        _set(_chosen(" ".join(marks), key == current, t), Act.MARKS, key)
        for key, marks in MARK_PRESETS.items()
    ]
    custom = t.BTN_MARKS_CUSTOM
    if current is None:
        custom = _chosen(t.BTN_MARKS_CUSTOM_VALUE.format(marks=_marks(style_for(s))), True, t)
    return t.MENU_MARKS, [*_rows(presets, 2), [_open(custom, Screen.INPUT, Input.MARKS)]]


# The 📍 address screens. Names are the users' own text: `address_name` in buttons, which
# are not HTML, and `address_name_html` in messages. With 2 or more addresses the primary
# (the first) is marked ⭐ and the bank picker carries the address's name.


def _address_list(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    addresses = ctx.addresses
    if not addresses:
        return t.MENU_ADDRESSES_EMPTY, [[_set(t.BTN_ADDRESS_SET, Act.ADD)]]
    multi = len(addresses) >= 2
    lines, rows = [], []
    for index, address in enumerate(addresses):
        mark = f" {t.PRIMARY_MARK}" if multi and index == 0 else ""
        lines.append(address_line(address, t) + mark)
        button = t.BTN_ADDRESS_OPEN if address.notify else t.BTN_ADDRESS_OPEN_MUTED
        label = button.format(name=address_name(address.name, t) + mark)
        rows.append([_open(label, Screen.ACARD, str(address.id))])
    if len(addresses) < MAX_ADDRESSES:
        rows.append([_set(t.BTN_ADDRESS_ADD, Act.ADD)])
    text = t.MENU_ADDRESSES.format(
        count=len(addresses), limit=MAX_ADDRESSES, items="\n".join(lines)
    )
    return text, rows


def _address_card(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    address = _shown_address(ctx)
    param = str(address.id)
    multi = len(ctx.addresses) >= 2
    primary = address.id == ctx.addresses[0].id
    bank = t.BANK_NAMES[address.bank] if address.bank else t.BANK_NONE
    text = t.MENU_ADDRESS_CARD.format(
        name=address_name_html(address.name, t),
        address=html.escape(format_address(address)),
        group=html.escape(address.group_key),
        bank=bank,
    )
    if not address.notify:
        text += "\n\n" + t.ADDRESS_MUTED_NOTE
    if primary and multi:
        text += "\n\n" + t.ADDRESS_PRIMARY_NOTE
    notify = t.BTN_ADDRESS_NOTIFY.format(value=_on_off(address.notify, t))
    pin = t.BTN_ADDRESS_PIN.format(value=_on_off(address.pin, t))
    rows = [
        [_open(t.BTN_ADDRESS_RENAME, Screen.ANAME, param)],
        [_set(t.BTN_CHANGE_ADDRESS, Act.EDIT, param)],
        [_open(t.BTN_ADDRESS_BANK.format(bank=bank), Screen.ABANK, param)],
        # Off silences every message about the address; its pin still updates.
        [_address_switch(notify, Act.NOTIFY, address, address.notify)],
        [_address_switch(pin, Act.ADDR_PIN, address, address.pin)],  # per address only
    ]
    if multi and not primary:
        rows.append([_set(t.BTN_ADDRESS_PRIMARY, Act.PRIMARY, param)])
    rows.append([_open(t.BTN_ADDRESS_DELETE, Screen.ADEL, param)])  # the only one too
    return text, rows


def _address_name(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    if ctx.param == NEW_ADDRESS:
        return t.NAME_PROMPT_NEW, []
    address = _shown_address(ctx)
    return tagged(t.NAME_PROMPT, address_name_html(address.name, t)), []


def _address_delete(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    """Deleting only unpins the address's message; the last address may go too."""
    address = _shown_address(ctx)
    text = t.MENU_ADDRESS_DELETE_LAST if len(ctx.addresses) == 1 else t.MENU_ADDRESS_DELETE
    confirm = _set(t.BTN_ADDRESS_DELETE_CONFIRM, Act.DELETE, str(address.id))
    return text.format(name=address_name_html(address.name, t)), [[confirm]]


def _address_bank(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    address = _shown_address(ctx)
    text = t.MENU_BANK
    if len(ctx.addresses) >= 2:
        text = tagged(text, address_name_html(address.name, t))
    current = address.bank or "unknown"
    choices = {
        "left": t.BTN_BANK["left"],
        "right": t.BTN_BANK["right"],
        "unknown": t.BTN_BANK_UNKNOWN,
    }
    row = [
        _set(_chosen(label, key == current, t), Act.ADDR_BANK, f"{address.id}-{key}")
        for key, label in choices.items()
    ]
    return text, [row]


def _shown_address(ctx: Context) -> Address:
    """The address a screen of one address shows; `render` has made sure there is one."""
    address = ctx.find(ctx.param)
    if address is None:  # never through `render`: `_resolve` draws the list instead
        raise ValueError(f"no address {ctx.param!r} to show")
    return address


def _reset(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    return t.MENU_RESET, [[_set(t.BTN_RESET_CONFIRM, Act.RESET)]]


def _language(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    """Bilingual, each language named in itself, ✓ on the one the menu is shown in."""
    current = lang_of(ctx.settings)
    row = [
        _set(_chosen(t.LANG_NAMES[lang], lang == current, t), Act.LANGUAGE, lang) for lang in LANGS
    ]
    return t.MENU_LANGUAGE, [row]


def _input(ctx: Context, t: Texts) -> tuple[str, list[Row]]:
    return _limits(t.INPUT_PROMPT[Input(ctx.param)]), []


_SCREENS: dict[Screen, Callable[[Context, Texts], tuple[str, list[Row]]]] = {
    Screen.MAIN: _main,
    Screen.REMIND: _remind,
    Screen.REMIND_PICK: _remind_pick,
    Screen.SCHEDULE: _schedule,
    Screen.MODE: _mode,
    Screen.TIMES: _times_screen,
    Screen.HOURS: _hours,
    Screen.MINUTES: _minutes_screen,
    Screen.TOMORROW: _tomorrow,
    Screen.ALERTS: _alerts,
    Screen.QUIET: _quiet,
    Screen.QUIET_START: _quiet_start,
    Screen.QUIET_END: _quiet_end,
    Screen.LOOK: _look,
    Screen.MARKS: _marks_screen,
    Screen.ALIST: _address_list,
    Screen.ACARD: _address_card,
    Screen.ABANK: _address_bank,
    Screen.ANAME: _address_name,
    Screen.ADEL: _address_delete,
    Screen.RESET: _reset,
    Screen.LANGUAGE: _language,
    Screen.INPUT: _input,
    Screen.CLOSE: _close,
}


# --- Small helpers ----------------------------------------------------------------


def _button(label: str, data: Menu) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=data.pack())


def _open(label: str, screen: Screen, param: str = "") -> InlineKeyboardButton:
    """A button that opens `screen` with `param`."""
    return _button(label, Menu(s=screen, v=param))


def _set(label: str, act: Act, value: str = "") -> InlineKeyboardButton:
    """A button for `act` with `value`, on the action's own screen."""
    return _button(label, Menu(s=_HOME[act], a=act, v=value))


def _switch(label: str, act: Act, current: bool) -> InlineKeyboardButton:
    """An on/off button showing `current` that sets the opposite."""
    return _set(label, act, "0" if current else "1")


def _address_switch(label: str, act: Act, address: Address, current: bool) -> InlineKeyboardButton:
    """An on/off button of `address` showing `current` that sets the opposite."""
    return _set(label, act, f"{address.id}-{'0' if current else '1'}")


def _chosen(label: str, chosen: bool, t: Texts) -> str:
    return t.BTN_CHOSEN.format(label=label) if chosen else label


def _rows(buttons: Iterable[InlineKeyboardButton], width: int) -> list[Row]:
    return [list(row) for row in batched(buttons, width)]


def _next[T](values: Sequence[T], current: T) -> T:
    """The value after `current`, back to the first after the last."""
    return values[(values.index(current) + 1) % len(values)]


def _limits(template: str) -> str:
    return template.format(**_LIMITS)


def _minutes(minutes: int, t: Texts) -> str:
    return t.REMIND_MINUTES.format(minutes=minutes) if minutes else t.REMIND_NONE


def _on_off(on: bool, t: Texts) -> str:
    return t.VALUE_ON if on else t.VALUE_OFF


def _yes_no(yes: bool, t: Texts) -> str:
    return t.VALUE_YES if yes else t.VALUE_NO


def _marks(style: RenderStyle) -> str:
    """The user's marks for power on, an outage and a possible outage (plain text)."""
    return f"{style.on} {style.off} {style.possible}"


def _times(times: Sequence[time], t: Texts, limit: int | None = None) -> str:
    """Digest times as «07:00, 21:00», at most `limit` of them, then «…»."""
    if not times:
        return t.TIMES_NONE
    shown = ", ".join(f"{at:%H:%M}" for at in times[:limit])
    return f"{shown}…" if limit is not None and len(times) > limit else shown


def _quiet_window(s: UserSettings, t: Texts) -> str | None:
    """The quiet hours as «23:00–07:00», or None when they are off."""
    if s.quiet_start is None or s.quiet_end is None:
        return None
    return t.QUIET_WINDOW.format(start=f"{s.quiet_start:%H:%M}", end=f"{s.quiet_end:%H:%M}")
