"""Address flow: free text → street → house → group → bank, then save and pin.

The confirmation is followed by the schedule message (today, then tomorrow once
published), which becomes the address's pinned message. In a chat with 2 or more
addresses it starts with the address's name (`pinned.address_tag`), and the other pins
are brought in line after it (`PinnedManager.refresh`): they gain their names, and the
primary address's pin is put back on top.

The flow is started by /start, «Обновить» without an address and the settings handlers
(«📍 Адреса», its card and the old «📍 Изменить адрес» button), always with a target.

Plain messages (prompts, errors, hints) bring the reply keyboard along, so a keyboard
from before «⚙️ Настройки» is replaced. Messages with inline buttons can't carry it, and
the schedule message must not: Telegram edits only messages without a reply keyboard,
and the pinned message is kept current by edits.

The FSM keeps the offered choices, so street and house buttons carry only ids. It also
carries the flow's target through every step: `services.NEW` (with the new address's
name) or the id of the address being changed. A flow without a target adds nothing in a
chat that has addresses (the FSM lives in memory, so a restart loses it); a chat with
none gets its first address.

Bank buttons carry the id of their address and act on it only while it is the chat's.
The legacy bank buttons, which carry no id, act on the chat's only address.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message, ReplyKeyboardMarkup

from svitlo.bot import keyboards, services
from svitlo.bot.handlers.common import callback_chat_id, edit_callback_message
from svitlo.bot.keyboards import (
    AddressBank,
    AddressBankEdit,
    BankEdit,
    BankPick,
    HousePick,
    NoticeBank,
    StreetPick,
)
from svitlo.bot.pinned import PinKind, PinnedManager, address_tag
from svitlo.bot.render import address_name_html, format_address, style_for
from svitlo.bot.services import (
    NEW,
    AddressDuplicate,
    AddressesFull,
    AddressGone,
    AddressStep,
    ChangeHandler,
    GroupNotFound,
    HouseChoices,
    HouseNotFound,
    NameTaken,
    NeedHouse,
    NeedInput,
    NoStreets,
    Resolved,
    SavedAddress,
    StreetChoices,
    StreetSuggestions,
    Target,
    Unavailable,
)
from svitlo.bot.texts import Texts
from svitlo.geo.bank import CONFIDENT, BankStatus
from svitlo.lang import Lang
from svitlo.sources.yasno import House, Street, YasnoClient
from svitlo.storage.repo import MAX_ADDRESSES, Address, Bank, Repo
from svitlo.timeutil import now_kyiv

log = logging.getLogger(__name__)

# FSM data keys
_STREETS = "streets"  # {str(street id): label} offered as buttons
_HOUSE = "house"  # the house token typed together with the street, if any
_STREET = "street"  # [id, label] of the chosen street
_HOUSES = "houses"  # {str(house id): label} offered as buttons
_TARGET = "target"  # services.NEW or the id of the address being changed
_NAME = "name"  # the new address's name (None: the default name)

type _Carried = tuple[Target, str | None]  # the flow's target and name
type _Refusal = AddressGone | AddressesFull | AddressDuplicate | NameTaken


class AddressForm(StatesGroup):
    address = State()  # waiting for a street and house number
    house = State()  # a street is chosen; waiting for the house number


def _carry(target: Target, name: str | None) -> dict[str, Any]:
    """The FSM data that keeps the flow's target and name."""
    return {_TARGET: target, _NAME: name}


def _read_target(data: Mapping[str, Any]) -> _Carried | None:
    """The target and name `_carry` stored, or None when the data carries no valid one."""
    if _TARGET not in data:
        return None
    raw, name = data[_TARGET], data.get(_NAME)
    if name is not None and not isinstance(name, str):
        return None
    if raw == NEW:
        return NEW, name
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw, name
    return None


async def _resume(state: FSMContext, repo: Repo, chat_id: int) -> _Carried | None:
    """The target the flow carries. Without one, a chat with no address adds its first
    (with the default name); a chat with addresses gets None, so nothing is added."""
    carried = _read_target(await state.get_data())
    if carried is None and not await repo.addresses_of(chat_id):
        return NEW, None
    return carried


