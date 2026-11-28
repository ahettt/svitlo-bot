"""Parsers for what users type: settings (minutes, emoji marks, times of day) and the
names of their addresses.

Each returns the parsed value or an `InputError` that names what is wrong, so the menu
can answer with a matching hint. None of them raises on user input.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import time
from enum import StrEnum

from svitlo.bot.prefs import MARK_PRESETS
from svitlo.storage.repo import MAX_MARK_UNITS, REMIND_MAX, REMIND_MIN, valid_mark


class InputError(StrEnum):
    """Why typed input was rejected; each value is a stable code for the reply text."""

    NOT_NUMBER = "not_number"
    OUT_OF_RANGE = "out_of_range"
    NOT_EMOJI = "not_emoji"
    COUNT = "count"
    DUPLICATE = "duplicate"
    TOO_LONG = "too_long"
    NOT_TIME = "not_time"
    NAME_LONG = "name_long"  # empty after stripping, or longer than MAX_NAME_CHARS
    NAME_CHARS = "name_chars"  # <, >, &, a control character or a line break


# --- minutes ------------------------------------------------------------------

_MINUTES = re.compile(r"(\d+)\s*(?:м|мин(?:ут[аы]?)?|min(?:s|utes)?|хв(?:илин[аи]?)?)?\.?")


def parse_minutes(text: str) -> int | InputError:
    """Typed reminder minutes, e.g. «20» or «20 мин», from REMIND_MIN to REMIND_MAX."""
    match = _MINUTES.fullmatch(text.strip().casefold())
    if match is None:
        return InputError.NOT_NUMBER
    digits = match.group(1).lstrip("0") or "0"
    if len(digits) > 3 or not REMIND_MIN <= int(digits) <= REMIND_MAX:
        return InputError.OUT_OF_RANGE
    return int(digits)


# --- times of day ---------------------------------------------------------------

_TIME = re.compile(r"(\d{1,2})[:.](\d{2})|(\d{2})(\d{2})")


def parse_time(text: str) -> time | InputError:
    """A typed time of day: «7:05», «07:05», «7.05» or «0705»."""
    match = _TIME.fullmatch(text.strip())
    if match is None:
        return InputError.NOT_TIME
    hour, minute = (int(group) for group in match.groups() if group is not None)
    if hour > 23 or minute > 59:
        return InputError.NOT_TIME
    return time(hour, minute)


# --- emoji marks ----------------------------------------------------------------

_SEPARATORS = frozenset("/,|")
_ZWJ = "‍"
_EMOJI_STYLE = "️"
_TEXT_STYLE = "︎"
_KEYCAP = "⃣"
_KEYCAP_BASES = frozenset("0123456789#*")
_FIRST_EMOJI_SYMBOL = 0x2190
"""Symbols (So) below U+2190 (©, ®, ° …) are text unless U+FE0F follows them."""


def parse_marks(text: str) -> tuple[str, str, str | None] | InputError:
    """Two or three typed emojis: marks for power on, an outage and a possible outage.

    They may be separated by spaces, «/», «,», «|» or nothing. Each must be one emoji (a
    ZWJ sequence, a keycap or a flag counts as one, with its skin tone or variation
    selector) of at most MAX_MARK_UNITS UTF-16 units, and they must differ, ignoring
    variation selectors. With two, the possible-outage mark stays the default (None,
    shown as ❔), so neither of them may be ❔.
    """
    marks = [_trimmed(c) for c in _clusters(text) if not _is_separator(c)]
    if not all(_is_emoji(mark) for mark in marks):
        return InputError.NOT_EMOJI
    if len(marks) not in (2, 3):
        return InputError.COUNT
    if any(len(mark.encode("utf-16-le", "surrogatepass")) // 2 > MAX_MARK_UNITS for mark in marks):
        return InputError.TOO_LONG
    if not all(valid_mark(mark) for mark in marks):
        return InputError.NOT_EMOJI
    shown = [*marks, MARK_PRESETS["check"][2]] if len(marks) == 2 else marks
    if len({_plain(mark) for mark in shown}) < len(shown):
        return InputError.DUPLICATE
    on, off, *possible = marks
    return on, off, possible[0] if possible else None


def _clusters(text: str) -> list[str]:
    """`text` split into user-perceived characters, as far as emojis need it.

    Not full UAX #29: a character takes the combining marks after it (variation
    selectors, the keycap), skin tones and tag characters; a ZWJ joins the next symbol
    on; two regional indicators make one flag.
    """
    clusters: list[str] = []
    i = 0
    while i < len(text):
        start = i
        i += 1
        if _is_regional(text[start]) and i < len(text) and _is_regional(text[i]):
            i += 1
        while i < len(text):
            char = text[i]
            if char == _ZWJ:
                i += 1
                if i < len(text) and unicodedata.category(text[i]) == "So":
                    i += 1
            elif _extends(char):
                i += 1
            else:
                break
        clusters.append(text[start:i])
    return clusters


def _extends(char: str) -> bool:
    code = ord(char)
    return (
        unicodedata.category(char).startswith("M")
        or 0x1F3FB <= code <= 0x1F3FF  # skin tones
        or 0xE0020 <= code <= 0xE007F  # tag characters (subdivision flags)
    )


def _is_regional(char: str) -> bool:
    return 0x1F1E6 <= ord(char) <= 0x1F1FF


def _is_separator(cluster: str) -> bool:
    return len(cluster) == 1 and (cluster in _SEPARATORS or cluster.isspace())


def _trimmed(cluster: str) -> str:
    """The cluster without a trailing ZWJ that joins nothing."""
    return cluster.rstrip(_ZWJ) or cluster


def _is_emoji(cluster: str) -> bool:
    """A symbol from U+2190 on, or a keycap, or a symbol or punctuation made emoji by
    U+FE0F (©️, ‼️, ↔️ …); flags are symbols too."""
    base = cluster[0]
    category = unicodedata.category(base)
    if _KEYCAP in cluster:
        return base in _KEYCAP_BASES
    if category == "So" and ord(base) >= _FIRST_EMOJI_SYMBOL:
        return True
    return _EMOJI_STYLE in cluster and category[0] in "SP"


def _plain(mark: str) -> str:
    return mark.replace(_EMOJI_STYLE, "").replace(_TEXT_STYLE, "")


# --- address names --------------------------------------------------------------

MAX_NAME_CHARS = 24
"""The longest address name, in code points (chosen 2026-10-18)."""
_NAME_REFUSED = frozenset("<>&")
# Control characters (tabs and line breaks too), lone surrogates, line and paragraph
# separators. Format characters (the emoji ZWJ) and marks (variation selectors) stay.
_NAME_REFUSED_CATEGORIES = frozenset({"Cc", "Cs", "Zl", "Zp"})


def parse_name(text: str) -> str | InputError:
    """A typed address name, stored as typed: outer whitespace stripped, the inside kept.

    `<`, `>`, `&` or a refused character anywhere in the raw text gives NAME_CHARS. That
    is a safety net, since every renderer escapes names: one missed escape would make
    Telegram refuse the message. Then an empty name, or one longer than MAX_NAME_CHARS
    code points, gives NAME_LONG.
    """
    if any(
        char in _NAME_REFUSED or unicodedata.category(char) in _NAME_REFUSED_CATEGORIES
        for char in text
    ):
        return InputError.NAME_CHARS
    name = text.strip()
    if not 1 <= len(name) <= MAX_NAME_CHARS:
        return InputError.NAME_LONG
    return name


def name_key(text: str) -> str:
    """What names are compared by for uniqueness within a chat: inner whitespace collapsed
    and case folded. It is never stored."""
    return " ".join(text.split()).casefold()
