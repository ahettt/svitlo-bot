from datetime import UTC, date, datetime, time, timedelta

import pytest

from svitlo.bot.prefs import (
    DIGEST_GRACE,
    MARK_PRESETS,
    QUIET_PRESETS,
    digests_on,
    due_digest,
    effective_tomorrow,
    is_quiet,
    lang_of,
    mark_preset,
    quiet_preset,
    silent_for,
    wants_today_changes,
)
from svitlo.storage.repo import ScheduleMode, TomorrowMode, UserSettings, valid_mark
from svitlo.timeutil import KYIV


def at(hour: int, minute: int) -> datetime:
    return datetime(2026, 10, 14, hour, minute, tzinfo=KYIV)


def preset(key: str) -> UserSettings:
    window = QUIET_PRESETS[key]
    assert window is not None
    return UserSettings(quiet_start=window[0], quiet_end=window[1])


def test_presets() -> None:
    assert QUIET_PRESETS == {
        "off": None,
        "22-07": (time(22), time(7)),
        "23-07": (time(23), time(7)),
        "23-08": (time(23), time(8)),
        "00-08": (time(0), time(8)),
    }
    assert list(QUIET_PRESETS) == ["off", "22-07", "23-07", "23-08", "00-08"]  # button order


@pytest.mark.parametrize(
    ("hour", "minute", "quiet"),
    [(22, 59, False), (23, 0, True), (0, 0, True), (6, 59, True), (7, 0, False), (12, 0, False)],
)
def test_is_quiet_23_07(hour: int, minute: int, quiet: bool) -> None:
    assert is_quiet(preset("23-07"), at(hour, minute)) is quiet


def test_is_quiet_wraps_midnight_for_other_presets() -> None:
    assert is_quiet(preset("22-07"), at(22, 0)) is True
    assert is_quiet(preset("22-07"), at(21, 59)) is False
    assert is_quiet(preset("23-08"), at(7, 59)) is True
    assert is_quiet(preset("23-08"), at(8, 0)) is False


@pytest.mark.parametrize(
    ("hour", "minute", "quiet"),
    [(23, 59, False), (0, 0, True), (3, 0, True), (7, 59, True), (8, 0, False), (12, 0, False)],
)
def test_is_quiet_00_08_starts_at_midnight(hour: int, minute: int, quiet: bool) -> None:
    assert is_quiet(preset("00-08"), at(hour, minute)) is quiet


def test_is_quiet_window_inside_one_day() -> None:
    settings = UserSettings(quiet_start=time(13), quiet_end=time(15))
    assert is_quiet(settings, at(12, 59)) is False
    assert is_quiet(settings, at(13, 0)) is True
    assert is_quiet(settings, at(14, 59)) is True
    assert is_quiet(settings, at(15, 0)) is False


def test_is_quiet_compares_kyiv_wall_clock() -> None:
    # 20:30 UTC is 23:30 in Kyiv (EEST, UTC+3)
    assert is_quiet(preset("23-07"), datetime(2026, 10, 14, 20, 30, tzinfo=UTC)) is True
    assert is_quiet(preset("23-07"), datetime(2026, 10, 14, 19, 30, tzinfo=UTC)) is False


def test_is_quiet_off_none_and_empty_window() -> None:
    assert is_quiet(UserSettings(), at(23, 30)) is False
    assert is_quiet(UserSettings(quiet_start=time(23)), at(23, 30)) is False
    assert is_quiet(UserSettings(quiet_end=time(7)), at(3, 0)) is False
    same = UserSettings(quiet_start=time(23), quiet_end=time(23))
    assert is_quiet(same, at(23, 0)) is False
    assert is_quiet(same, at(3, 0)) is False


def test_quiet_preset_names_the_current_choice() -> None:
    assert quiet_preset(UserSettings()) == "off"
    for key in ("22-07", "23-07", "23-08", "00-08"):
        assert quiet_preset(preset(key)) == key
    assert quiet_preset(UserSettings(quiet_start=time(1), quiet_end=time(2))) is None