async def flow_target(state: FSMContext) -> int | str | None:
    """The target the chat's address flow carries (`services.NEW` or an address id), or
    None when no flow is waiting; e.g. to stop a flow whose address was deleted."""
    return (await state.get_data()).get(_TARGET)


async def ask_address(
    message: Message,
    state: FSMContext,
    t: Texts,
    intro: str | None = None,
    *,
    target: Target,
    name: str | None = None,
    editing: str | None = None,
) -> None:
    """Ask for an address (after an optional intro) and wait for it.

    `target` is what the flow saves: `services.NEW` adds an address named `name` (None:
    the default name, for a first address), an id changes that address. Without an
    `intro`, a new named address is named above the prompt, and so is a changed one
    when the caller passes `editing`, its HTML-escaped name.
    """
    await state.set_state(AddressForm.address)
    await state.set_data(_carry(target, name))
    text = _ask_text(t, intro, target=target, name=name, editing=editing)
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=keyboards.main_menu(t))


# --- Messages -----------------------------------------------------------------


def _ask_text(
    t: Texts,
    intro: str | None = None,
    *,
    target: Target,
    name: str | None = None,
    editing: str | None = None,
) -> str:
    """The `ask_address` prompt: ASK_ADDRESS under the intro, if there is one."""
    if intro is None:
        if isinstance(target, int) and editing is not None:
            intro = t.ASK_ADDRESS_EDIT.format(name=editing)
        elif target == NEW and name is not None:
            intro = t.ASK_ADDRESS_NEW.format(name=address_name_html(name, t))
    return t.ASK_ADDRESS if intro is None else f"{intro}\n\n{t.ASK_ADDRESS}"


def _refusal_text(refusal: _Refusal, t: Texts) -> str:
    """Why `services.save_address` saved nothing."""
    if isinstance(refusal, AddressDuplicate):
        return t.ADDRESS_DUPLICATE.format(name=address_name_html(refusal.address.name, t))
    if isinstance(refusal, AddressGone):
        return t.ADDRESS_GONE
    if isinstance(refusal, AddressesFull):
        return t.ADDRESSES_FULL.format(count=MAX_ADDRESSES)
    # The name was taken while the flow ran: STALE_FLOW points to «📍 Адреса» to start again.
    return f"{t.NAME_TAKEN}\n{t.STALE_FLOW}"


def _confirmation(saved: SavedAddress, t: Texts) -> tuple[str, InlineKeyboardMarkup]:
    """The «Адрес сохранён» message with the bank: as detected, to confirm, or a question.

    auto/hint/override show the bank with «Изменить берег»; review/outside pre-select the
    suggested bank for a one-tap confirmation; anything else asks «Левый или правый?».
    The buttons act on this address. With 2+ addresses the text names it.
    """
    address, found = saved.address, saved.bank
    name = address_name_html(address.name, t) if saved.count > 1 else None
    if found.status in CONFIDENT and found.bank is not None:
        line = _detected_line(found.bank, found.districts, t)
        return _saved_text(address, line, t, name), keyboards.address_bank_edit(t, address.id)
    if found.status in (BankStatus.REVIEW, BankStatus.OUTSIDE) and found.suggested is not None:
        districts = ""
        if found.districts:
            names = _districts(found.districts, t)
            districts = t.BANK_SUGGESTED_DISTRICTS.format(districts=names)
        line = t.BANK_SUGGESTED.format(bank=t.BANK_NAMES[found.suggested], districts=districts)
        markup = keyboards.address_bank_choice(t, address.id, found.suggested)
        return _saved_text(address, line, t, name), markup
    markup = keyboards.address_bank_choice(t, address.id)
    return _saved_text(address, t.BANK_ASK, t, name), markup


def _saved_text(address: Address, bank_line: str, t: Texts, name: str | None = None) -> str:
    """«Адрес сохранён» with the bank line; `name` (HTML-safe) names the address."""
    street = html.escape(format_address(address))
    group = html.escape(address.group_key)
    if name is None:
        saved = t.ADDRESS_SAVED.format(address=street, group=group)
    else:
        saved = t.ADDRESS_SAVED_NAMED.format(name=name, address=street, group=group)
    return f"{saved}\n{bank_line}"


