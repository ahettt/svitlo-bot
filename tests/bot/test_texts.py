"""The uk/ru catalog: both languages have the same shape, and Texts resolves them."""

import re
import string
from collections import Counter
from collections.abc import Iterator, Mapping

import pytest

from svitlo.bot.handlers.common import _letters
from svitlo.bot.inputs import MAX_NAME_CHARS, InputError, parse_name
from svitlo.bot.menu import Problem
from svitlo.bot.texts import RU, UK, Texts, Tr, tx
from svitlo.storage.repo import MAX_ADDRESSES, MAX_DIGEST_TIMES, REMIND_MAX

PAIRS = {name: value for name, value in vars(Texts).items() if isinstance(value, Tr)}
NEUTRAL = {
    name: value
    for name, value in vars(Texts).items()
    if name.isupper() and not isinstance(value, Tr)
}
TAG = re.compile(r"</?[a-z]+>")


def fields(template: str) -> Counter[tuple[str, str | None, str | None]]:
    return Counter(
        (field, conversion, spec)
        for _, field, spec, conversion in string.Formatter().parse(template)
        if field is not None
    )


def assert_same_shape(key: str, uk: object, ru: object) -> None:
    assert type(uk) is type(ru), key
    if isinstance(uk, str):
        assert isinstance(ru, str)
        assert fields(uk) == fields(ru), key
        assert TAG.findall(uk) == TAG.findall(ru), key
    elif isinstance(uk, Mapping):
        assert isinstance(ru, Mapping)
        assert uk.keys() == ru.keys(), key
        for name in uk:
            assert_same_shape(f"{key}[{name!r}]", uk[name], ru[name])
    elif isinstance(uk, tuple):
        assert isinstance(ru, tuple)
        assert len(uk) == len(ru), key
        for index, (one, other) in enumerate(zip(uk, ru, strict=True)):
            assert_same_shape(f"{key}[{index}]", one, other)
    else:
        pytest.fail(f"{key}: unexpected {type(uk).__name__}")


def test_the_catalog_has_pairs_and_neutral_values() -> None:
    assert len(PAIRS) > 150
    assert {"MARK_ON", "RANGE", "DATE", "SETTINGS_WORDS", "INPUT_FAILED"} <= NEUTRAL.keys()


@pytest.mark.parametrize("name", sorted(PAIRS))
def test_both_languages_have_the_same_shape(name: str) -> None:
    pair = PAIRS[name]
    assert_same_shape(name, pair.uk, pair.ru)


def test_tuples_keep_their_length() -> None:
    assert len(UK.MONTHS_GENITIVE) == len(RU.MONTHS_GENITIVE) == 12
    assert len(UK.ALERT_NAMES) == len(RU.ALERT_NAMES) == 3


@pytest.mark.parametrize(
    ("uk", "ru"),
    [
        ("{a}", "{b}"),
        ("{a} {a}", "{a}"),
        ("{a!r}", "{a}"),
        ("{a:>3}", "{a}"),
        ("text", ("text",)),
        ({"x": "1", "y": "2"}, {"x": "1"}),
        ({"x": "{a}"}, {"x": "{b}"}),
        (("a", "b"), ("a",)),
        (("{a}",), ("{b}",)),
    ],
)
def test_a_mismatched_pair_fails_when_its_class_is_created(uk: object, ru: object) -> None:
    with pytest.raises(ValueError, match="BROKEN"):

        class Throwaway:
            BROKEN = Tr(uk=uk, ru=ru)


def test_placeholders_may_come_in_another_order() -> None:
    class Throwaway:
        FINE = Tr(uk="{b}, {a}", ru="{a} {b}")

    assert Throwaway.FINE.name == "FINE"


def test_both_values_are_required_by_keyword() -> None:
    with pytest.raises(TypeError):
        Tr(uk="a")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        Tr("a", "b")  # type: ignore[misc]


def test_tx_gives_the_catalog_of_a_language() -> None:
    assert tx("uk") is UK
    assert tx("ru") is RU
    assert (UK.lang, RU.lang) == ("uk", "ru")
    with pytest.raises(ValueError, match="de"):
        tx("de")  # type: ignore[arg-type]