@pytest.mark.parametrize("key", list(QUIET_PRESETS))
def test_every_quiet_preset_survives_storage(key: str) -> None:
    start, end = QUIET_PRESETS[key] or (None, None)
    stored = UserSettings(quiet_start=start, quiet_end=end).to_json()
    assert quiet_preset(UserSettings.from_json(stored)) == key


# --- sound --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("quiet", "urgent", "emergency_sound", "silent"),
    [
        (False, False, False, False),
        (False, True, False, False),
        (False, False, True, False),
        (False, True, True, False),
        (True, False, False, True),
        (True, True, False, True),
        (True, False, True, True),  # only urgent messages ring through quiet hours
        (True, True, True, False),
    ],
)
def test_silent_for(quiet: bool, urgent: bool, emergency_sound: bool, silent: bool) -> None:
    settings = UserSettings(
        quiet_start=time(23), quiet_end=time(7), quiet_emergency_sound=emergency_sound
    )
    now = at(23, 30) if quiet else at(12, 0)
    assert silent_for(settings, now, urgent=urgent) is silent


def test_silent_for_is_not_urgent_by_default() -> None:
    settings = UserSettings(quiet_start=time(23), quiet_end=time(7), quiet_emergency_sound=True)
    assert silent_for(settings, at(23, 30)) is True


# --- which schedule messages a user wants --------------------------------------

TIMES = (time(7), time(21, 30))


@pytest.mark.parametrize(
    ("mode", "today_changes", "wanted"),
    [
        (ScheduleMode.INSTANT, True, True),
        (ScheduleMode.INSTANT, False, False),
        (ScheduleMode.SCHEDULED, True, True),  # digests and change notices together
        (ScheduleMode.SCHEDULED, False, False),
        (ScheduleMode.OFF, True, False),
        (ScheduleMode.OFF, False, False),
    ],
)
def test_wants_today_changes(mode: ScheduleMode, today_changes: bool, wanted: bool) -> None:
    settings = UserSettings(schedule_mode=mode, today_changes=today_changes, digest_times=TIMES)
    assert wants_today_changes(settings) is wanted


@pytest.mark.parametrize(
    ("mode", "times", "on"),
    [
        (ScheduleMode.SCHEDULED, TIMES, True),
        (ScheduleMode.SCHEDULED, (), False),
        (ScheduleMode.INSTANT, TIMES, False),
        (ScheduleMode.OFF, TIMES, False),
    ],
)
def test_digests_on(mode: ScheduleMode, times: tuple[time, ...], on: bool) -> None:
    assert digests_on(UserSettings(schedule_mode=mode, digest_times=times)) is on


@pytest.mark.parametrize(
    ("mode", "times", "tomorrow", "effective"),
    [
        (ScheduleMode.INSTANT, (), TomorrowMode.INSTANT, TomorrowMode.INSTANT),
        (ScheduleMode.INSTANT, (), TomorrowMode.OFF, TomorrowMode.OFF),
        (ScheduleMode.INSTANT, TIMES, TomorrowMode.DIGEST, TomorrowMode.INSTANT),
        (ScheduleMode.SCHEDULED, (), TomorrowMode.DIGEST, TomorrowMode.INSTANT),
        (ScheduleMode.SCHEDULED, TIMES, TomorrowMode.DIGEST, TomorrowMode.DIGEST),
        (ScheduleMode.SCHEDULED, TIMES, TomorrowMode.INSTANT, TomorrowMode.INSTANT),
        (ScheduleMode.SCHEDULED, TIMES, TomorrowMode.OFF, TomorrowMode.OFF),
        (ScheduleMode.OFF, TIMES, TomorrowMode.INSTANT, TomorrowMode.OFF),
        (ScheduleMode.OFF, TIMES, TomorrowMode.DIGEST, TomorrowMode.OFF),
    ],
)
def test_effective_tomorrow(
    mode: ScheduleMode, times: tuple[time, ...], tomorrow: TomorrowMode, effective: TomorrowMode
) -> None:
    settings = UserSettings(schedule_mode=mode, digest_times=times, tomorrow_mode=tomorrow)
    assert effective_tomorrow(settings) is effective


