"""Text rendering of schedule days and schedule messages for Telegram (HTML parse mode).

A user's look (marks, the whole day or outages only, durations, ❔ ranges shown or
hidden) and interface language are a `RenderStyle`; `style_for` reads it from their
settings. Every text a body or footer shows is in the style's language.

An address has a name: the user's own text, or the default name in the reader's language
when none is stored. A message about one of 2 or more addresses starts with that name as a
bold line of its own (`tagged`; the `tag` of the schedule renderers).

While DTEK has an open accident at an address, its schedule messages show DTEK's line
(`power_line`, from `svitlo.bot.power.pin_line`) right under the name and above the
heading. Like the heading and the name it sits outside the day bodies and their budget.
"""

from __future__ import annotations

import html
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from svitlo.bot.prefs import lang_of
from svitlo.bot.texts import Texts, tx
from svitlo.lang import DEFAULT_LANG, LANGS, Lang
from svitlo.schedule.model import (
    PUBLISHED_STATUSES,
    DayStatus,
    ScheduleDay,
    SlotState,
    day_ranges,
    without_possible,
)
from svitlo.storage.repo import Address, Durations, ScheduleView, UserSettings
from svitlo.timeutil import KYIV, MINUTES_PER_DAY

MAX_ADDRESS_CHARS = 80
MAX_BODY_UNITS = 975
"""The longest day body in UTF-16 units; a longer one drops durations, then custom marks."""

# Days whose status hides the slots: one status line (`_status_line`) instead of the ranges.
_STATUS_DAYS = frozenset({DayStatus.WAITING, DayStatus.EMERGENCY, DayStatus.UNKNOWN})
_WHOLE_DAY_ON = [(SlotState.ON, 0, MINUTES_PER_DAY)]
_OUTAGE_STATES = frozenset({SlotState.OFF, SlotState.POSSIBLE})
# The look preview's sample day: on until 08:00, an outage until 11:30, on until 18:00,
# a possible outage until 18:30, on until midnight.
_PREVIEW_DAY = ScheduleDay(
    "preview",
    date.min,
    DayStatus.SCHEDULE_APPLIES,
    (SlotState.ON,) * 16
    + (SlotState.OFF,) * 7
    + (SlotState.ON,) * 13
    + (SlotState.POSSIBLE,)
    + (SlotState.ON,) * 11,
    "preview",
)


@dataclass(frozen=True, slots=True)
class RenderStyle:
    """How schedule ranges look.

    The marks are plain text, escaped when rendered. ``view`` is the whole day or only
    the outages (power-on runs left out); ``durations`` says which ranges show their
    length (outages are off and possible runs). With ``show_possible`` off, possible
    outages read as power on and the ❔ note disappears. ``lang`` is the language of
    every text (headers, status lines, notes, lengths and the footer).
    """

    on: str = Texts.MARK_ON
    off: str = Texts.MARK_OFF
    possible: str = Texts.MARK_POSSIBLE
    unknown: str = Texts.MARK_UNKNOWN
    view: ScheduleView = "day"
    durations: Durations = "off"
    show_possible: bool = True
    lang: Lang = DEFAULT_LANG

    def mark(self, state: SlotState) -> str:
        """The plain-text mark of a slot state."""
        return {
            SlotState.ON: self.on,
            SlotState.OFF: self.off,
            SlotState.POSSIBLE: self.possible,
            SlotState.UNKNOWN: self.unknown,
        }[state]


DEFAULT_STYLE = RenderStyle()


def style_for(settings: UserSettings) -> RenderStyle:
    """The look a user chose, in their language; an unset mark is the default one."""
    return RenderStyle(
        on=Texts.MARK_ON if settings.mark_on is None else settings.mark_on,
        off=Texts.MARK_OFF if settings.mark_off is None else settings.mark_off,
        possible=(
            Texts.MARK_POSSIBLE if settings.mark_possible is None else settings.mark_possible
        ),
        view=settings.schedule_view,
        durations=settings.durations,
        show_possible=settings.show_possible,
        lang=lang_of(settings),
    )