@pytest.mark.parametrize("name", sorted(PAIRS))
def test_an_instance_reads_its_language_and_the_class_the_pair(name: str) -> None:
    pair = getattr(Texts, name)
    assert pair is PAIRS[name]
    assert getattr(UK, name) is pair.uk
    assert getattr(RU, name) is pair.ru


def test_variants_are_both_values_of_a_string() -> None:
    assert Texts.BTN_REFRESH.variants == {UK.BTN_REFRESH, RU.BTN_REFRESH}
    with pytest.raises(TypeError):
        _ = Texts.BTN_BANK.variants


def test_reply_button_variants_do_not_overlap() -> None:
    buttons = [
        Texts.BTN_REFRESH,
        Texts.BTN_SETTINGS,
        Texts.BTN_CHANGE_ADDRESS,
        Texts.BTN_ADDRESSES,
        Texts.BTN_LIGHT,
        Texts.BTN_STATS,  # legacy: off the keyboard, still on old clients
    ]
    for index, one in enumerate(buttons):
        for other in buttons[index + 1 :]:
            assert one.variants.isdisjoint(other.variants), (one, other)


def test_a_pair_cannot_be_used_as_text() -> None:
    with pytest.raises(TypeError):
        str(Texts.START)
    with pytest.raises(TypeError):
        f"{Texts.START}"
    assert repr(Texts.START).startswith("Tr(START, uk=")


@pytest.mark.parametrize("name", sorted(NEUTRAL))
def test_neutral_values_are_the_same_in_both_languages(name: str) -> None:
    assert getattr(UK, name) is getattr(RU, name) is getattr(Texts, name)


def test_bot_commands_match_in_both_languages() -> None:
    order = ["start", "settings", "address", "light", "language", "help"]  # light: stats' slot
    assert list(UK.BOT_COMMANDS) == list(RU.BOT_COMMANDS) == order
    for description in [*UK.BOT_COMMANDS.values(), *RU.BOT_COMMANDS.values()]:
        assert 3 <= len(description) <= 256, description


def test_language_and_settings_words_do_not_overlap() -> None:
    language = {_letters(word) for word in Texts.LANGUAGE_WORDS}
    settings = {_letters(word) for word in Texts.SETTINGS_WORDS}
    assert len(language) == len(Texts.LANGUAGE_WORDS) == 3
    assert language.isdisjoint(settings)


def test_the_light_words_overlap_no_other_typed_words() -> None:
    """Each typed word opens one screen: the light check (its own words and v7's
    statistics words, which old habits still send), the settings or the language."""
    lists = {
        "light": Texts.LIGHT_WORDS,
        "legacy stats": Texts.LEGACY_STATS_WORDS,
        "settings": Texts.SETTINGS_WORDS,
        "language": Texts.LANGUAGE_WORDS,
    }
    letters = {name: {_letters(word) for word in words} for name, words in lists.items()}
    for name, words in lists.items():
        assert len(letters[name]) == len(words), name  # no word twice
        assert "" not in letters[name], name  # every word has letters
    names = list(lists)
    for index, one in enumerate(names):
        for other in names[index + 1 :]:
            assert letters[one].isdisjoint(letters[other]), (one, other)
    assert {"свет", "світло", "естьлисвет", "чиєсвітло"} <= letters["light"]
    assert letters["legacy stats"] == {"статистика", "stats"}
    # The light button, typed as text, is one of the light words.
    assert {_letters(label) for label in Texts.BTN_LIGHT.variants} <= letters["light"]


def test_the_language_switch_texts_exist() -> None:
    assert {"BTN_SECTION_LANGUAGE", "MENU_LANGUAGE", "LANG_NAMES", "LANGUAGE_WORDS"} <= (
        NEUTRAL.keys()
    )
    assert {"SUMMARY_LANGUAGE", "LANGUAGE_CHANGED"} <= PAIRS.keys()
    assert Texts.LANG_NAMES.keys() == {"uk", "ru"}
    with pytest.raises(TypeError):
        Texts.LANG_NAMES["uk"] = "x"  # type: ignore[index]
    assert fields(RU.SUMMARY_LANGUAGE) == fields(UK.SUMMARY_LANGUAGE) == {("value", None, ""): 1}


