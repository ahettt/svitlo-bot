import subprocess
import sys

import pytest

from svitlo.lang import DEFAULT_LANG, LANGS, language_from_code


@pytest.mark.parametrize("code", ["ru", "ru-RU", "RU", "ru_UA", " ru "])
def test_russian_codes_give_russian(code: str) -> None:
    assert language_from_code(code) == "ru"


@pytest.mark.parametrize("code", ["uk", "uk-UA", "en", "be", "pt-br", "rue", "", None])
def test_every_other_code_gives_the_default(code: str | None) -> None:
    assert language_from_code(code) == "uk"


def test_languages_and_default() -> None:
    assert LANGS == ("uk", "ru")
    assert DEFAULT_LANG == "uk"
    assert DEFAULT_LANG in LANGS


def test_storage_does_not_import_the_bot_layer() -> None:
    code = (
        "import svitlo.storage.repo, sys; "
        "assert not [m for m in sys.modules if m.startswith('svitlo.bot')]"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