def _detected_line(bank: Bank, districts: tuple[str, ...], t: Texts) -> str:
    if not districts:
        return t.BANK_SET.format(bank=t.BANK_NAMES[bank])
    return t.BANK_DETECTED.format(districts=_districts(districts, t), bank=t.BANK_NAMES[bank])


def _districts(districts: tuple[str, ...], t: Texts) -> str:
    """District names as they are in the data (Ukrainian), in both languages."""
    template = t.DISTRICT if len(districts) == 1 else t.DISTRICTS
    return template.format(names=", ".join(districts))


def _chosen_line(bank: Bank | None, t: Texts) -> str:
    return t.BANK_UNSET if bank is None else t.BANK_SET.format(bank=t.BANK_NAMES[bank])


# --- The flow -----------------------------------------------------------------


@dataclass(slots=True)
class _Flow:
    """One chat's address flow: sends the next step and keeps the FSM in line with it.

    ``t`` and ``lang`` are the chat's language; a user the flow registers is stored with
    ``lang``. ``target`` and ``name`` are what the flow saves (`ask_address`); every
    step keeps them in the FSM.
    """

    bot: Bot
    chat_id: int
    state: FSMContext
    yasno: YasnoClient
    repo: Repo
    pinned: PinnedManager
    on_change: ChangeHandler | None
    t: Texts
    lang: Lang
    target: Target
    name: str | None = None

    async def show(self, step: AddressStep) -> None:
        match step:
            case Resolved():
                await self._save(step)
            case StreetChoices(streets=streets, house=house):
                await self._offer_streets(self.t.CHOOSE_STREET, streets, house)
            case StreetSuggestions(streets=streets, house=house, query=query):
                text = self.t.STREET_SUGGESTIONS.format(query=html.escape(query))
                await self._offer_streets(text, streets, house)
            case NeedHouse(street=street):
                await self._wait_house(street)
                await self._say(self.t.ASK_HOUSE.format(street=html.escape(street.label)))
            case HouseChoices(street=street, house=house, houses=houses):
                await self._wait_house(street, houses)
                text = self.t.CHOOSE_HOUSE.format(
                    street=html.escape(street.label), house=html.escape(house)
                )
                await self._send(text, keyboards.house_choices(houses))
            case HouseNotFound(street=street, house=house):
                await self._wait_house(street)
                text = self.t.HOUSE_NOT_FOUND.format(
                    street=html.escape(street.label), house=html.escape(house)
                )
                await self._say(text)
            case GroupNotFound(street=street, house=house):
                await self._wait_house(street)
                label = self.t.ADDRESS_LABEL.format(street=street.label, house=house.label)
                await self._say(self.t.GROUP_NOT_FOUND.format(address=html.escape(label)))
            case NoStreets():
                await self._wait(AddressForm.address)
                await self._say(self.t.STREET_NOT_FOUND)
            case NeedInput():
                await self._wait(AddressForm.address)
                await self._say(f"{self.t.ADDRESS_NOT_UNDERSTOOD} {self.t.ASK_ADDRESS}")
            case Unavailable():  # the state stays, so the user can simply try again
                await self._say(self.t.SOURCE_DOWN)

    async def _save(self, resolved: Resolved) -> None:
        """Save and confirm, then send the schedule in a message of its own and pin it.

        The schedule is separate because a bank button rebuilds the confirmation text. It
        carries no reply keyboard, so that the pinned message can be edited. A new user is
        stored with the chat's language before anything is rendered or pushed.

        With 2 or more addresses the schedule starts with the address's name, and the other
        pins follow: they gain or keep their names, and when this address is not the
        primary the primary is lifted on top (unchanged pins are left alone).
        """
        now = now_kyiv()
        saved = await services.save_address(
            self.yasno,
            self.repo,
            self.chat_id,
            resolved,
            now,
            self.on_change,
            language=self.lang,
            target=self.target,
            name=self.name,
        )
        if not isinstance(saved, SavedAddress):
            await self._refused(saved)
            return
        await self.state.clear()
        text, markup = _confirmation(saved, self.t)
        await self._send(text, markup)
        style = style_for(await self.repo.get_user_settings(self.chat_id))
        label = format_address(saved.address)
        tag = address_tag(saved.address, saved.count, style.lang)
        schedule = await self._send(saved.days.message(None, label, now, style=style, tag=tag))
        await self.pinned.adopt(
            self.chat_id,
            schedule.message_id,
            None,
            PinKind.ADDRESS,
            now,
            shown=saved.days,
            lang=style.lang,
            address_id=saved.address.id,
        )
        if saved.count > 1:
            try:
                await self.pinned.refresh(self.chat_id, now)
            except TelegramAPIError as exc:
                # The background refresh catches up the edits; the next notice or
                # «Обновить» lifts the primary.
                log.warning("Pins of chat %s not updated after a save: %s", self.chat_id, exc)

    async def _refused(self, refusal: _Refusal) -> None:
        """Nothing was saved. Only a building saved already keeps the flow waiting, for
        another building with the same target."""
        if isinstance(refusal, AddressDuplicate):
            await self._wait(AddressForm.address)
        else:
            await self.state.clear()
        await self._say(_refusal_text(refusal, self.t))

    async def _offer_streets(
        self, text: str, streets: tuple[Street, ...], house: str | None
    ) -> None:
        offered = {str(s.id): s.label for s in streets}
        await self._wait(AddressForm.address, {_STREETS: offered, _HOUSE: house})
        await self._send(text, keyboards.street_choices(streets))

    async def _wait(self, state: State, data: dict[str, Any] | None = None) -> None:
        await self.state.set_state(state)
        await self.state.set_data({**(data or {}), **_carry(self.target, self.name)})

    async def _wait_house(self, street: Street, houses: Iterable[House] = ()) -> None:
        offered = {str(h.id): h.label for h in houses}
        await self._wait(AddressForm.house, {_STREET: [street.id, street.label], _HOUSES: offered})

    async def _say(self, text: str) -> None:
        """Send a plain message, with the reply keyboard."""
        await self._send(text, keyboards.main_menu(self.t))

    async def _send(
        self, text: str, markup: InlineKeyboardMarkup | ReplyKeyboardMarkup | None = None
    ) -> Message:
        return await self.bot.send_message(
            self.chat_id, text, parse_mode=ParseMode.HTML, reply_markup=markup
        )


