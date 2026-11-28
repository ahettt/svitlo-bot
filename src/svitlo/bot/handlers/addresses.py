"""The operations of the 📍 Адреса screens that the settings menu runs (`run_op`), and the
typed name it waits for (`name_input`).

The menu itself is pure (`svitlo.bot.menu`): a tap on an address button only names the
operation and the address id it carried (`menu.AddressOp`). Here the id is checked
against the chat's own addresses first, and every write is scoped by both the chat and
the id, so a forged, stale or other chat's id changes nothing and gets «Этого адреса уже
нет» with the list.

Decided 2026-10-18: the first address gets the default name without a prompt,
later ones are named first; a chat keeps up to `MAX_ADDRESSES`; «Сделать основным»
moves an address first and lifts its pin on top; switching notifications off keeps the
pin updating; the pin switch is per address; deleting only unpins the address's message
(the last address may go too).

`handlers.settings` imports this module, so it must not import that one.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from svitlo.bot import inputs, menu, services
from svitlo.bot.handlers.address import ask_address, flow_target
from svitlo.bot.inputs import InputError
from svitlo.bot.menu import AddressOp, AddrOp, Problem, Screen
from svitlo.bot.pinned import PinnedManager
from svitlo.bot.render import address_name_html
from svitlo.bot.services import NEW, AddressGone, NameTaken
from svitlo.bot.texts import Texts
from svitlo.storage.repo import MAX_ADDRESSES, Address, Bank, Repo

log = logging.getLogger(__name__)

_BANKS: dict[str, Bank] = {"left": "left", "right": "right"}  # "unknown" clears the bank


@dataclass(frozen=True, slots=True)
class OpResult:
    """What the menu shows after an address operation.

    ``screen`` None: the menu message stays as it is (a prompt went out as a new
    message). ``toast`` answers the tap, as an alert when ``alert``. ``follow`` is pin
    work that the handler runs after the redraw, even when the redraw fails.
    """

    screen: Screen | None
    param: str = ""
    toast: str | None = None
    alert: bool = False
    follow: Callable[[], Awaitable[object]] | None = None


async def run_op(
    op: AddressOp,
    message: Message,
    state: FSMContext,
    repo: Repo,
    pinned: PinnedManager,
    addresses: Sequence[Address],
    t: Texts,
    now: datetime,
) -> OpResult:
    """Run `op` for the chat of `message`, whose addresses are `addresses` (the primary
    first), and say what to show next.

    An id the chat does not have, or a write that finds the address gone meanwhile,
    changes nothing and shows the list with an ADDRESS_GONE alert.
    """
    chat_id = message.chat.id
    gone = OpResult(Screen.ALIST, toast=t.ADDRESS_GONE, alert=True)
    if op.kind is AddrOp.ADD:
        if not addresses:  # a first address: the default name, without asking
            await ask_address(message, state, t, target=NEW)
            return OpResult(None)
        if len(addresses) >= MAX_ADDRESSES:
            full = t.ADDRESSES_FULL.format(count=MAX_ADDRESSES)
            return OpResult(Screen.ALIST, toast=full, alert=True)
        return OpResult(Screen.ANAME, menu.NEW_ADDRESS)  # the handler waits for its name
    address = next((a for a in addresses if a.id == op.address_id), None)
    if address is None:
        return gone
    param = str(address.id)
    saved = OpResult(Screen.ACARD, param, toast=t.SETTINGS_SAVED)
    match op.kind:
        case AddrOp.EDIT:  # the prompt names the address only when there are several
            editing = address_name_html(address.name, t) if len(addresses) > 1 else None
            await ask_address(message, state, t, target=address.id, editing=editing)
            return OpResult(None)
        case AddrOp.PRIMARY:
            done = OpResult(Screen.ACARD, param, toast=t.ADDRESS_PRIMARY_SET)
            if address.id == addresses[0].id:
                return done
            if not await repo.make_primary(chat_id, address.id):
                # A double tap may have made it primary already; otherwise it is gone.
                current = await repo.addresses_of(chat_id)
                return done if current and current[0].id == address.id else gone
            log.info("Chat %s made address %s its primary", chat_id, address.id)
            return OpResult(
                Screen.ACARD,
                param,
                toast=t.ADDRESS_PRIMARY_SET,
                follow=lambda: pinned.lift(chat_id, now),
            )
        case AddrOp.NOTIFY:  # the pin keeps updating either way
            if not await repo.set_address_notify(chat_id, address.id, op.value == "1"):
                return gone
            return saved
        case AddrOp.PIN:
            on = op.value == "1"
            if not await repo.set_address_pin(chat_id, address.id, on):
                return gone

            async def follow() -> None:
                if not on:
                    await pinned.disable(chat_id, address.id)
                    return
                await pinned.refresh(chat_id, now, address_id=address.id)
                await pinned.lift(chat_id, now)  # a secondary's new pin must not top the primary

            return OpResult(Screen.ACARD, param, toast=t.SETTINGS_SAVED, follow=follow)
        case AddrOp.BANK:
            bank = _BANKS.get(op.value or "")
            if await services.choose_bank(repo, chat_id, bank, address_id=address.id) is None:
                return gone
            return OpResult(Screen.ACARD, param, toast=t.BANK_SAVED)
        case AddrOp.DELETE:
            if not await pinned.remove_address(chat_id, address.id, now):
                return gone
            if await flow_target(state) == address.id:  # an address flow aimed at it is over
                await state.clear()
            return OpResult(Screen.ALIST, toast=t.ADDRESS_DELETED)
    return gone


# --- A typed name ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Refused:
    """The name is refused (`inputs.parse_name`, or Problem.TAKEN); the wait goes on."""

    problem: InputError | Problem


@dataclass(frozen=True, slots=True)
class StartNew:
    """A free name for a new address: the address flow comes next."""

    name: str


@dataclass(frozen=True, slots=True)
class Saved:
    """The address is renamed."""

    address_id: int


@dataclass(frozen=True, slots=True)
class Full:
    """The chat has MAX_ADDRESSES addresses meanwhile: no new one."""


@dataclass(frozen=True, slots=True)
class Gone:
    """The address to rename is not the chat's any more (or the target is malformed)."""


type NameOutcome = Refused | StartNew | Saved | Full | Gone


async def name_input(
    text: str, target: str, chat_id: int, repo: Repo, addresses: Sequence[Address]
) -> NameOutcome:
    """What a name typed for `target` (`menu.NEW_ADDRESS`, or an address id) does.

    Decided 2026-10-18: up to 24 characters, stored as typed, and no two addresses
    of a chat read the same (case aside), the default name counting in both languages
    (`services.name_owner`). `addresses` are the chat's. A rename checks the other names
    and writes under the chat's address lock, so two renames at once cannot both take
    one name.
    """
    name = inputs.parse_name(text)
    if isinstance(name, InputError):
        return Refused(name)
    if target == menu.NEW_ADDRESS:
        if len(addresses) >= MAX_ADDRESSES:
            return Full()
        if services.name_owner(addresses, name) is not None:
            return Refused(Problem.TAKEN)
        return StartNew(name)
    address_id = menu.address_id(target)
    if address_id is None:
        return Gone()
    async with repo.address_lock(chat_id):
        renamed = await services.rename_address(repo, chat_id, address_id, name)
    if isinstance(renamed, NameTaken):
        return Refused(Problem.TAKEN)
    if isinstance(renamed, AddressGone):
        return Gone()
    log.info("Chat %s renamed address %s", chat_id, address_id)
    return Saved(address_id)
