"""Street suggestions for names typed in Russian, from the packaged label list.

YASNO's street search understands only Ukrainian substrings, so «Пчилки» or «Крещатик»
find nothing there. `suggest_streets` compares the typed words with the name words of
the known DTEK/YASNO labels (`street_bank.json`) on a letter skeleton that Russian and
Ukrainian spellings share, after cutting one inflection ending. The caller confirms the
suggestions through YASNO and lets the user choose: a suggestion is never auto-picked.
"""

import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import cache

from svitlo.geo.bank import street_bank
from svitlo.geo.normalize import LabelKey, ParsedLabel, parse_label
from svitlo.sources.yasno import street_query_words

MIN_STEM = 4  # letters an ending removal must leave; also the shortest stem matched as a prefix
MIN_FUZZY = 5  # the shortest stems compared by similarity
FUZZY_RATIO = 0.85  # difflib ratio at which two stems are one word («крещатик» ~ «хрещатик»)

_SKELETON = str.maketrans("ёіїыйєэґ", "еииииеег", "'’ʼ`´‘ʹьъ-")
# Endings `stem` cuts, as Ukrainian and Russian write them; compared as skeletons.
_ENDINGS = (
    *("ського", "ської", "ська", "ський", "ская", "ский", "ского"),
    *("ая", "ий", "ый", "ой", "ое", "ою", "а", "я", "у", "ю", "и", "е", "о"),
)
# Street types typed in Russian; `street_query_words` strips only the Ukrainian ones.
_RU_TYPES = ("улица", "переулок", "площадь", "набережная", "шоссе", "проезд", "тупик", "аллея")


def skeleton(word: str) -> str:
    """The letters Russian and Ukrainian spellings of a word share.

    Lowercase NFC with ё є э → е, і ї ы й → и and ґ → г; apostrophes, soft and hard
    signs and hyphens are dropped.
    """
    return unicodedata.normalize("NFC", word).lower().translate(_SKELETON)


_SKELETON_ENDINGS = sorted({skeleton(e) for e in _ENDINGS}, key=lambda e: (-len(e), e))
_TYPE_WORDS = frozenset(map(skeleton, _RU_TYPES))


def stem(word: str) -> str:
    """The skeleton without one inflection ending: the longest that leaves 4+ letters."""
    base = skeleton(word)
    for ending in _SKELETON_ENDINGS:
        if base.endswith(ending) and len(base) - len(ending) >= MIN_STEM:
            return base[: -len(ending)]
    return base


@dataclass(frozen=True, slots=True)
class _Word:
    skeleton: str
    stem: str

    @classmethod
    def of(cls, word: str) -> "_Word":
        return cls(skeleton(word), stem(word))


@dataclass(frozen=True, slots=True)
class _Street:
    label: str
    words: tuple[_Word, ...]  # the name without its type and location hints


@dataclass(frozen=True, slots=True)
class _Index:
    streets: tuple[_Street, ...]
    by_stem: dict[str, tuple[int, ...]]  # stem → positions in `streets`


def _preference(item: tuple[str, ParsedLabel]) -> tuple[bool, int, str]:
    label, parsed = item
    return bool(parsed.hints), len(label), label  # the plain YASNO-style label first


@cache
def _index() -> _Index:
    """One entry per street name (`label_key`), from the bank labels; built once (~0.1 s)."""
    parsed = [(label, parse_label(label)) for label in street_bank().labels]
    chosen: dict[LabelKey, str] = {}
    for label, found in sorted(parsed, key=_preference):
        chosen.setdefault(found.key, label)
    streets = tuple(
        _Street(label, tuple(_Word.of(token) for token in sorted(key[1])))
        for key, label in chosen.items()
    )
    by_stem: defaultdict[str, list[int]] = defaultdict(list)
    for i, street in enumerate(streets):
        for word_stem in {word.stem for word in street.words}:
            by_stem[word_stem].append(i)
    return _Index(streets, {word_stem: tuple(ids) for word_stem, ids in by_stem.items()})


def _matching_stems(word_stem: str, stems: Iterable[str]) -> set[str]:
    """The stems that match a typed word's stem.

    They are equal; or one starts the other and both have 4+ letters; or both have 5+
    letters and a difflib ratio of at least 0.85. Quick upper bounds skip most ratios.
    """
    matcher = SequenceMatcher(b=word_stem)
    found: set[str] = set()
    for other in stems:
        shorter = min(len(word_stem), len(other))
        if other == word_stem or (
            shorter >= MIN_STEM and (other.startswith(word_stem) or word_stem.startswith(other))
        ):
            found.add(other)
        elif shorter >= MIN_FUZZY:
            matcher.set_seq1(other)
            if (
                matcher.real_quick_ratio() >= FUZZY_RATIO
                and matcher.quick_ratio() >= FUZZY_RATIO
                and matcher.ratio() >= FUZZY_RATIO
            ):
                found.add(other)
    return found


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(a=a, b=b).ratio()


def _rank(
    typed: list[_Word], matching: list[set[str]], street: _Street
) -> tuple[int, float, int, str]:
    """Sort key of a matching street, best first.

    More exact stem matches, then typed words closer to their name words (difflib ratio
    of the skeletons, so «садовая» prefers «Садова» to «Садовий»), then fewer name words
    left unmatched, then the label.
    """
    exact = 0
    closeness = 0.0
    used: set[_Word] = set()
    for word, stems in zip(typed, matching, strict=True):
        is_exact, ratio, best = max(
            (
                (name_word.stem == word.stem, _ratio(word.skeleton, name_word.skeleton), name_word)
                for name_word in street.words
                if name_word.stem in stems
            ),
            key=lambda match: match[:2],
        )
        exact += is_exact
        closeness += ratio
        used.add(best)
    return -exact, -closeness, len(street.words) - len(used), street.label


def suggest_streets(text: str, limit: int = 20) -> list[str]:
    """Known street labels whose name matches every typed street word, best first.

    The words are those YASNO would be asked for (`street_query_words`), without Russian
    street types such as «улица». Each label stands for its street name: «вул. Садова»
    also covers «вул. Садова (Осокорки)». Returns [] when nothing matches.
    """
    typed = [
        _Word.of(word) for word in street_query_words(text) if skeleton(word) not in _TYPE_WORDS
    ]
    if not typed:
        return []
    index = _index()
    matching = [_matching_stems(word.stem, index.by_stem) for word in typed]
    candidates = set.intersection(
        *({i for word_stem in stems for i in index.by_stem[word_stem]} for stems in matching)
    )
    streets = sorted(
        (index.streets[i] for i in candidates), key=lambda s: _rank(typed, matching, s)
    )
    return [street.label for street in streets[:limit]]
