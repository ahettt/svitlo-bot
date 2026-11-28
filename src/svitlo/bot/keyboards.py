"""The persistent reply keyboard («🔄 Обновить» / «📍 Адреса», then «💡 Есть ли свет?» /
«⚙️ Настройки») and the address flow's inline keyboards, with the callback data of their
buttons. The settings menu draws its own (`svitlo.bot.menu`).

The bank buttons of one address (under its confirmation, or under an emergency notice
about it) carry that address's id, never its name; the handlers check that it is still
the chat's own. Buttons from before v6 carry no id (`BankPick`, `BankEdit`); no
message gets them any more, but old messages keep them, so their handlers stay.
"""

from collections.abc import Callable, Iterable
from typing import Literal

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from pydantic import PositiveInt

from svitlo.bot.texts import Texts
from svitlo.sources.yasno import House, Street
from svitlo.storage.repo import Bank

HOUSES_PER_ROW = 4

BankChoice = Literal["left", "right", "unknown"]  # «Не знаю» is "unknown" and stores NULL


class StreetPick(CallbackData, prefix="street"):
    id: int


class HousePick(CallbackData, prefix="house"):
    id: int


class BankPick(CallbackData, prefix="bank"):
    """A bank button from before v6, with no address id (old messages only)."""

    bank: BankChoice


class BankEdit(CallbackData, prefix="bank_edit"):
    """«Изменить берег» from before v6, with no address id (old messages only)."""


class AddressBank(CallbackData, prefix="ab"):
    """A bank button of one address, under the confirmation after saving it."""

    a: PositiveInt
    bank: BankChoice


class AddressBankEdit(CallbackData, prefix="abe"):
    """The change-bank button under the confirmation of one address."""

    a: PositiveInt


class NoticeBank(CallbackData, prefix="nb"):
    """A bank button under an emergency notice about an address whose bank is unknown."""

    a: PositiveInt
    bank: BankChoice


def main_menu(t: Texts) -> ReplyKeyboardMarkup:
    """The persistent keyboard: «🔄 Обновить» / «📍 Адреса», then «💡 Есть ли свет?» /
    «⚙️ Настройки».

    Every plain reply brings it, so a changed keyboard reaches each user with the next
    one. Older keyboards stay on clients until then: with «📍 Изменить адрес» from before
    v6 (`Texts.BTN_CHANGE_ADDRESS`), which the settings handlers still take, and with
    «📊 Статистика» from v7 (`Texts.BTN_STATS`), which opens the light check.
    """
    rows = [
        [KeyboardButton(text=t.BTN_REFRESH), KeyboardButton(text=t.BTN_ADDRESSES)],
        [KeyboardButton(text=t.BTN_LIGHT), KeyboardButton(text=t.BTN_SETTINGS)],
    ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


def street_choices(streets: Iterable[Street]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for street in streets:
        builder.button(text=street.label, callback_data=StreetPick(id=street.id))
    builder.adjust(1)
    return builder.as_markup()


def house_choices(houses: Iterable[House]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for house in houses:
        builder.button(text=house.label, callback_data=HousePick(id=house.id))
    builder.adjust(HOUSES_PER_ROW)
    return builder.as_markup()


def address_bank_choice(
    t: Texts, address_id: int, suggested: Bank | None = None
) -> InlineKeyboardMarkup:
    """The bank buttons (`_bank_buttons`) of one address."""
    return _bank_buttons(t, suggested, lambda bank: AddressBank(a=address_id, bank=bank))


def address_bank_edit(t: Texts, address_id: int) -> InlineKeyboardMarkup:
    """«Изменить берег» for one address."""
    builder = InlineKeyboardBuilder()
    builder.button(text=t.BTN_BANK_CHANGE, callback_data=AddressBankEdit(a=address_id))
    return builder.as_markup()


def notice_bank_choice(t: Texts, address_id: int) -> InlineKeyboardMarkup:
    """The bank buttons in one row under an emergency notice about one address."""
    return _bank_buttons(t, None, lambda bank: NoticeBank(a=address_id, bank=bank))


def _bank_buttons(
    t: Texts, suggested: Bank | None, pick: Callable[[BankChoice], CallbackData]
) -> InlineKeyboardMarkup:
    """«Левый» / «Правый» / «Не знаю» in one row, each with the callback data `pick` gives.

    A suggested bank becomes a one-tap «✅ Да, …» on its own first row.
    """
    builder = InlineKeyboardBuilder()
    if suggested is not None:
        yes = t.BTN_BANK_YES.format(bank=t.BANK_NAMES[suggested])
        builder.button(text=yes, callback_data=pick(suggested))
    for bank in ("left", "right"):
        if bank != suggested:
            builder.button(text=t.BTN_BANK[bank], callback_data=pick(bank))
    builder.button(text=t.BTN_BANK_UNKNOWN, callback_data=pick("unknown"))
    if suggested is None:
        builder.adjust(3)
    else:
        builder.adjust(1, 2)
    return builder.as_markup()