# --- Handlers -----------------------------------------------------------------


async def on_address_text(
    message: Message,
    state: FSMContext,
    bot: Bot,
    repo: Repo,
    yasno: YasnoClient,
    pinned: PinnedManager,
    t: Texts,
    lang: Lang,
    on_schedule_change: ChangeHandler | None = None,
) -> None:
    carried = await _resume(state, repo, message.chat.id)
    if carried is None:
        await _stale_flow(message, state, t)
        return
    flow = _Flow(
        bot=bot,
        chat_id=message.chat.id,
        state=state,
        yasno=yasno,
        repo=repo,
        pinned=pinned,
        on_change=on_schedule_change,
        t=t,
        lang=lang,
        target=carried[0],
        name=carried[1],
    )
    await flow.show(await services.search_address(yasno, message.text or ""))


async def on_house_text(
    message: Message,
    state: FSMContext,
    bot: Bot,
    repo: Repo,
    yasno: YasnoClient,
    pinned: PinnedManager,
    t: Texts,
    lang: Lang,
    on_schedule_change: ChangeHandler | None = None,
) -> None:
    """A house number for the chosen street; any other text starts a new search."""
    carried = await _resume(state, repo, message.chat.id)
    if carried is None:
        await _stale_flow(message, state, t)
        return
    street = (await state.get_data()).get(_STREET)
    house = services.parse_house(message.text or "")
    flow = _Flow(
        bot=bot,
        chat_id=message.chat.id,
        state=state,
        yasno=yasno,
        repo=repo,
        pinned=pinned,
        on_change=on_schedule_change,
        t=t,
        lang=lang,
        target=carried[0],
        name=carried[1],
    )
    if street is None or house is None:
        await flow.show(await services.search_address(yasno, message.text or ""))
        return
    await flow.show(await services.find_house(yasno, Street(*street), house))


