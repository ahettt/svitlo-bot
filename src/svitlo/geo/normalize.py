"""Kyiv street-label normalization, shared by the street-bank build and the runtime lookup.

A label such as ``"Дарницький р-н, вул.Садова 55 (Осокорки)"`` parses into a canonical
street type, the bare name and location hints. Its matching key is
``(type, frozenset(tokens))``, so word order, glued dots, apostrophe and quote variants,
Latin look-alikes and ordinal spellings do not matter, while the type does
(«вул. Спортивна» and «пл. Спортивна» are different streets).

House labels get `house_key`: ``"21/А"``, ``"21 а"`` and ``"21-A"`` share one key, while a
separator between two numbers stays, so the corner house «1/1» is never «11».
"""

import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum

DISTRICTS: tuple[str, ...] = (
    "Голосіївський",
    "Дарницький",
    "Деснянський",
    "Дніпровський",
    "Оболонський",
    "Печерський",
    "Подільський",
    "Святошинський",
    "Солом'янський",
    "Шевченківський",
)

_APOSTROPHE_RE = re.compile("[’ʼ'`´‘ʹ]")
_QUOTES = '«»"“”„'
_GLUED_DOT_RE = re.compile(r"(?<=[а-яіїє])\.(?=[А-ЯІЇЄа-яіїє0-9])")  # 'вул.Садова'
_LATIN_TO_CYRILLIC = str.maketrans("aceiopxy", "асеіорху")
_LATIN_TO_CYRILLIC_UPPER = str.maketrans("ABCEHIKMOPTXY", "АВСЕНІКМОРТХУ")
# A separator between a digit and a letter, in either order ('21/А', 'діл. 19').
_HOUSE_SEPARATOR_RE = re.compile(r"(?<=\d)[\s./-]+(?=[^\W\d_])|(?<=[^\W\d_])[\s./-]+(?=\d)")
_HOUSE_TRAILING_RE = re.compile(r"[\s.,]+$")
_ORDINAL_RE = re.compile(r"(\d+)\s*-?\s*(?:ша|га|тя|та|ма|ий|ій|ого|го|а|я|й|е|є)(?![а-яіїєґ'a-z])")
_LETTER_HYPHEN_RE = re.compile(r"(?<=[а-яіїє'])-(?=[а-яіїє])")
_NON_TOKEN_RE = re.compile(r"[^0-9а-яіїє ]")

# Type token (lowercase, trailing '.'/',' stripped) → canonical type.
STREET_TYPES: dict[str, str] = {
    "вул": "вулиця",
    "вулиця": "вулиця",
    "пров": "провулок",
    "провулок": "провулок",
    "просп": "проспект",
    "проспект": "проспект",
    "пр-т": "проспект",
    "бул": "бульвар",
    "бульв": "бульвар",
    "бульвар": "бульвар",
    "пл": "площа",
    "площа": "площа",
    "шосе": "шосе",
    "проїзд": "проїзд",
    "наб": "набережна",
    "набережна": "набережна",
    "узв": "узвіз",
    "узвіз": "узвіз",
    "туп": "тупик",
    "тупик": "тупик",
    "дор": "дорога",
    "дорога": "дорога",
    "алея": "алея",
    "майдан": "майдан",
    "лін": "лінія",
    "лінія": "лінія",
    "шлях": "шлях",
    "спуск": "спуск",
    "остр": "острів",
    "острів": "острів",
    "міст": "міст",
    "сквер": "сквер",
    "парк": "парк",
}
# Types that are also ordinary name words, so they only count at the start of a label.
_WEAK_TYPES = frozenset({"набережна", "лінія", "шлях", "острів", "парк", "сквер", "міст"})
# Full type words recognised anywhere in the name ('1-ий провулок Лісостеповий').
_STRONG_TYPE_WORDS = frozenset(
    word for word, typ in STREET_TYPES.items() if typ not in _WEAK_TYPES and len(word) > 4
)

