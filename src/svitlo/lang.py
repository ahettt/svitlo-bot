"""Interface languages: the language type, the default and detection from Telegram.

Storage and the bot layer both import this module, so storage never imports the bot
layer. It imports nothing from the ``svitlo`` package itself.
"""

import re
from typing import Literal, get_args

Lang = Literal["uk", "ru"]
"""An interface language: Ukrainian or Russian."""
LANGS: tuple[Lang, ...] = get_args(Lang)
DEFAULT_LANG: Lang = "uk"
"""The language of a user whose language is not known."""


def language_from_code(code: str | None) -> Lang:
    """The interface language for a Telegram ``language_code`` (an IETF tag such as "ru-RU").

    Russian when the primary subtag is "ru" (any case); anything else, including no code,
    gives DEFAULT_LANG.
    """
    primary = re.split(r"[-_]", code or "", maxsplit=1)[0].strip().lower()
    return "ru" if primary == "ru" else DEFAULT_LANG