async def on_other_text(
    message: Message,
    state: FSMContext,
    bot: Bot,
    repo: Repo,
    yasno: YasnoClient,
    pinned: PinnedManager,
    t: Texts,
    lang: Lang,
    on_schedule_change: ChangeHandler | None = None,
) -> None:
    """Text outside the flow: an address from a chat that has none yet, otherwise a hint.

    The FSM lives in memory, so a restart between /start and the address lands here; it
    is saved as the chat's first address, with the default name.
    """
    if await repo.addresses_of(message.chat.id):
        await message.answer(
            t.OTHER_TEXT, parse_mode=ParseMode.HTML, reply_markup=keyboards.main_menu(t)
        )
        return
    await on_address_text(message, state, bot, repo, yasno, pinned, t, lang, on_schedule_change)


async def on_street_pick(
    callback: CallbackQuery,
    callback_data: StreetPick,
    state: FSMContext,
    bot: Bot,
    repo: Repo,
    yasno: YasnoClient,
    pinned: PinnedManager,
    t: Texts,
    lang: Lang,
    on_schedule_change: ChangeHandler | None = None,
) -> None:
    data = await state.get_data()
    label = data.get(_STREETS, {}).get(str(callback_data.id))
    if label is None:
        await _stale(callback, state, repo, t)
        return
    chat_id = callback_chat_id(callback)
    carried = await _resume(state, repo, chat_id)
    if carried is None:
        await _stale_list(callback, state, t)
        return
    await callback.answer()
    await edit_callback_message(callback, None, t.STREET_CHOSEN.format(street=html.escape(label)))
    flow = _Flow(
        bot=bot,
        chat_id=chat_id,
        state=state,
        yasno=yasno,
        repo=repo,
        pinned=pinned,
        on_change=on_schedule_change,
        t=t,
        lang=lang,
        target=carried[0],
        name=carried[1],
    )
    street = Street(callback_data.id, label)
    await flow.show(await services.find_house(yasno, street, data.get(_HOUSE)))


async def on_house_pick(
    callback: CallbackQuery,
    callback_data: HousePick,
    state: FSMContext,
    bot: Bot,
    repo: Repo,
    yasno: YasnoClient,
    pinned: PinnedManager,
    t: Texts,
    lang: Lang,
    on_schedule_change: ChangeHandler | None = None,
) -> None:
    data = await state.get_data()
    street = data.get(_STREET)
    label = data.get(_HOUSES, {}).get(str(callback_data.id))
    if street is None or label is None:
        await _stale(callback, state, repo, t)
        return
    chat_id = callback_chat_id(callback)
    carried = await _resume(state, repo, chat_id)
    if carried is None:
        await _stale_list(callback, state, t)
        return
    await callback.answer()
    await edit_callback_message(callback, None, t.HOUSE_CHOSEN.format(house=html.escape(label)))
    flow = _Flow(
        bot=bot,
        chat_id=chat_id,
        state=state,
        yasno=yasno,
        repo=repo,
        pinned=pinned,
        on_change=on_schedule_change,
        t=t,
        lang=lang,
        target=carried[0],
        name=carried[1],
    )
    house = House(callback_data.id, label)
    await flow.show(await services.pick_house(yasno, Street(*street), house))


async def on_address_bank(
    callback: CallbackQuery, callback_data: AddressBank, repo: Repo, t: Texts
) -> None:
    """A bank button under the confirmation of one address."""
    bank: Bank | None = None if callback_data.bank == "unknown" else callback_data.bank
    chat_id = callback_chat_id(callback)
    address = await services.choose_bank(repo, chat_id, bank, address_id=callback_data.a)
    if address is None:
        await callback.answer(t.ADDRESS_GONE, show_alert=True)
        return
    await _bank_chosen(callback, repo, address, bank, t)


async def on_address_bank_edit(
    callback: CallbackQuery, callback_data: AddressBankEdit, repo: Repo, t: Texts
) -> None:
    if await repo.get_address(callback_chat_id(callback), callback_data.a) is None:
        await callback.answer(t.ADDRESS_GONE, show_alert=True)
        return
    await callback.answer()
    await edit_callback_message(callback, keyboards.address_bank_choice(t, callback_data.a))


async def on_notice_bank(
    callback: CallbackQuery, callback_data: NoticeBank, repo: Repo, t: Texts
) -> None:
    """A bank button under an emergency notice: the notice keeps its text, the buttons go."""
    bank: Bank | None = None if callback_data.bank == "unknown" else callback_data.bank
    chat_id = callback_chat_id(callback)
    if await services.choose_bank(repo, chat_id, bank, address_id=callback_data.a) is None:
        await callback.answer(t.ADDRESS_GONE, show_alert=True)
        return
    await callback.answer(t.BANK_SAVED)
    await edit_callback_message(callback, None)