# Hint prefixes (lowercase) → district.
_DISTRICT_HINTS: tuple[tuple[str, str], ...] = (
    ("голос", "Голосіївський"),
    ("дарн", "Дарницький"),
    ("деснян", "Деснянський"),
    ("дніпр", "Дніпровський"),
    ("оболон", "Оболонський"),
    ("печер", "Печерський"),
    ("поділ", "Подільський"),
    ("святош", "Святошинський"),
    ("солом", "Солом'янський"),
    ("шевч", "Шевченківський"),
)
# Neighbourhood substrings → district.
_NEIGHBOURHOOD_HINTS: dict[str, str] = {
    "осокорки": "Дарницький",
    "бортничі": "Дарницький",
    "жуляни": "Солом'янський",
    "троєщина": "Деснянський",
    "русанівські сади": "Дніпровський",
    "воскресенські сади": "Дніпровський",
    "городище": "Деснянський",
    "биківня": "Деснянський",
    "солом'янка": "Солом'янський",
}
# Substrings → bank ("L"/"R") for places inside Kyiv without a district hint.
_BANK_HINTS: dict[str, str] = {"берковець": "R"}
# Substrings → bank for places outside Kyiv city that DTEK Kyiv labels still mention.
_OUTSIDE_HINTS: dict[str, str] = {
    "гнідин": "L",
    "києво-свят": "R",
    "петр. борщ": "R",
    "петр.борщ": "R",
    "петропавлівська борщагівка": "R",
    "соф. борщ": "R",
    "коцюбинськ": "R",
    "козин": "R",
    "чайки": "R",
    "чайка": "R",
    "хотів": "R",
}
_DISTRICT_PREFIX_RE = re.compile(r"^(\S+\s*р-н\.?|\S+\s+район)\s*(.*)$")  # 'Дарн.р-н, …'
_COOPERATIVE_RE = re.compile(r"\s+(?:СТ|ст|Ст|с/т|С/Т|сдк|СДК|с-т)\s+\S.*$")  # '… СТ Дніпро'
_PARENS_RE = re.compile(r"\(([^)]*)\)")


class HintKind(StrEnum):
    DISTRICT = "district"
    NEIGHBOURHOOD = "neighbourhood"
    BANK = "bank"
    OUTSIDE = "outside"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class Hint:
    """A location annotation in a label.

    `value` is a district for DISTRICT and NEIGHBOURHOOD hints, a bank ("L"/"R") for
    BANK and OUTSIDE hints, and None for OTHER.
    """

    kind: HintKind
    value: str | None
    text: str


LabelKey = tuple[str | None, frozenset[str]]


@dataclass(frozen=True, slots=True)
class ParsedLabel:
    type: str | None
    name: str
    hints: tuple[Hint, ...]

    @property
    def key(self) -> LabelKey:
        return self.type, tokens(self.name)


def clean(text: str) -> str:
    """NFC, one apostrophe ('), no quotes, glued dots split ('вул.Садова'), single spaces."""
    text = unicodedata.normalize("NFC", text)
    text = _APOSTROPHE_RE.sub("'", text)
    for quote in _QUOTES:
        text = text.replace(quote, " ")
    text = _GLUED_DOT_RE.sub(". ", text)
    return " ".join(text.split())


def canon_type(word: str) -> str | None:
    """Canonical street type for a type token ('бульв.' → 'бульвар'), else None."""
    return STREET_TYPES.get(word.strip().lower().rstrip(".,"))


def canon_district(text: str) -> str | None:
    """District name from a source cell ('Солом’янський ', 'Голосіївський район'), else None."""
    name = _PARENS_RE.sub(" ", clean(text)).replace(" район", "").strip()
    return name if name in DISTRICTS else None


def tokens(name: str) -> frozenset[str]:
    """Order-free name tokens: lowercase, Cyrillic only, ґ→г, ordinals as numbers.

    Hyphenated words are joined and apostrophes dropped ('Солом'янська' → 'соломянська').
    """
    text = clean(name).lower().translate(_LATIN_TO_CYRILLIC).replace("ґ", "г")
    text = _ORDINAL_RE.sub(r"\1", text)
    text = _LETTER_HYPHEN_RE.sub("", text)
    text = _NON_TOKEN_RE.sub(" ", text.replace("'", ""))
    return frozenset(text.split())