def test_defaults_want_instant_schedule_messages() -> None:
    settings = UserSettings()
    assert wants_today_changes(settings) is True
    assert digests_on(settings) is False
    assert effective_tomorrow(settings) is TomorrowMode.INSTANT


# --- digest timing --------------------------------------------------------------


def digests(*times: time) -> UserSettings:
    return UserSettings(schedule_mode=ScheduleMode.SCHEDULED, digest_times=times)


def kyiv(day: date, hour: int, minute: int, fold: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, fold=fold, tzinfo=KYIV)


def due_minutes(settings: UserSettings, start: datetime, hours: int) -> dict[tuple, list[str]]:
    """Each digest due during `hours` of real time from `start`, with the Kyiv wall
    clock of every minute tick at which it is due."""
    seen: dict[tuple, list[str]] = {}
    for step in range(hours * 60):
        now = (start.astimezone(UTC) + timedelta(minutes=step)).astimezone(KYIV)
        due = due_digest(settings, now)
        if due is not None:
            seen.setdefault(due, []).append(f"{now:%H:%M}{'b' if now.fold else ''}")
    return seen


DAY = date(2026, 10, 14)


def test_grace_is_15_minutes() -> None:
    assert DIGEST_GRACE == timedelta(minutes=15)


def test_a_digest_is_due_from_its_time_through_the_grace_window() -> None:
    settings = digests(time(7))
    assert due_digest(settings, kyiv(DAY, 6, 59)) is None
    assert due_digest(settings, kyiv(DAY, 7, 0)) == (DAY, time(7))
    assert due_digest(settings, kyiv(DAY, 7, 1)) == (DAY, time(7))
    assert due_digest(settings, kyiv(DAY, 7, 14) + timedelta(seconds=59)) == (DAY, time(7))
    assert due_digest(settings, kyiv(DAY, 7, 15)) is None
    assert due_digest(settings, kyiv(DAY, 7, 10), grace=timedelta(minutes=5)) is None


def test_the_latest_due_digest_wins() -> None:
    settings = digests(time(7), time(7, 10), time(9))
    assert due_digest(settings, kyiv(DAY, 7, 5)) == (DAY, time(7))
    assert due_digest(settings, kyiv(DAY, 7, 12)) == (DAY, time(7, 10))
    assert due_digest(settings, kyiv(DAY, 7, 30)) is None


def test_a_late_evening_digest_is_still_due_after_midnight() -> None:
    settings = digests(time(23, 55))
    assert due_digest(settings, kyiv(DAY, 0, 5)) == (DAY - timedelta(days=1), time(23, 55))
    assert due_digest(settings, kyiv(DAY, 0, 10)) is None
    assert due_digest(settings, kyiv(DAY, 23, 56)) == (DAY, time(23, 55))


def test_a_utc_now_is_read_on_the_kyiv_clock() -> None:
    settings = digests(time(7))
    assert due_digest(settings, datetime(2026, 10, 14, 4, 0, tzinfo=UTC)) == (DAY, time(7))
    # 23:00 UTC on the 13th is 02:00 on the 14th in Kyiv
    late = digests(time(1, 50))
    assert due_digest(late, datetime(2026, 10, 13, 23, 0, tzinfo=UTC)) == (DAY, time(1, 50))


@pytest.mark.parametrize(
    "settings",
    [
        UserSettings(digest_times=(time(7),)),  # instant mode keeps the times but sends none
        UserSettings(schedule_mode=ScheduleMode.OFF, digest_times=(time(7),)),
        digests(),
    ],
)
def test_no_digest_is_due_when_digests_are_off(settings: UserSettings) -> None:
    assert due_digest(settings, kyiv(DAY, 7, 0)) is None


