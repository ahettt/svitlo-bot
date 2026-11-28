"""Guard for the interface languages: every text a user reads comes from the catalog.

A pure `ast` scan of `src/svitlo`. It fails when code pins one language (imports the
catalog of one language or reads a text off the texts module), or when a Ukrainian or
Russian literal slips into code instead of `svitlo.bot.texts`.
"""

import ast
import re
from collections.abc import Set
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
TEXTS_MODULE = "svitlo.bot.texts"
TEXTS_FILE = "svitlo/bot/texts.py"
APP_FILE = "svitlo/app.py"  # sets the «/» command menu of both languages at startup
ONE_LANGUAGE = frozenset({"UK", "RU"})  # catalogs of one language: app.py only
MODULE_API = frozenset({"Texts", "Tr", "tx"})
CYRILLIC = re.compile("[\u0400-\u04ff]")

# Cyrillic that is data the bot matches, never text it shows.
ALLOWED_MODULES = {
    "svitlo/emergency/classifier.py": "the Ukrainian wording of DTEK posts",
    "svitlo/geo/fuzzy.py": "letters Russian and Ukrainian street spellings share",
    "svitlo/geo/normalize.py": "street types and districts in YASNO/DTEK labels",
}
ALLOWED_NAMES = {  # top-level names, by module
    ("svitlo/bot/inputs.py", "_MINUTES"): "unit words typed after reminder minutes",
    ("svitlo/bot/services.py", "_HOUSE_PREFIX"): "house prefixes typed before a number",
    ("svitlo/emergency/dtek_house.py", "_SUB_TYPE_CLASSES"): (
        "DTEK sub_type wording in getHomeNum records"
    ),
    ("svitlo/engine/notifier.py", "_LEFT_BANK_DISTRICTS"): "district names from DTEK",
    ("svitlo/sources/yasno.py", "_STREET_PREFIX_RE"): "street types typed in a search",
}


def _sources() -> dict[str, ast.Module]:
    """Every module of the package by its path relative to src, e.g. "svitlo/app.py"."""
    return {
        file.relative_to(SRC).as_posix(): ast.parse(file.read_text(encoding="utf-8"))
        for file in sorted(SRC.glob("svitlo/**/*.py"))
    }


def _imported_from(node: ast.ImportFrom, path: str) -> str:
    """The absolute module name of a ``from … import`` in the module at `path`."""
    if not node.level:
        return node.module or ""
    package = path.split("/")[:-1]  # a module's directory is its package
    base = package[: len(package) - node.level + 1]
    return ".".join([*base, node.module] if node.module else base)