# --- The Ukrainian translation ------------------------------------------------------


def leaves(key: str, value: object) -> Iterator[tuple[str, str]]:
    """Every string of a value with its path, through dicts and tuples."""
    if isinstance(value, str):
        yield key, value
    elif isinstance(value, Mapping):
        for name, item in value.items():
            yield from leaves(f"{key}[{name!r}]", item)
    elif isinstance(value, tuple):
        for index, item in enumerate(value):
            yield from leaves(f"{key}[{index}]", item)


UK_LEAVES = dict(leaf for name, pair in PAIRS.items() for leaf in leaves(name, pair.uk))
RU_LEAVES = dict(leaf for name, pair in PAIRS.items() for leaf in leaves(name, pair.ru))
LEAVES = {"uk": UK_LEAVES, "ru": RU_LEAVES}
CYRILLIC = re.compile(r"[\u0400-\u04ff]")
RUSSIAN_ONLY = re.compile(r"[ыэъё]", re.IGNORECASE)
UKRAINIAN_ONLY = re.compile(r"[іїєґ]", re.IGNORECASE)
MIXED_WORD = re.compile(r"(?i)[а-яіїєґё][a-z]|[a-z][а-яіїєґё]")
# Any apostrophe-like mark between two letters: ' ʼ ’ ‘ `
APOSTROPHE = re.compile(r"(?<=[^\W\d_])['\u02bc\u2019\u2018`](?=[^\W\d_])")
FORBIDDEN_UK = [
    *(
        re.compile(pattern, re.IGNORECASE)
        for pattern in (
            r"черг",  # група, never черга
            r"хв\.",  # хв and год have no dot
            r"год\.",
            r"на протязі",  # протягом
            r"слідуюч",  # наступний
            r"співпада",  # збігатися
            r"відмінен",  # скасовано
            r"\bвірно",  # правильно
            r"за Києвом",  # за київським часом
        )
    ),
    re.compile(r"Через"),  # «За N хв»
]
# {street} is a YASNO label with its type in front («вул. Пчілки Олени», «пров. Садовий»).
STREET_TYPE_TWICE = re.compile(r"(?i)\bвулиц\w*\s+\{street\}")
# Russian values that quote the Ukrainian street example on purpose.
STREET_EXAMPLE = "Пчілки"
RU_WITH_STREET_EXAMPLE = {"ASK_ADDRESS", "STREET_NOT_FOUND"}
# Leaves with Cyrillic that are rightly the same in both languages, each with the reason.
SAME_IN_BOTH = {
    "BTN_BACK": "«← Назад» is the same word in both languages",
    "DISTRICT": "«р-н» is the same abbreviation, and district names are Ukrainian in both",
    "DAY_TOMORROW": "«Завтра» is the same word in both languages",
    "BANK_DETECTED": "«берег» is the same word; the districts and the bank fill in the rest",
    "BANK_SET": "«Берег» is the same word; the bank name fills in the language",
    "BTN_ADDRESS_BANK": "«Берег» is the same word; the bank name fills in the language",
    "BTN_BANK_UNKNOWN": "«Не знаю» is the same in both languages",
    "BTN_LOOK_MARKS": "«Значки» is the glossary term in both languages",
    "BTN_STATS": "«📊 Статистика» is the same word in both languages",
}
QUOTE = re.compile(r"«([^«»]*)»")
# Quoted text that is neither a button nor a typed word.
QUOTED_EXAMPLES = {"Пчілки 1"}
TYPED_WORDS = {
    _letters(word) for word in (*Texts.SETTINGS_WORDS, *Texts.LANGUAGE_WORDS, *Texts.LIGHT_WORDS)
}
# Texts shown by callback.answer, which Telegram cuts at 200 characters.
CALLBACK_ALERTS = [
    "BUTTON_OUTDATED",
    "MENU_UNAVAILABLE",
    "SETTINGS_INVALID",
    "TIMES_FULL",
    "STALE_CHOICE",
    "ADDRESS_NEEDED",
    "BANK_SAVED",
    "SETTINGS_SAVED",
    "SETTINGS_RESET",
    "MENU_UPDATED",
    "ADDRESS_GONE",
    "ADDRESSES_FULL",
    "NAME_TAKEN",
    "STALE_LIST",
    "STALE_FLOW",
    "CHOOSE_ADDRESS_FIRST",
    "ADDRESS_DELETED",
    "ADDRESS_PRIMARY_SET",
]
CATALOGS = pytest.mark.parametrize("t", [UK, RU], ids=["uk", "ru"])


