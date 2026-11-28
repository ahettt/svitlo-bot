"""Pure helpers over UserSettings, shared by the engine and the settings menu.

Quiet hours and sound, which schedule messages a user wants, when a scheduled digest is
due, the mark presets, and the interface language a user gets.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from svitlo.lang import DEFAULT_LANG, Lang
from svitlo.storage.repo import ScheduleMode, TomorrowMode, UserSettings
from svitlo.timeutil import KYIV, elapsed

QUIET_PRESETS: dict[str, tuple[time, time] | None] = {
    "off": None,
    "22-07": (time(22), time(7)),
    "23-07": (time(23), time(7)),
    "23-08": (time(23), time(8)),
    "00-08": (time(0), time(8)),
}
"""Quiet-hours choices offered in the settings menu, keyed by callback value."""

MARK_PRESETS: dict[str, tuple[str, str, str]] = {
    "check": ("✅", "❌", "❔"),
    "circle": ("🟢", "🔴", "🟡"),
    "square": ("🟩", "🟥", "🟨"),
    "bulb": ("💡", "🌑", "❔"),
    "sun": ("☀️", "🌙", "❔"),
}
"""Marks for power on, an outage and a possible outage, keyed by callback value.

"check" is the default look; choosing it stores no custom marks (all None).
"""

DIGEST_GRACE = timedelta(minutes=15)
"""How long after its time a scheduled digest may still go out (missed ticks, restarts)."""


def is_quiet(settings: UserSettings, now: datetime) -> bool:
    """Whether `now` (any aware datetime) falls in the user's quiet hours.

    Compares Kyiv wall-clock time; the start is inclusive and the end exclusive, and a
    window whose start is after its end wraps midnight. Unset or empty windows
    (start == end) are never quiet.
    """
    start, end = settings.quiet_start, settings.quiet_end
    if start is None or end is None or start == end:
        return False
    current = now.astimezone(KYIV).time()
    if start < end:
        return start <= current < end
    return current >= start or current < end


def quiet_preset(settings: UserSettings) -> str | None:
    """The QUIET_PRESETS key matching the user's quiet hours, or None for a custom window."""
    window = (
        None
        if settings.quiet_start is None or settings.quiet_end is None
        else (settings.quiet_start, settings.quiet_end)
    )
    return next((key for key, value in QUIET_PRESETS.items() if value == window), None)


def silent_for(settings: UserSettings, now: datetime, *, urgent: bool = False) -> bool:
    """Whether a message to this user at `now` goes without sound.

    Quiet hours silence everything, except urgent messages (an emergency starting, an
    accident) for a user who wants emergencies to ring through quiet hours.
    """
    return is_quiet(settings, now) and not (urgent and settings.quiet_emergency_sound)


def wants_today_changes(settings: UserSettings) -> bool:
    """Whether a change to today's schedule is sent to this user as it happens.

    Schedule messages off silences it; scheduled digests do not, so a user who wants
    digests only turns today's changes off as well.
    """
    return settings.today_changes and settings.schedule_mode is not ScheduleMode.OFF


def digests_on(settings: UserSettings) -> bool:
    """Whether the user gets scheduled digests: the mode is scheduled and a time is set."""
    return settings.schedule_mode is ScheduleMode.SCHEDULED and bool(settings.digest_times)


def effective_tomorrow(settings: UserSettings) -> TomorrowMode:
    """How tomorrow's schedule actually reaches the user.

    OFF when tomorrow's schedule or all schedule messages are off. DIGEST becomes INSTANT
    while no digests are on, so tomorrow's schedule is never lost.
    """
    if settings.schedule_mode is ScheduleMode.OFF or settings.tomorrow_mode is TomorrowMode.OFF:
        return TomorrowMode.OFF
    if settings.tomorrow_mode is TomorrowMode.DIGEST and not digests_on(settings):
        return TomorrowMode.INSTANT
    return settings.tomorrow_mode


def due_digest(
    settings: UserSettings, now: datetime, grace: timedelta = DIGEST_GRACE
) -> tuple[date, time] | None:
    """The scheduled digest due at `now`, as its Kyiv date and time of day, or None.

    A digest is due from its moment until `grace` later in real time, so a tick that runs
    late, or the first tick after a restart, still sends it. Times of yesterday count
    too (23:55 is still due at 00:05). Moments use ``fold=0``: in the repeated hour the
    first occurrence counts, and a time the clock skips is read with the winter offset,
    an hour later on the clock. When several are due, the latest moment wins. Nothing
    is due while digests are off.
    """
    if not digests_on(settings):
        return None
    today = now.astimezone(KYIV).date()
    due: list[tuple[timedelta, date, time]] = []
    for day in (today - timedelta(days=1), today):
        for at in settings.digest_times:
            late = elapsed(datetime.combine(day, at, tzinfo=KYIV).replace(fold=0), now)
            if timedelta(0) <= late < grace:
                due.append((late, day, at))
    if not due:
        return None
    _, day, at = min(due)
    return day, at


def mark_preset(settings: UserSettings) -> str | None:
    """The MARK_PRESETS key the user's marks show, or None for custom marks.

    An unset mark counts as the default one, so stored None marks are "check".
    """
    defaults = MARK_PRESETS["check"]
    chosen = (settings.mark_on, settings.mark_off, settings.mark_possible)
    marks = tuple(d if m is None else m for m, d in zip(chosen, defaults, strict=True))
    return next((key for key, preset in MARK_PRESETS.items() if preset == marks), None)


def lang_of(settings: UserSettings) -> Lang:
    """The effective interface language: the stored one, or DEFAULT_LANG while unknown."""
    return settings.language or DEFAULT_LANG