def utf16_len(text: str) -> int:
    """Length in UTF-16 code units, which is how Telegram measures a message."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def length_text(minutes: int, t: Texts) -> str:
    """Minutes under an hour, else hours with a decimal comma, in `t`'s units: «30 мин»,
    «9 ч», «3,5 ч» in ru."""
    if minutes < 60:
        return t.LENGTH_MINUTES.format(minutes=minutes)
    return t.LENGTH_HOURS.format(hours=f"{minutes / 60:g}".replace(".", ","))


def render_day(
    day: ScheduleDay,
    now: datetime,
    address_label: str | None = None,
    *,
    style: RenderStyle = DEFAULT_STYLE,
) -> str:
    """HTML text in `style.lang` for `day` as seen at `now`, ending with the «Обновлено»
    footer.

    `address_label` is plain text (see `format_address`) and is escaped here.
    """
    return with_footer(render_day_body(day, now, address_label, style=style), now, style.lang)


def render_day_body(
    day: ScheduleDay,
    now: datetime,
    address_label: str | None = None,
    *,
    style: RenderStyle = DEFAULT_STYLE,
    planned: ScheduleDay | None = None,
) -> str:
    """`render_day` without the footer, in `style`.

    It shows the whole day with no past/future distinction, so it changes only when the
    schedule, the status, the style or the day label (today/tomorrow) changes, never
    when a range ends. It can be hashed to decide whether a message needs an edit.

    An EMERGENCY day shows `planned` under its status line: the planned schedule of the
    same group and date, ignored unless it is a published one. A body longer than
    `MAX_BODY_UNITS` is rendered again without durations, then also with the default
    marks; the last try is returned even if it is still too long.
    """
    head = [_header(day, now.astimezone(KYIV).date(), tx(style.lang))]
    if address_label:
        head.append(Texts.ADDRESS_LINE.format(address=html.escape(_truncate(address_label))))
    shown_planned = _planned_for(day, planned)

    def compose(attempt: RenderStyle) -> str:
        lines = _schedule_lines(day, attempt, shown_planned)
        return "\n".join(head) + "\n\n" + "\n".join(lines)

    *fuller, last = _fallbacks(style)
    for attempt in fuller:
        body = compose(attempt)
        if utf16_len(body) <= MAX_BODY_UNITS:
            return body
    return compose(last)


def render_schedule_body(
    heading: str | None,
    address_label: str | None,
    today: ScheduleDay,
    tomorrow: ScheduleDay | None,
    now: datetime,
    *,
    style: RenderStyle,
    planned_today: ScheduleDay | None = None,
    planned_tomorrow: ScheduleDay | None = None,
    tag: str | None = None,
    tomorrow_first: bool = False,
    power_line: str | None = None,
) -> str:
    """`render_schedule_message` without the footer; hash it to decide on an edit."""
    days = [(today, planned_today)]
    if tomorrow is not None:
        days.append((tomorrow, planned_tomorrow))
        if tomorrow_first:
            days.reverse()
    top = "\n".join(line for line in (power_line, heading) if line)
    parts = [top] if top else []
    for i, (day, planned) in enumerate(days):  # the first day carries the address line
        label = address_label if i == 0 else None
        parts.append(render_day_body(day, now, label, style=style, planned=planned))
    return tagged("\n\n".join(parts), tag)


def render_schedule_message(
    heading: str | None,
    address_label: str | None,
    today: ScheduleDay,
    tomorrow: ScheduleDay | None,
    now: datetime,
    *,
    style: RenderStyle,
    planned_today: ScheduleDay | None = None,
    planned_tomorrow: ScheduleDay | None = None,
    updated_at: datetime | None = None,
    tag: str | None = None,
    tomorrow_first: bool = False,
    power_line: str | None = None,
) -> str:
    """The text of every schedule message, the pinned one included.

    `heading` (HTML, may be None), then today's body with the address line, then
    tomorrow's body when given, then the «Обновлено» footer at `updated_at` (default
    `now`), the time the shown data was fetched. Today comes first, except in a tomorrow
    notice: the changed day goes first, so with `tomorrow_first` (and a tomorrow) the
    tomorrow body comes first and carries the address line, and today's follows without
    it. An EMERGENCY day shows its planned day (`planned_today`, `planned_tomorrow`) when
    known. Every text but `heading` and `tag` is in `style.lang`.

    A `tag` (the address name, HTML-safe) goes on its own first line, above the heading
    or the first day header; it sits outside the day bodies, so their budget holds.
    Without a tag there is no such line. A `power_line` (DTEK's line about an open record
    at the address, `power.pin_line`, HTML-safe and at most `power.MAX_PIN_UNITS` long)
    goes right under the tag, on the line above the heading; outside the day bodies too.
    """
    body = render_schedule_body(
        heading,
        address_label,
        today,
        tomorrow,
        now,
        style=style,
        planned_today=planned_today,
        planned_tomorrow=planned_tomorrow,
        tag=tag,
        tomorrow_first=tomorrow_first,
        power_line=power_line,
    )
    return with_footer(body, now if updated_at is None else updated_at, style.lang)


def render_preview(style: RenderStyle) -> str:
    """The ranges of a fixed sample day in `style`, for the look settings screen."""
    return "\n".join(_range_lines(_PREVIEW_DAY, style))


def with_footer(body: str, now: datetime, lang: Lang) -> str:
    """Append the «Обновлено: HH:MM» footer (Kyiv time) in `lang` to a rendered body."""
    return f"{body}\n\n{tx(lang).UPDATED_AT.format(time=f'{now.astimezone(KYIV):%H:%M}')}"


def format_address(address: Address) -> str:
    """Plain-text label of a stored address, e.g. «вул. Пчілки Олени, 1»."""
    return Texts.ADDRESS_LABEL.format(street=address.street_label, house=address.house_label)


def address_name(name: str | None, t: Texts) -> str:
    """An address's name as plain text, e.g. for an inline button: the stored `name`, or
    the default name («🏠 Дім» / «🏠 Дом») in `t`'s language when it is None."""
    return t.ADDRESS_NAME_DEFAULT if name is None else name


