"""The persistent reply keyboard, and the address flow's bank keyboards and their callback
data.

The builders bind each bank button to one address by its id (never its name). The
callback classes from before v6 (`BankPick`, `BankEdit`) stay for old messages.
"""

import pytest
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup

from svitlo.bot.keyboards import (
    AddressBank,
    AddressBankEdit,
    BankEdit,
    BankPick,
    NoticeBank,
    address_bank_choice,
    address_bank_edit,
    main_menu,
    notice_bank_choice,
)
from svitlo.bot.texts import RU, UK, Texts
from svitlo.storage.repo import Bank

CATALOGS = pytest.mark.parametrize("t", [UK, RU], ids=["uk", "ru"])
MAX_CALLBACK_BYTES = 64  # Telegram's limit for callback_data
LARGEST_ID = 999_999_999  # nine digits, the largest id the callbacks are sized for


@CATALOGS
def test_the_reply_keyboard_has_the_light_check_and_the_settings_in_its_second_row(
    t: Texts,
) -> None:
    markup = main_menu(t)

    rows = [[button.text for button in row] for row in markup.keyboard]
    assert rows == [[t.BTN_REFRESH, t.BTN_ADDRESSES], [t.BTN_LIGHT, t.BTN_SETTINGS]]
    assert t.BTN_STATS not in {text for row in rows for text in row}  # no «📊» any more
    assert (markup.is_persistent, markup.resize_keyboard) == (True, True)


def texts(markup: InlineKeyboardMarkup) -> list[list[str]]:
    return [[button.text for button in row] for row in markup.inline_keyboard]


def data(markup: InlineKeyboardMarkup) -> list[list[str]]:
    return [[str(button.callback_data) for button in row] for row in markup.inline_keyboard]


@CATALOGS
@pytest.mark.parametrize(
    ("suggested", "layout"),
    [
        # Literal pins of the layout: the regression net for `_bank_buttons`.
        (None, [["left", "right", "unknown"]]),
        ("left", [["yes:left"], ["right", "unknown"]]),
        ("right", [["yes:right"], ["left", "unknown"]]),
    ],
)
def test_address_bank_buttons(t: Texts, suggested: Bank | None, layout: list[list[str]]) -> None:
    def label(cell: str) -> str:
        if cell.startswith("yes:"):
            return t.BTN_BANK_YES.format(bank=t.BANK_NAMES[cell.removeprefix("yes:")])
        return t.BTN_BANK_UNKNOWN if cell == "unknown" else t.BTN_BANK[cell]

    markup = address_bank_choice(t, 7, suggested)
    assert texts(markup) == [[label(cell) for cell in row] for row in layout]
    assert data(markup) == [[f"ab:7:{cell.removeprefix('yes:')}" for cell in row] for row in layout]


@CATALOGS
def test_address_bank_edit_is_one_change_button(t: Texts) -> None:
    markup = address_bank_edit(t, 7)
    assert texts(markup) == [[t.BTN_BANK_CHANGE]]
    assert data(markup) == [["abe:7"]] == [[AddressBankEdit(a=7).pack()]]


@CATALOGS
def test_notice_bank_buttons_are_one_row(t: Texts) -> None:
    markup = notice_bank_choice(t, 7)
    assert texts(markup) == [[t.BTN_BANK["left"], t.BTN_BANK["right"], t.BTN_BANK_UNKNOWN]]
    assert data(markup) == [
        [NoticeBank(a=7, bank=bank).pack() for bank in ("left", "right", "unknown")]
    ]


@pytest.mark.parametrize(
    "callback",
    [
        AddressBank(a=LARGEST_ID, bank="unknown"),
        AddressBankEdit(a=LARGEST_ID),
        NoticeBank(a=LARGEST_ID, bank="unknown"),
    ],
    ids=lambda callback: type(callback).__name__,
)
def test_new_callbacks_fit_and_round_trip(callback: CallbackData) -> None:
    packed = callback.pack()
    assert len(packed.encode()) <= MAX_CALLBACK_BYTES
    assert type(callback).unpack(packed) == callback


CLASSES: list[type[CallbackData]] = [BankPick, BankEdit, AddressBank, AddressBankEdit, NoticeBank]
OWN_DATA = ["bank:left", "bank_edit", "ab:7:left", "abe:7", "nb:7:left"]


@pytest.mark.parametrize(("packed", "own"), list(zip(OWN_DATA, CLASSES, strict=True)), ids=OWN_DATA)
def test_only_its_own_class_unpacks_a_callback(packed: str, own: type[CallbackData]) -> None:
    assert own.unpack(packed).pack() == packed
    for other in CLASSES:
        if other is not own:
            with pytest.raises((TypeError, ValueError)):
                other.unpack(packed)


@pytest.mark.parametrize(
    ("packed", "kind"),
    [
        ("ab:0:left", AddressBank),
        ("ab:-1:left", AddressBank),
        ("ab:x:left", AddressBank),
        ("ab:7:middle", AddressBank),
        ("nb:7:", NoticeBank),
        ("abe:", AddressBankEdit),
    ],
)
def test_forged_callbacks_are_refused(packed: str, kind: type[CallbackData]) -> None:
    with pytest.raises((TypeError, ValueError)):
        kind.unpack(packed)


def test_an_address_id_must_be_positive() -> None:
    with pytest.raises(ValueError):
        AddressBank(a=0, bank="left")
    with pytest.raises(ValueError):
        address_bank_edit(UK, 0)
