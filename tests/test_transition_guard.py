"""v6's temporary per-chat entry points are gone for good.

Tasks 2, 4 and 5 kept every commit green with entry points that acted on a chat's primary
address; they were removed. These checks keep them from coming back. Introspection is
used where a text scan could give a false positive: `services.save_address` stays, the
frozen V5 migration step reads ``$.pinned``, and `address_bank_edit` contains
``bank_edit``.
"""

import inspect
import re
from dataclasses import fields
from pathlib import Path

import pytest

from svitlo.bot import keyboards, services
from svitlo.bot.handlers import address as address_handlers
from svitlo.bot.pinned import PinnedManager
from svitlo.storage import repo as repo_module
from svitlo.storage.repo import Repo, UserSettings

ROOT = Path(__file__).resolve().parents[1]
SOURCES = sorted([*(ROOT / "src" / "svitlo").rglob("*.py"), *(ROOT / "scripts").glob("*.py")])
MARKER = "v6 " + "transition"  # concatenated, so this file does not find itself

REMOVED_REPO_METHODS = [
    "save_address",
    "users_with_settings",
    "all_users_with_address",
    "get_pinned",
    "set_pinned",
    "delete_pinned",
    "all_pinned",
    "users_by_group",
    "users_by_bank",
]

FORBIDDEN_CALLS = [
    r"\bPinnedRecord\b",
    r"\.(get|set|delete|all)_pinned\(",
    r"_?repo\.save_address\(",
    r"\.(users_with_settings|all_users_with_address|users_by_group|users_by_bank)\(",
    r"\bbank_(choice|edit)\(",  # \b leaves address_bank_* and notice_bank_* alone
    r"settings\.pinned\b",
]


def test_there_are_sources_to_scan() -> None:
    names = {path.name for path in SOURCES}
    assert {"repo.py", "pinned.py", "services.py", "dump_texts.py"} <= names


@pytest.mark.parametrize("name", REMOVED_REPO_METHODS)
def test_the_per_chat_repo_methods_are_gone(name: str) -> None:
    assert not hasattr(Repo, name)


def test_the_per_chat_pinned_record_and_the_global_pin_switch_are_gone() -> None:
    assert not hasattr(repo_module, "PinnedRecord")
    assert "pinned" not in {f.name for f in fields(UserSettings)}


def test_the_legacy_builders_and_entry_points_are_gone() -> None:
    assert not hasattr(keyboards, "bank_choice")
    assert not hasattr(keyboards, "bank_edit")
    assert not hasattr(services, "refresh")
    assert not hasattr(PinnedManager, "ensure")
    assert not hasattr(address_handlers, "_PRIMARY")


def test_the_legacy_callback_classes_stay_for_old_buttons() -> None:
    assert hasattr(keyboards, "BankPick")
    assert hasattr(keyboards, "BankEdit")


@pytest.mark.parametrize(
    ("function", "parameter"),
    [
        (PinnedManager.adopt, "address_id"),
        (Repo.get_address, "address_id"),
        (services.choose_bank, "address_id"),
        (services.save_address, "target"),
        (address_handlers.ask_address, "target"),
    ],
    ids=lambda value: value if isinstance(value, str) else value.__qualname__,
)
def test_the_targets_are_required(function: object, parameter: str) -> None:
    signature = inspect.signature(function)  # type: ignore[arg-type]
    assert signature.parameters[parameter].default is inspect.Parameter.empty


@pytest.mark.parametrize("pattern", FORBIDDEN_CALLS)
def test_no_source_uses_the_removed_api(pattern: str) -> None:
    found = [
        f"{path.relative_to(ROOT)}:{number}: {line.strip()}"
        for path in SOURCES
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if re.search(pattern, line)
    ]
    assert found == []


def test_addresses_and_users_are_never_replaced() -> None:
    pattern = re.compile(r"INSERT\s+OR\s+REPLACE\s+INTO\s+(addresses|users)\b", re.I)
    found = [path for path in SOURCES if pattern.search(path.read_text())]
    assert found == []


def test_no_transition_marker_is_left() -> None:
    files = sorted(
        [
            *(ROOT / "src").rglob("*.py"),
            *(ROOT / "scripts").glob("*.py"),
            *(ROOT / "tests").rglob("*.py"),
        ]
    )
    found = [
        f"{path.relative_to(ROOT)}:{number}"
        for path in files
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if MARKER in line
    ]
    assert found == []