def address_name_html(name: str | None, t: Texts) -> str:
    """`address_name` escaped for an HTML message, e.g. as a `tag`."""
    return html.escape(address_name(name, t))


def name_variants(name: str | None) -> frozenset[str]:
    """Every text the name can show: the default name in each language for None, else the
    name itself. Uniqueness checks compare `inputs.name_key` over these, so a typed
    «🏠 дом» clashes with a default-named address whatever the language."""
    if name is None:
        return frozenset(tx(lang).ADDRESS_NAME_DEFAULT for lang in LANGS)
    return frozenset((name,))


def tagged(text: str, tag: str | None) -> str:
    """`text` under its address's name, a bold line of its own; unchanged without a tag.

    `tag` is HTML-safe (`address_name_html`). Callers pass one only when the chat has 2 or
    more addresses.
    """
    if not tag:
        return text
    return f"{Texts.ADDRESS_TAG.format(name=tag)}\n{text}"


def _header(day: ScheduleDay, today: date, t: Texts) -> str:
    when = Texts.DATE.format(day=day.day.day, month=t.MONTHS_GENITIVE[day.day.month - 1])
    if day.day == today:
        when = t.DAY_TODAY.format(date=when)
    elif day.day == today + timedelta(days=1):
        when = t.DAY_TOMORROW.format(date=when)
    return t.DAY_HEADER.format(when=when, group=html.escape(day.group_key))