def pair_leaves(name: str) -> list[tuple[str, str, str]]:
    """(path, uk, ru) for every string of the pair `name`."""
    uk = dict(leaves(name, PAIRS[name].uk))
    ru = dict(leaves(name, PAIRS[name].ru))
    return [(path, uk[path], ru[path]) for path in uk]


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def label_words(label: str) -> str:
    """The words of a button label before its «:», without a leading emoji."""
    return re.sub(r"^\W+", "", label.split(":")[0])


def button_labels(t: Texts) -> set[str]:
    labels: set[str] = set()
    for name in vars(Texts):
        if not name.startswith("BTN_"):
            continue
        value = getattr(t, name)
        if isinstance(value, str):
            labels.add(value)
        elif isinstance(value, Mapping):
            labels.update(item for item in value.values() if isinstance(item, str))
    return labels


@pytest.mark.parametrize("name", sorted(PAIRS))
def test_uk_is_a_real_translation(name: str) -> None:
    for path, uk, _ in pair_leaves(name):
        assert "[uk]" not in uk, path
        assert not RUSSIAN_ONLY.search(uk), (path, uk)


@pytest.mark.parametrize("name", sorted(PAIRS))
def test_ru_has_no_ukrainian_letters(name: str) -> None:
    for path, _, ru in pair_leaves(name):
        text = ru.replace(STREET_EXAMPLE, "") if name in RU_WITH_STREET_EXAMPLE else ru
        assert not UKRAINIAN_ONLY.search(text), (path, ru)


def test_both_languages_keep_the_ukrainian_street_example() -> None:
    for t in (UK, RU):
        assert t.ASK_ADDRESS.endswith(f"{STREET_EXAMPLE} 1")
        assert f"«{STREET_EXAMPLE} 1»" in t.STREET_NOT_FOUND


@pytest.mark.parametrize("name", sorted(PAIRS))
def test_uk_apostrophes_are_typographic(name: str) -> None:
    for path, uk, _ in pair_leaves(name):
        assert "'" not in uk, path
        assert "\u02bc" not in uk, path  # modifier letter apostrophe
        assert set(APOSTROPHE.findall(uk)) <= {"\u2019"}, path


@pytest.mark.parametrize("name", sorted(PAIRS))
def test_no_word_mixes_latin_and_cyrillic(name: str) -> None:
    for path, uk, ru in pair_leaves(name):
        assert not MIXED_WORD.search(uk), (path, uk)
        assert not MIXED_WORD.search(ru), (path, ru)


@pytest.mark.parametrize("name", sorted(PAIRS))
def test_uk_avoids_calques_and_wrong_forms(name: str) -> None:
    for path, uk, _ in pair_leaves(name):
        for pattern in FORBIDDEN_UK:
            assert not pattern.search(uk), (path, pattern.pattern, uk)


def test_uk_does_not_name_the_street_type_twice() -> None:
    for path, uk in UK_LEAVES.items():
        assert not STREET_TYPE_TWICE.search(uk), (path, uk)


@pytest.mark.parametrize("name", sorted(PAIRS))
def test_uk_differs_from_ru(name: str) -> None:
    for path, uk, ru in pair_leaves(name):
        if CYRILLIC.search(uk) and path not in SAME_IN_BOTH:
            assert uk != ru, path