def _dotted(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return None if base is None else f"{base}.{node.attr}"
    return None


def _assigned_names(statement: ast.stmt) -> set[str]:
    """The names an assignment binds; none for any other statement."""
    if isinstance(statement, ast.Assign):
        targets = statement.targets
    elif isinstance(statement, ast.AnnAssign):
        targets = [statement.target]
    else:
        return set()
    return {target.id for target in targets if isinstance(target, ast.Name)}


def _cyrillic_strings(node: ast.AST, skipped: Set[int] = frozenset()) -> list[ast.Constant]:
    return [
        child
        for child in ast.walk(node)
        if isinstance(child, ast.Constant)
        and isinstance(child.value, str)
        and id(child) not in skipped
        and CYRILLIC.search(child.value)
    ]


def one_language_imports(path: str, tree: ast.Module) -> list[str]:
    """``from svitlo.bot.texts import UK`` (or RU) outside app.py."""
    if path == APP_FILE:
        return []
    return [
        f"{path}:{node.lineno}: imports {alias.name} from {TEXTS_MODULE}"
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and _imported_from(node, path) == TEXTS_MODULE
        for alias in node.names
        if alias.name in ONE_LANGUAGE
    ]


def _texts_bindings(path: str, tree: ast.Module) -> set[str]:
    """The (dotted) names that stand for the texts module in this module."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(
                alias.asname or alias.name for alias in node.names if alias.name == TEXTS_MODULE
            )
        elif isinstance(node, ast.ImportFrom):
            module = _imported_from(node, path)
            names.update(
                alias.asname or alias.name
                for alias in node.names
                if f"{module}.{alias.name}" == TEXTS_MODULE
            )
    return names


def texts_module_reads(path: str, tree: ast.Module) -> list[str]:
    """Reads off the texts module other than its API: `Texts`, `Tr` and `tx` (and the
    catalogs of one language in app.py)."""
    bindings = _texts_bindings(path, tree)
    allowed = MODULE_API | ONE_LANGUAGE if path == APP_FILE else MODULE_API
    return [
        f"{path}:{node.lineno}: reads {node.attr} off {TEXTS_MODULE}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and _dotted(node.value) in bindings
        and node.attr not in allowed
    ]


def _not_shown(path: str, tree: ast.Module) -> set[int]:
    """Ids of the strings that are no interface text: docstrings and other bare string
    statements (attribute docstrings), and whatever an allowlisted name is bound to."""
    skipped = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    for statement in tree.body:
        if any((path, name) in ALLOWED_NAMES for name in _assigned_names(statement)):
            skipped.update(id(node) for node in ast.walk(statement))
    return skipped


def cyrillic_literals(path: str, tree: ast.Module) -> list[str]:
    """String literals with Cyrillic outside the catalog, f-string pieces included."""
    if path == TEXTS_FILE or path in ALLOWED_MODULES:
        return []
    return [
        f"{path}:{node.lineno}: {node.value[:40]!r}"
        for node in _cyrillic_strings(tree, _not_shown(path, tree))
    ]


def _scan(source: str, path: str = "svitlo/bot/example.py") -> list[str]:
    tree = ast.parse(source)
    return [
        *one_language_imports(path, tree),
        *texts_module_reads(path, tree),
        *cyrillic_literals(path, tree),
    ]


# --- The source tree ----------------------------------------------------------


def test_no_module_but_app_imports_the_catalog_of_one_language() -> None:
    found = [hit for path, tree in _sources().items() for hit in one_language_imports(path, tree)]
    assert found == []


def test_the_texts_module_is_read_only_through_its_api() -> None:
    found = [hit for path, tree in _sources().items() for hit in texts_module_reads(path, tree)]
    assert found == []


def test_no_cyrillic_literal_outside_the_catalog() -> None:
    found = [hit for path, tree in _sources().items() for hit in cyrillic_literals(path, tree)]
    assert found == [], "move these into svitlo/bot/texts.py, or allowlist them with a reason"


def test_every_allowlisted_place_still_holds_cyrillic() -> None:
    """The allowlist names real places, so a rename leaves no stale entry behind."""
    sources = _sources()
    for path in ALLOWED_MODULES:
        tree = sources[path]
        assert _cyrillic_strings(tree, _not_shown(path, tree)), path
    for path, name in ALLOWED_NAMES:
        (statement,) = [s for s in sources[path].body if name in _assigned_names(s)]
        assert _cyrillic_strings(statement), (path, name)


# --- The scan itself ----------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "from svitlo.bot.texts import RU\n",
        "from svitlo.bot.texts import Texts, UK as t\n",
        "from .texts import RU\n",
        "from svitlo.bot import texts\ntexts.START\n",
        "from svitlo.bot import texts as catalog\ncatalog.RU.START\n",
        "from . import texts\ntexts.UK\n",
        "import svitlo.bot.texts\nsvitlo.bot.texts.UK\n",
        "import svitlo.bot.texts as T\nT.HELP\n",
        "x = 'Обновить'\n",
        "def f(t):\n    return f'{t.X} група'\n",
        "class A:\n    '''Doc.'''\n    LABEL = 'Мова'\n",
        "def f():\n    raise ValueError('нет адреса')\n",
        "_MINUTES = 'мин'\n",  # allowlisted in bot/inputs.py only
    ],
)
def test_the_scan_catches(source: str) -> None:
    assert _scan(source) != []


@pytest.mark.parametrize(
    ("source", "path"),
    [
        ("from svitlo.bot.texts import Texts, tx\nTexts.BTN_REFRESH.variants\n", None),
        ("from svitlo.bot import texts\ntexts.tx('uk')\ntexts.Texts\n", None),
        ('"""Модуль."""\n', None),
        ("def f():\n    '''«Обновить».'''\n    return 1\n", None),
        ("X = 1\n'''Атрибут.'''\n", None),
        ("from svitlo.bot.texts import RU, UK\n", APP_FILE),
        ("from svitlo.bot import texts\ntexts.RU\n", APP_FILE),
        ("X = 'Обновить'\n", TEXTS_FILE),
        ("X = 'вулиця'\n", "svitlo/geo/normalize.py"),
        ("_MINUTES = 'мин'\n", "svitlo/bot/inputs.py"),
    ],
)
def test_the_scan_lets_through(source: str, path: str | None) -> None:
    assert _scan(source, path or "svitlo/bot/example.py") == []