def _fallbacks(style: RenderStyle) -> list[RenderStyle]:
    """`style`, then without durations, then also with the default marks; no repeats.

    Every step keeps the language and the view settings.
    """
    plain = replace(style, durations="off")
    default_marks = replace(
        plain,
        on=DEFAULT_STYLE.on,
        off=DEFAULT_STYLE.off,
        possible=DEFAULT_STYLE.possible,
        unknown=DEFAULT_STYLE.unknown,
    )
    return list(dict.fromkeys((style, plain, default_marks)))


def _planned_for(day: ScheduleDay, planned: ScheduleDay | None) -> ScheduleDay | None:
    """`planned` if it can be shown for `day`, else None.

    That needs an EMERGENCY `day` and a published `planned` day of the same group and
    date that knows at least one slot.
    """
    if (
        day.status is DayStatus.EMERGENCY
        and planned is not None
        and planned.status in PUBLISHED_STATUSES
        and (planned.group_key, planned.day) == (day.group_key, day.day)
        and _has_data(planned)
    ):
        return planned
    return None


def _has_data(day: ScheduleDay) -> bool:
    """Whether the day's ranges say anything: NO_OUTAGES, or some slot is known."""
    return day.status is DayStatus.NO_OUTAGES or any(
        state is not SlotState.UNKNOWN for state in day.slots
    )


def _schedule_lines(day: ScheduleDay, style: RenderStyle, planned: ScheduleDay | None) -> list[str]:
    """The lines under the header: the ranges, or a status line.

    `planned` comes from `_planned_for`; when present its ranges follow the emergency
    status line.
    """
    t = tx(style.lang)
    if planned is not None:
        return [t.STATUS_EMERGENCY, "", t.PLANNED_HEADING, *_range_lines(planned, style)]
    if day.status in _STATUS_DAYS:
        return [_status_line(day.status, t)]
    if not _has_data(day):
        return [t.STATUS_UNKNOWN]
    return _range_lines(day, style)


def _status_line(status: DayStatus, t: Texts) -> str:
    """The line a day whose status hides the slots (`_STATUS_DAYS`) shows instead."""
    match status:
        case DayStatus.WAITING:
            return t.STATUS_WAITING
        case DayStatus.EMERGENCY:
            return t.STATUS_EMERGENCY
        case DayStatus.UNKNOWN:
            return t.STATUS_UNKNOWN
    raise ValueError(f"{status} shows its ranges, not a status line")


def _range_lines(day: ScheduleDay, style: RenderStyle) -> list[str]:
    """One line per run of equal slots; NO_OUTAGES looks exactly like an all-ON day.

    When a possible run shows, one note explaining its mark follows after a blank line.
    The outages view of a day without any says so in one line.
    """
    t = tx(style.lang)
    if not style.show_possible:
        day = without_possible(day)
    runs = _WHOLE_DAY_ON if day.status is DayStatus.NO_OUTAGES else day_ranges(day)
    if style.view == "outages":
        runs = [run for run in runs if run[0] is not SlotState.ON]
        if not runs:
            return [t.NO_OUTAGES_LINE.format(mark=html.escape(style.on))]
    lines = [_range_line(state, start, end, style, t) for state, start, end in runs]
    if any(state is SlotState.POSSIBLE for state, _, _ in runs):
        lines += ["", t.POSSIBLE_NOTE.format(mark=html.escape(style.possible))]
    return lines


def _range_line(state: SlotState, start: int, end: int, style: RenderStyle, t: Texts) -> str:
    mark = html.escape(style.mark(state))
    line = Texts.RANGE.format(mark=mark, start=_hhmm(start), end=_hhmm(end))
    if style.durations == "all" or (style.durations == "outages" and state in _OUTAGE_STATES):
        line += Texts.DURATION.format(length=length_text(end - start, t))
    return line


def _hhmm(minute: int) -> str:
    """Minute of the day as HH:MM; the end of the day is 24:00."""
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _truncate(text: str, limit: int = MAX_ADDRESS_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"