def test_the_same_in_both_list_is_current() -> None:
    for path in SAME_IN_BOTH:
        assert UK_LEAVES[path] == RU_LEAVES[path], path


@pytest.mark.parametrize("name", sorted(PAIRS))
def test_every_template_formats_in_both_languages(name: str) -> None:
    for path, uk, ru in pair_leaves(name):
        for text in (uk, ru):
            dummies = {field: "1" for field, _, _ in fields(text)}
            assert "{" not in text.format(**dummies), path


@CATALOGS
def test_quoted_button_names_match_the_buttons(t: Texts) -> None:
    labels = button_labels(t)
    plain = {t.BTN_MODE["scheduled"], label_words(t.BTN_SCHEDULE_MODE)}
    plain.add(label_words(t.BTN_QUIET_SOUND))
    for path, text in LEAVES[t.lang].items():
        for quote in QUOTE.findall(text):
            if "{" in quote or quote in QUOTED_EXAMPLES:
                continue
            if not quote[:1].isalnum():  # an emoji first: a whole button label
                assert quote in labels, (path, quote)
            elif quote[:1].islower():
                assert _letters(quote) in TYPED_WORDS, (path, quote)
            else:
                assert quote in plain, (path, quote)
    assert f"«{label_words(t.BTN_SCHEDULE_MODE)}»" in t.TIMES_INACTIVE
    assert f"«{t.BTN_MODE['scheduled']}»" in t.TIMES_INACTIVE
    assert t.QUIET_SOUND_HINT.startswith(f"«{label_words(t.BTN_QUIET_SOUND)}»")


@CATALOGS
def test_help_and_the_release_message_quote_typed_words(t: Texts) -> None:
    for text in (t.HELP, t.ANNOUNCE_PLAN6):
        typed = [quote for quote in QUOTE.findall(text) if quote[:1].islower()]
        assert typed, text
        assert all(_letters(quote) in TYPED_WORDS for quote in typed), typed
    assert "/language" in t.HELP


@CATALOGS
def test_help_no_longer_offers_the_statistics(t: Texts) -> None:
    """The statistics screen is gone (2026-10-24): /help names neither its button nor
    /stats, and the «/» menu has no /stats."""
    assert t.BTN_STATS not in t.HELP
    assert "📊" not in t.HELP
    assert "/stats" not in t.HELP
    assert "stats" not in t.BOT_COMMANDS


def test_the_statistics_texts_are_gone_but_the_legacy_button() -> None:
    """Only the 📊 label stays, so old keyboards' presses can still be matched."""
    stats = {name for name in (*PAIRS, *NEUTRAL) if name.startswith("STATS_")}
    assert stats == set()
    assert "BTN_STATS" in PAIRS


def test_ru_never_says_bolshe_chem() -> None:
    assert [path for path, ru in RU_LEAVES.items() if "больше чем" in ru] == []


@CATALOGS
def test_the_admin_report_is_in_no_menu(t: Texts) -> None:
    """/report works only in the admin chat, so neither the «/» menu nor /help names it."""
    assert "report" not in t.BOT_COMMANDS
    assert "/report" not in t.HELP


def test_help_quotes_the_language_word_of_its_language() -> None:
    uk_word, ru_word, _ = Texts.LANGUAGE_WORDS  # мова, язык, language
    assert f"«{uk_word}»" in UK.HELP
    assert f"«{ru_word}»" in RU.HELP


@CATALOGS
def test_help_says_that_dtek_s_records_at_the_address_are_told(t: Texts) -> None:
    """v9 (release gate, 2026-10-24): one line under the intro."""
    line = {
        "uk": "Якщо ДТЕК зареєструє відключення за вашою адресою, я напишу.",
        "ru": "Если ДТЭК зарегистрирует отключение по вашему адресу, я напишу.",
    }[t.lang]
    assert t.HELP.split("\n")[1] == line