def test_the_repeated_hour_of_2026_10_25_gives_one_window() -> None:
    day = date(2026, 10, 25)  # 04:00 EEST becomes 03:00 EET: 03:00-03:59 happens twice
    settings = digests(time(3, 30), time(4, 0))
    seen = due_minutes(settings, kyiv(day, 2, 0), hours=4)
    # 03:30 is its first occurrence (fold=0); the second 03:30 is an hour too late
    assert seen[(day, time(3, 30))] == [f"03:{m}" for m in range(30, 45)]
    assert seen[(day, time(4, 0))] == [f"04:{m:02d}" for m in range(15)]
    assert set(seen) == {(day, time(3, 30)), (day, time(4, 0))}
    # a time that carries fold=1 is still read as the first occurrence
    folded = due_minutes(digests(time(3, 30, fold=1)), kyiv(day, 2, 0), hours=4)
    assert folded == {(day, time(3, 30)): [f"03:{m}" for m in range(30, 45)]}


def test_the_skipped_hour_of_2027_03_28_still_gives_one_window() -> None:
    day = date(2027, 3, 28)  # 03:00 EET becomes 04:00 EEST: 03:00-03:59 never happens
    settings = digests(time(2, 30), time(3, 30), time(4, 20))
    seen = due_minutes(settings, kyiv(day, 1, 0), hours=5)
    assert seen[(day, time(2, 30))] == [f"02:{m}" for m in range(30, 45)]
    # fold=0 reads the missing 03:30 with the winter offset: 01:30 UTC, 04:30 on the
    # clock. That is a later moment than 04:20, so it wins from 04:30 on.
    assert seen[(day, time(4, 20))] == [f"04:{m}" for m in range(20, 30)]
    assert seen[(day, time(3, 30))] == [f"04:{m}" for m in range(30, 45)]
    assert set(seen) == {(day, time(2, 30)), (day, time(3, 30)), (day, time(4, 20))}


# --- marks ----------------------------------------------------------------------


def test_mark_presets() -> None:
    assert MARK_PRESETS == {
        "check": ("✅", "❌", "❔"),
        "circle": ("🟢", "🔴", "🟡"),
        "square": ("🟩", "🟥", "🟨"),
        "bulb": ("💡", "🌑", "❔"),
        "sun": ("☀️", "🌙", "❔"),
    }
    for on, off, possible in MARK_PRESETS.values():
        assert all(valid_mark(mark) for mark in (on, off, possible))
        UserSettings(mark_on=on, mark_off=off, mark_possible=possible)  # valid and distinct


@pytest.mark.parametrize(
    ("marks", "key"),
    [
        ((None, None, None), "check"),  # what choosing "check" stores
        (("✅", "❌", "❔"), "check"),
        (("✅", "❌", None), "check"),
        (("🟢", "🔴", "🟡"), "circle"),
        (("🟩", "🟥", "🟨"), "square"),
        (("💡", "🌑", "❔"), "bulb"),
        (("💡", "🌑", None), "bulb"),  # an unset possible mark is the default ❔
        (("☀️", "🌙", None), "sun"),
        (("🟢", "🔴", None), None),  # circle's possible mark is 🟡
        (("🟢", "🔴", "🟨"), None),
        (("❌", "✅", None), None),
        ((None, "🔴", None), None),
    ],
)
def test_mark_preset(marks: tuple[str | None, str | None, str | None], key: str | None) -> None:
    on, off, possible = marks
    settings = UserSettings(mark_on=on, mark_off=off, mark_possible=possible)
    assert mark_preset(settings) == key


# --- language -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("settings", "lang"),
    [
        (UserSettings(), "uk"),  # not known yet: the default
        (UserSettings(language="ru"), "ru"),
        (UserSettings(language="uk"), "uk"),
    ],
)
def test_lang_of(settings: UserSettings, lang: str) -> None:
    assert lang_of(settings) == lang