async def on_bank_pick(
    callback: CallbackQuery, callback_data: BankPick, repo: Repo, t: Texts
) -> None:
    """A legacy bank button (no address id): it acts on the chat's only address."""
    only = await _only_address(callback, repo, t)
    if only is None:
        return
    bank: Bank | None = None if callback_data.bank == "unknown" else callback_data.bank
    address = await services.choose_bank(repo, only.chat_id, bank, address_id=only.id)
    if address is None:
        await callback.answer(t.ADDRESS_GONE, show_alert=True)
        return
    await _bank_chosen(callback, repo, address, bank, t)


async def on_bank_edit(callback: CallbackQuery, repo: Repo, t: Texts) -> None:
    """The legacy «Изменить берег» (no address id): the chat's only address."""
    only = await _only_address(callback, repo, t)
    if only is None:
        return
    await callback.answer()
    await edit_callback_message(callback, keyboards.address_bank_choice(t, only.id))


async def _only_address(callback: CallbackQuery, repo: Repo, t: Texts) -> Address | None:
    """The chat's address when it has exactly one; otherwise an alert and None."""
    addresses = await repo.addresses_of(callback_chat_id(callback))
    if len(addresses) == 1:
        return addresses[0]
    alert = t.ADDRESS_NEEDED if not addresses else t.CHOOSE_ADDRESS_FIRST
    await callback.answer(alert, show_alert=True)
    return None


async def _bank_chosen(
    callback: CallbackQuery, repo: Repo, address: Address, bank: Bank | None, t: Texts
) -> None:
    """The confirmation rebuilt with the chosen bank, naming the address with 2+."""
    several = len(await repo.addresses_of(address.chat_id)) > 1
    name = address_name_html(address.name, t) if several else None
    await callback.answer(t.BANK_SAVED)
    await edit_callback_message(
        callback,
        keyboards.address_bank_edit(t, address.id),
        _saved_text(address, _chosen_line(bank, t), t, name),
    )


async def _stale(callback: CallbackQuery, state: FSMContext, repo: Repo, t: Texts) -> None:
    """A button from an old list (or from before a restart): type the address again.

    The flow keeps its target. Without one, a chat that has addresses starts nothing.
    """
    carried = _read_target(await state.get_data())
    if carried is None:
        if await repo.addresses_of(callback_chat_id(callback)):
            await _stale_list(callback, state, t)
            return
        carried = (NEW, None)
    await state.set_state(AddressForm.address)
    await state.set_data(_carry(*carried))
    await callback.answer(t.STALE_CHOICE, show_alert=True)


async def _stale_list(callback: CallbackQuery, state: FSMContext, t: Texts) -> None:
    await state.clear()
    await callback.answer(t.STALE_LIST, show_alert=True)


async def _stale_flow(message: Message, state: FSMContext, t: Texts) -> None:
    """Text for a flow that carries no target, in a chat with addresses: nothing is added."""
    await state.clear()
    await message.answer(
        t.STALE_FLOW, parse_mode=ParseMode.HTML, reply_markup=keyboards.main_menu(t)
    )


def make_router() -> Router:
    """The address flow's typed text and buttons, and the bank buttons.

    /address and the «📍» reply buttons belong to the settings router, which goes first:
    the catch-all for text outside the flow would take them for a street.
    """
    router = Router(name="address")
    router.message.register(on_house_text, StateFilter(AddressForm.house), F.text)
    router.message.register(on_address_text, StateFilter(AddressForm.address), F.text)
    router.message.register(on_other_text, StateFilter(None), F.text)
    router.callback_query.register(on_street_pick, StreetPick.filter())
    router.callback_query.register(on_house_pick, HousePick.filter())
    router.callback_query.register(on_address_bank, AddressBank.filter())
    router.callback_query.register(on_address_bank_edit, AddressBankEdit.filter())
    router.callback_query.register(on_notice_bank, NoticeBank.filter())
    router.callback_query.register(on_bank_pick, BankPick.filter())
    router.callback_query.register(on_bank_edit, BankEdit.filter())
    return router