@CATALOGS
def test_help_offers_the_light_check(t: Texts) -> None:
    """/help names the «💡» button, /light and the light word of its language, on the
    line the statistics had (after the addresses, before the settings)."""
    line = next(line for line in t.HELP.split("\n") if line.startswith(t.BTN_LIGHT))
    assert "/light" in line
    word = {"uk": "світло", "ru": "свет"}[t.lang]
    assert f"«{word}»" in line
    assert word in Texts.LIGHT_WORDS
    lines = t.HELP.split("\n")
    assert (
        lines.index(line)
        == next(index for index, text in enumerate(lines) if text.startswith(t.BTN_ADDRESSES)) + 1
    )
    assert lines[lines.index(line) + 1].startswith(t.BTN_SETTINGS)


@CATALOGS
@pytest.mark.parametrize("name", CALLBACK_ALERTS)
def test_callback_alerts_fit_in_200_characters(t: Texts, name: str) -> None:
    text = getattr(t, name).format(count=MAX_DIGEST_TIMES)
    assert "{" not in text
    assert utf16_len(text) <= 200, text


def test_full_word_plurals_rest_on_fixed_limits() -> None:
    # «до 240 хвилин», «6 разів» and «5 адрес/адресов» (ADDRESSES_FULL, ANNOUNCE_PLAN6) are
    # full words only because these never change.
    assert REMIND_MAX == 240
    assert MAX_DIGEST_TIMES == 6
    assert MAX_ADDRESSES == 5
    for t in (UK, RU):
        assert str(MAX_DIGEST_TIMES) in t.MENU_MODE
        assert str(MAX_ADDRESSES) in t.ANNOUNCE_PLAN6


# --- v6: addresses ---------------------------------------------------------------


def test_the_name_tag_is_a_bold_line() -> None:
    assert Texts.ADDRESS_TAG.format(name="x") == "<b>x</b>"


@CATALOGS
def test_the_default_name_is_a_valid_name(t: Texts) -> None:
    assert parse_name(t.ADDRESS_NAME_DEFAULT) == t.ADDRESS_NAME_DEFAULT


@CATALOGS
def test_every_refusal_has_a_text(t: Texts) -> None:
    # menu.render_problem and the dump read INPUT_ERROR[code] for every code.
    codes = {code.value for code in (*InputError, *Problem)}
    assert codes <= t.INPUT_ERROR.keys()


def test_the_name_texts_rest_on_a_fixed_limit() -> None:
    # «до 24 символів» is literal: menu._limits formats only {min}, {max} and {count}.
    assert MAX_NAME_CHARS == 24
    for t in (UK, RU):
        for text in (t.NAME_PROMPT, t.NAME_PROMPT_NEW, t.INPUT_ERROR["name_long"]):
            assert str(MAX_NAME_CHARS) in text, text


# v6 swapped the multi-address wording into the existing keys (START, CURRENT_ADDRESS,
# HELP, OTHER_TEXT, BOT_COMMANDS, GROUP_NOT_CONFIRMED, MENU_RESET) and dropped the texts of
# the one-address settings screens.
GONE = ["BTN_SECTION_ADDRESS", "MENU_ADDRESS", "MENU_NO_ADDRESS", "BTN_ADDRESS_CHANGE"]


def test_no_multi_wording_is_left_aside() -> None:
    assert [name for name in PAIRS if name.endswith("MULTI")] == []  # the swapped-in pairs
    assert [name for name in [*GONE, "BTN_SCHEDULE_PIN"] if name in PAIRS] == []


@CATALOGS
def test_the_texts_point_to_the_address_list(t: Texts) -> None:
    for text in (t.CURRENT_ADDRESS, t.OTHER_TEXT, t.GROUP_NOT_CONFIRMED, t.ANNOUNCE_PLAN6):
        assert f"«{t.BTN_ADDRESSES}»" in text, text
    assert t.BTN_ADDRESSES in t.HELP
    for text in (t.START, t.CURRENT_ADDRESS, t.HELP, t.OTHER_TEXT, t.GROUP_NOT_CONFIRMED):
        assert t.BTN_CHANGE_ADDRESS not in text, text