def house_key(label: str) -> str:
    """Matching key of a house label: '21/А', '21 а' and '21-A' (Latin) all give '21А'.

    NFC, upper case, Latin look-alikes as Cyrillic, single spaces, no separator
    (space, '.', '/', '-') between a digit and a letter, and no trailing '.' or ','.
    A separator between two digits stays: '1/1' and '11' are different houses.
    """
    text = unicodedata.normalize("NFC", label).upper().translate(_LATIN_TO_CYRILLIC_UPPER)
    text = _HOUSE_SEPARATOR_RE.sub("", " ".join(text.split()))
    return _HOUSE_TRAILING_RE.sub("", text)


def classify_hint(text: str) -> Hint | None:
    """Classify a hint fragment; None for an empty one."""
    hint = clean(text).lower().strip(" ,.")
    if not hint:
        return None
    for marker, bank in _OUTSIDE_HINTS.items():
        if marker in hint:
            return Hint(HintKind.OUTSIDE, bank, hint)
    if not hint.startswith("києво"):
        for prefix, district in _DISTRICT_HINTS:
            if hint.startswith(prefix):
                return Hint(HintKind.DISTRICT, district, hint)
    for marker, district in _NEIGHBOURHOOD_HINTS.items():
        if marker in hint:
            return Hint(HintKind.NEIGHBOURHOOD, district, hint)
    for marker, bank in _BANK_HINTS.items():
        if marker in hint:
            return Hint(HintKind.BANK, bank, hint)
    return Hint(HintKind.OTHER, None, hint)


def _is_type_start(segment: str) -> bool:
    return canon_type(segment.split()[0]) is not None


def _is_street_candidate(segment: str) -> bool:
    hint = classify_hint(segment)
    return hint is not None and hint.kind is HintKind.OTHER


def parse_label(label: str) -> ParsedLabel:
    """Split a DTEK/YASNO street label into canonical type, bare name and hints.

    Hints come from parentheses, district prefixes ('Дарницький р-н, …'), extra
    comma-separated segments and cooperative suffixes ('… СТ Дніпро').
    """
    text = clean(label)
    raw_hints = _PARENS_RE.findall(text)
    text = " ".join(_PARENS_RE.sub(" ", text).split()).strip(" ,")
    segments: list[str] = []
    for part in text.split(","):
        segment = part.strip()
        if m := _DISTRICT_PREFIX_RE.match(segment):
            raw_hints.append(m.group(1))
            segment = m.group(2).strip()
        if segment:
            segments.append(segment)

    idx = next((i for i, s in enumerate(segments) if _is_type_start(s)), None)
    if idx is None:
        idx = next((i for i, s in enumerate(segments) if _is_street_candidate(s)), None)
    street = segments[idx] if idx is not None else ""
    idx2 = idx
    if (
        idx is not None
        and len(street.split()) == 1
        and _is_type_start(street)
        and idx + 1 < len(segments)
    ):
        idx2 = idx + 1  # 'вул, Садова 12'
        street = f"{street} {segments[idx2]}"
    raw_hints.extend(s for i, s in enumerate(segments) if i not in (idx, idx2))
    if m := _COOPERATIVE_RE.search(street):
        raw_hints.append(m.group(0).strip())
        street = street[: m.start()].strip()

    words = street.split()
    street_type = None
    if words and (street_type := canon_type(words[0])):
        words = words[1:]
    else:
        for i, word in enumerate(words):
            if word.lower() in _STRONG_TYPE_WORDS:
                street_type = STREET_TYPES[word.lower()]
                words = words[:i] + words[i + 1 :]
                break
    hints = tuple(h for h in map(classify_hint, raw_hints) if h is not None)
    return ParsedLabel(street_type, " ".join(words), hints)


def label_key(label: str) -> LabelKey:
    """Matching key ``(type, frozenset(tokens))`` of a street label."""
    return parse_label(label).key
