"""Classify DTEK channel posts into Kyiv emergency-outage signals."""

import re
from dataclasses import dataclass
from enum import StrEnum

from svitlo.geo.normalize import DISTRICTS


class Kind(StrEnum):
    EMERGENCY_ON = "emergency_on"
    EMERGENCY_OFF = "emergency_off"
    ATTACK = "attack"
    DISTRICT_ACCIDENT = "district_accident"
    TOMORROW_PUBLISHED = "tomorrow_published"
    INTRADAY = "intraday"
    NONE = "none"


class Scope(StrEnum):
    KYIV = "kyiv"
    LEFT = "left"
    RIGHT = "right"


@dataclass(frozen=True, slots=True)
class Classification:
    """A classified post.

    `districts` (canonical names from `geo.normalize.DISTRICTS`) and `partial` are set only
    for `Kind.DISTRICT_ACCIDENT`; `partial` means the post covers only part of them.
    """

    kind: Kind
    scope: Scope | None
    districts: frozenset[str] = frozenset()
    partial: bool = False


_EMOJI = re.compile(
    "["
    "\U0001f000-\U0001faff"  # pictographs, symbols, flags
    "☀-➿"  # misc symbols, dingbats
    "⬀-⯿"
    "←-⇿"  # arrows
    "■-◿"  # geometric shapes (▪️)
    "‼⁉™ℹⓂ〰〽"
    "︎️‍⃣"  # variation selectors, ZWJ, keycap
    "]"
)

# "Київ" as a whole word: rejects "Київщина" and "Київська область".
_SCOPES: tuple[tuple[re.Pattern[str], Scope], ...] = (
    (re.compile(r"^київ(?!\w)"), Scope.KYIV),
    (re.compile(r"^лів\w*\s+берег\w*\s+києв"), Scope.LEFT),
    (re.compile(r"^прав\w*\s+берег\w*\s+києв"), Scope.RIGHT),
)

_EMERGENCY_KINDS: tuple[tuple[re.Pattern[str], Kind], ...] = (
    (re.compile(r"застосован\w*\s+екстрен\w*\s+відключен"), Kind.EMERGENCY_ON),
    (
        re.compile(r"екстрен\w*\s+відключен\w*\s+скасован|повертаємось до графіків"),
        Kind.EMERGENCY_OFF,
    ),
)
# Schedule posts; matched against the headline first so an accident body keeps the repoll.
_SCHEDULE_KINDS: tuple[tuple[re.Pattern[str], Kind], ...] = (
    (re.compile(r"графіки відключень на\s+\d+\s+\w+"), Kind.TOMORROW_PUBLISHED),
    (re.compile(r"оновлені графіки"), Kind.INTRADAY),
)
# City-wide wording: a Kyiv accident post without districts then reaches every district.
_CITY_WIDE = re.compile(r"масштабн\w*\s+відключ|графік\w*(?:\s+\S+){0,4}?\s+не\s+діють")
_ACCIDENT = re.compile(r"авар\w*|атак\w*|" + _CITY_WIDE.pattern)
_PARTIAL = re.compile(r"частин")

# Adjective stems only, with adjective endings: «в Дніпровському», «Деснянсього» (DTEK's
# typo, hence the optional «к»). Bare names such as «вул. Шевченка», «Дніпропетровщина»,
# «Печерськ» or «Шевченківська площа» never match.
_DISTRICT_STEMS: dict[str, str] = {
    "голосіївсь": "Голосіївський",
    "дарниць": "Дарницький",
    "деснянсь": "Деснянський",
    "дніпровсь": "Дніпровський",
    "оболонсь": "Оболонський",
    "печерсь": "Печерський",
    "подільсь": "Подільський",
    "святошинсь": "Святошинський",
    "солом'янсь": "Солом'янський",
    "шевченківсь": "Шевченківський",
}
_DISTRICT_RE = re.compile(
    r"(?<!\w)(" + "|".join(_DISTRICT_STEMS) + r")к?(?:ий|ого|ому|им|ім|их)(?!\w)"
)
_LEFT_BANK = frozenset({"Дарницький", "Деснянський", "Дніпровський"})
_BANK_DISTRICTS: dict[Scope, frozenset[str]] = {
    Scope.KYIV: frozenset(DISTRICTS),
    Scope.LEFT: _LEFT_BANK,
    Scope.RIGHT: frozenset(DISTRICTS) - _LEFT_BANK,
}
_APOSTROPHES = re.compile("[’ʼ`´‘ʹ]")

_NOTHING = Classification(Kind.NONE, None)


def normalize(text: str) -> str:
    """Strip emoji, unify apostrophes to ', collapse whitespace and lowercase."""
    return " ".join(_APOSTROPHES.sub("'", _EMOJI.sub("", text)).split()).lower()


def _match(kinds: tuple[tuple[re.Pattern[str], Kind], ...], text: str) -> Kind | None:
    return next((k for pattern, k in kinds if pattern.search(text)), None)


def _accident(norm: str, scope: Scope) -> Classification:
    """Target an accident post: named districts, else the bank, else city-wide wording."""
    districts = frozenset(_DISTRICT_STEMS[m.group(1)] for m in _DISTRICT_RE.finditer(norm))
    if not districts and (scope is not Scope.KYIV or _CITY_WIDE.search(norm)):
        districts = _BANK_DISTRICTS[scope]
    if not districts:
        return Classification(Kind.ATTACK, scope)  # a neighbourhood only: log, never broadcast
    return Classification(
        Kind.DISTRICT_ACCIDENT, scope, districts, partial=bool(_PARTIAL.search(norm))
    )


def classify(text: str) -> Classification:
    """Classify a post; posts outside Kyiv city scope give `Kind.NONE` with no scope.

    Order: emergency on/off, a schedule headline, an accident cue, then schedule wording
    anywhere in the body.
    """
    norm = normalize(text)
    head, sep, _ = norm.partition(":")
    if not sep:
        return _NOTHING
    head = head.strip()
    scope = next((s for pattern, s in _SCOPES if pattern.search(head)), None)
    if scope is None:
        return _NOTHING
    headline = normalize(next((line for line in text.splitlines() if line.strip()), ""))
    if kind := _match(_EMERGENCY_KINDS, norm) or _match(_SCHEDULE_KINDS, headline):
        return Classification(kind, scope)
    if _ACCIDENT.search(norm):
        return _accident(norm, scope)
    return Classification(_match(_SCHEDULE_KINDS, norm) or Kind.NONE, scope)
