"""«⚙️ Настройки»: the settings menu (`svitlo.bot.menu`) in one message, edited in place,
with its 📍 Адреса screens.

/settings, the reply button and words such as «настройки» open it in any FSM state, so
they also work in the middle of the address flow; /language and the words «мова»,
«язык» and «language» open its language screen, and /address and the «📍 Адреса»
reply button its address list, the same way. Old keyboards still send «📍 Изменить
адрес», which changes the only address, or opens the list when there are several.
Buttons carry everything they need; only a typed value (or an address's name) waits, in
the `SettingsInput` state, whose router goes after the address router so that commands
and reply buttons still come first. Opening the menu or tapping any of its buttons stops
waiting for a typed value. Settings are written through `Repo.modify_user_settings`, and
the pinned messages follow a change of their look at once. A language switch also sends
one new message in the new language, which brings the reply keyboard in that language.

An address button names an operation that `handlers.addresses.run_op` runs on the chat's
own address; a screen of an address the chat does not have shows the list with «Этого
адреса уже нет». Buttons of the one-address settings of v3 are mapped onto the
address screens first (`menu.upgrade`).
"""

import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import replace

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from svitlo.bot import keyboards, menu
from svitlo.bot.handlers.address import ask_address
from svitlo.bot.handlers.addresses import (
    Full,
    Gone,
    Refused,
    Saved,
    StartNew,
    name_input,
    run_op,
)
from svitlo.bot.handlers.common import Words, callback_chat_id, edit_callback_message
from svitlo.bot.menu import Act, Applied, Context, Input, Menu, Screen, Upgraded
from svitlo.bot.pinned import PinnedManager
from svitlo.bot.prefs import lang_of
from svitlo.bot.render import style_for
from svitlo.bot.services import NEW
from svitlo.bot.texts import Texts, tx
from svitlo.lang import Lang
from svitlo.storage.repo import MAX_ADDRESSES, Repo, UserSettings
from svitlo.timeutil import now_kyiv

log = logging.getLogger(__name__)

LEGACY_PREFIXES = ("remind:", "quiet:")
"""Callback data of the one-screen settings that came before the menu."""

# FSM data keys of SettingsInput.value; exactly one is set.
_INPUT = "input"  # the menu.Input the typed value is for
_NAME_TARGET = "name_target"  # the address to name: menu.NEW_ADDRESS or an address id


class SettingsInput(StatesGroup):
    value = State()  # waiting for a typed value; the FSM data says what for


class _Refused(Exception):
    """Raised inside a settings change so that nothing is stored."""


async def on_settings(message: Message, state: FSMContext, repo: Repo, lang: Lang) -> None:
    """Open the main screen in a new message; a pending typed value is dropped."""
    await _open(message, state, repo, Screen.MAIN, lang=lang)


async def on_language(message: Message, state: FSMContext, repo: Repo, lang: Lang) -> None:
    """/language and the language words: the language screen in a new message.

    A pending typed value is dropped; the address flow keeps waiting for its address.
    """
    await _open(message, state, repo, Screen.LANGUAGE, lang=lang)


async def on_addresses(message: Message, state: FSMContext, repo: Repo, lang: Lang) -> None:
    """/address and «📍 Адреса»: the address list in a new message.

    A pending typed value (a name included) is dropped; the address flow keeps waiting.
    """
    await _open(message, state, repo, Screen.ALIST, lang=lang)


async def on_legacy_change_address(
    message: Message, state: FSMContext, repo: Repo, t: Texts, lang: Lang
) -> None:
    """«📍 Изменить адрес» from a keyboard of before v6: a first address (the default
    name), a new one for the only address (the prompt as before), or the list."""
    addresses = await repo.addresses_of(message.chat.id)
    if not addresses:
        await ask_address(message, state, t, target=NEW)
    elif len(addresses) == 1:
        await ask_address(message, state, t, target=addresses[0].id)
    else:
        await _open(message, state, repo, Screen.ALIST, lang=lang)


async def _open(
    message: Message, state: FSMContext, repo: Repo, screen: Screen, *, lang: Lang
) -> None:
    await _stop_waiting(state)
    text, markup = menu.render(screen, await _context(repo, message.chat.id, lang=lang))
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def on_menu(
    callback: CallbackQuery,
    callback_data: Menu,
    state: FSMContext,
    repo: Repo,
    pinned: PinnedManager,
    t: Texts,
    lang: Lang,
) -> None:
    """A menu button: store what it changes or run its address operation, then show the
    next screen in its place.

    Anything the menu never offers is refused with an alert, and nothing is stored. The
    toast and the screen come in the language of the stored settings, so a language
    switch answers in the new language; it then sends a new message with the reply
    keyboard in that language (only a new message can replace it, and it is never a
    pinned one: Telegram could not edit that), and the pinned messages are redrawn in it.
    A screen of an address the chat does not have (deleted, another chat's) shows the
    list with an ADDRESS_GONE alert.
    """
    message = callback.message
    if not isinstance(message, Message):
        await callback.answer(t.MENU_UNAVAILABLE, show_alert=True)
        return
    chat_id = message.chat.id
    upgraded = await _upgrade(repo, chat_id, callback_data, lang=lang)
    if upgraded is not None:
        if upgraded.data is None:  # e.g. a bank before any address: nothing to store
            await callback.answer(upgraded.toast, show_alert=upgraded.alert)
            return
        callback_data = upgraded.data
    outcome = await _tap(repo, chat_id, callback_data, lang=lang)
    if outcome is None:
        await callback.answer(t.SETTINGS_INVALID, show_alert=True)
        return
    old, applied = outcome
    screen, param, toast, alert = applied.screen, applied.param, applied.toast, applied.alert
    if upgraded is not None and upgraded.toast is not None:
        toast, alert = upgraded.toast, upgraded.alert
    follow: Callable[[], Awaitable[object]] | None = None
    try:
        await _stop_waiting(state)
        if applied.address is not None:
            addresses = await repo.addresses_of(chat_id)
            result = await run_op(
                applied.address, message, state, repo, pinned, addresses, t, now_kyiv()
            )
            follow = result.follow
            if result.screen is None:  # the menu stays; a prompt came as a new message
                await callback.answer(result.toast, show_alert=result.alert)
                return
            screen, param, toast, alert = result.screen, result.param, result.toast, result.alert
        ctx = await _context(repo, chat_id, applied.settings, param, lang=lang)
        if menu.missing_address(screen, ctx):
            screen, ctx = Screen.ALIST, replace(ctx, param="")
            toast, alert = t.ADDRESS_GONE, True
        await callback.answer(toast, show_alert=alert)
        if screen is Screen.INPUT:
            await state.set_state(SettingsInput.value)
            await state.set_data({_INPUT: ctx.param})
        elif screen is Screen.ANAME:
            await state.set_state(SettingsInput.value)
            await state.set_data({_NAME_TARGET: ctx.param})
        text, markup = menu.render(screen, ctx)
        await edit_callback_message(callback, markup, text)
        new_lang = lang_of(applied.settings)
        if new_lang != lang_of(old):  # a switch: the injected `t` is the old language
            new_t = tx(new_lang)
            await message.answer(
                new_t.LANGUAGE_CHANGED,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboards.main_menu(new_t),
            )
    finally:  # the change is stored: the pinned messages follow it even if a reply failed
        if follow is not None:
            try:
                await follow()
            except TelegramAPIError as exc:
                log.warning("Pins of chat %s not updated after an address change: %s", chat_id, exc)
        await _follow_pin(pinned, chat_id, old, applied.settings)


async def _upgrade(repo: Repo, chat_id: int, data: Menu, *, lang: Lang) -> Upgraded | None:
    """`menu.upgrade` for a button of the one-address settings of v3; None for any
    other button (and for a malformed old one, which `apply` then refuses)."""
    legacy = data.s in menu.LEGACY_SCREENS or (data.s is Screen.SCHEDULE and data.a == Act.PIN)
    if not legacy:
        return None
    settings = _known(await repo.get_user_settings(chat_id), lang)
    return menu.upgrade(settings, data, await repo.addresses_of(chat_id))


async def on_input(
    message: Message, state: FSMContext, repo: Repo, pinned: PinnedManager, t: Texts, lang: Lang
) -> None:
    """A typed value the menu waits for: store it and show its screen in a new message,
    or say what is wrong and keep waiting. A name goes to `_on_name`."""
    chat_id = message.chat.id
    data = await state.get_data()
    if _NAME_TARGET in data:  # checked first, so a name never reaches the settings
        await _on_name(message, state, repo, pinned, t, str(data[_NAME_TARGET]), lang=lang)
        return
    try:
        kind = Input(data.get(_INPUT))
    except ValueError:  # the state without its data: start over from the menu
        await on_settings(message, state, repo, lang)
        return
    text = message.text or ""
    outcome = await _store(
        repo, chat_id, lambda settings: menu.apply_input(settings, kind, text), lang=lang
    )
    if not isinstance(outcome, tuple):
        reply, markup = menu.render_problem(kind, outcome, t)
        await message.answer(reply, parse_mode=ParseMode.HTML, reply_markup=markup)
        return
    old, applied = outcome
    try:
        await state.clear()
        ctx = await _context(repo, chat_id, applied.settings, note=t.INPUT_SAVED, lang=lang)
        reply, markup = menu.render(applied.screen, ctx)
        await message.answer(reply, parse_mode=ParseMode.HTML, reply_markup=markup)
    finally:  # the change is stored: the pinned messages follow it even if the reply failed
        await _follow_pin(pinned, chat_id, old, applied.settings)


async def _on_name(
    message: Message,
    state: FSMContext,
    repo: Repo,
    pinned: PinnedManager,
    t: Texts,
    target: str,
    *,
    lang: Lang,
) -> None:
    """A name typed for `target`: refused (the wait goes on), the address flow of a new
    address, or the renamed address's card in a new message.

    A rename in a chat with 2 or more addresses re-tags its pinned message (and lifts the
    primary's when needed); Telegram errors are only logged.
    """
    chat_id = message.chat.id
    outcome = await name_input(
        message.text or "", target, chat_id, repo, await repo.addresses_of(chat_id)
    )
    match outcome:
        case Refused(problem=problem):
            reply, markup = menu.render_name_problem(target, problem, t)
            await message.answer(reply, parse_mode=ParseMode.HTML, reply_markup=markup)
        case StartNew(name=name):  # the address flow replaces the wait
            await ask_address(message, state, t, target=NEW, name=name)
        case Saved(address_id=address_id):
            await state.clear()
            ctx = await _context(
                repo, chat_id, param=str(address_id), note=t.INPUT_SAVED, lang=lang
            )
            reply, markup = menu.render(Screen.ACARD, ctx)
            await message.answer(reply, parse_mode=ParseMode.HTML, reply_markup=markup)
            if len(ctx.addresses) > 1:  # the name is the first line of its pinned message
                try:
                    await pinned.refresh(chat_id, now_kyiv())
                except TelegramAPIError as exc:
                    log.warning("Pins of chat %s not updated after a rename: %s", chat_id, exc)
        case Full():
            await _list_instead(
                message, state, repo, t.ADDRESSES_FULL.format(count=MAX_ADDRESSES), lang=lang
            )
        case Gone():
            await _list_instead(message, state, repo, t.ADDRESS_GONE, lang=lang)


async def _list_instead(
    message: Message, state: FSMContext, repo: Repo, note: str, *, lang: Lang
) -> None:
    """Stop waiting for a name and show the address list with `note` (why) above it."""
    await state.clear()
    ctx = await _context(repo, message.chat.id, note=note, lang=lang)
    reply, markup = menu.render(Screen.ALIST, ctx)
    await message.answer(reply, parse_mode=ParseMode.HTML, reply_markup=markup)


async def on_legacy_button(callback: CallbackQuery, repo: Repo, t: Texts, lang: Lang) -> None:
    """A button of the one-screen settings that came before: show the menu instead."""
    await callback.answer(t.MENU_UPDATED)
    ctx = await _context(repo, callback_chat_id(callback), lang=lang)
    text, markup = menu.render(Screen.MAIN, ctx)
    await edit_callback_message(callback, markup, text)


def _known(settings: UserSettings, lang: Lang) -> UserSettings:
    """`settings` with the chat's language `lang` when none is stored (no users row yet).

    So the menu, its toasts and a row that a settings change creates follow the update's
    language, and a tap that changes nothing still stores nothing.
    """
    return settings if settings.language is not None else replace(settings, language=lang)


async def _context(
    repo: Repo,
    chat_id: int,
    settings: UserSettings | None = None,
    param: str = "",
    note: str | None = None,
    *,
    lang: Lang,
) -> Context:
    """What a screen is drawn for, with the chat's addresses as stored now."""
    if settings is None:
        settings = await repo.get_user_settings(chat_id)
    return Context(
        _known(settings, lang),
        addresses=tuple(await repo.addresses_of(chat_id)),
        param=param,
        note=note,
    )


async def _tap(
    repo: Repo, chat_id: int, data: Menu, *, lang: Lang
) -> tuple[UserSettings, Applied] | None:
    """`menu.apply` to the chat's settings, stored if it changes them; None if refused.

    Returns the settings before the tap (with the chat's language, `_known`) and the
    outcome.
    """
    settings = _known(await repo.get_user_settings(chat_id), lang)
    applied = menu.apply(settings, data)
    if applied is None or applied.settings == settings:
        return None if applied is None else (settings, applied)
    return await _store(repo, chat_id, lambda current: menu.apply(current, data), lang=lang)


async def _store[R](
    repo: Repo, chat_id: int, change: Callable[[UserSettings], Applied | R], *, lang: Lang
) -> tuple[UserSettings, Applied] | R:
    """Store what `change` makes of the chat's settings, under the chat's lock.

    `change` gets the stored settings with the chat's language `lang` when none is stored
    (`_known`). Returns those settings before and the `Applied`, so both carry the same
    language, or, when `change` returns something else (a refusal), that, and nothing is
    stored.
    """
    seen: list[tuple[UserSettings, Applied | R]] = []

    def attempt(stored: UserSettings) -> UserSettings:
        settings = _known(stored, lang)
        result = change(settings)
        seen.append((settings, result))
        if not isinstance(result, Applied):
            raise _Refused
        return result.settings

    with suppress(_Refused):
        await repo.modify_user_settings(chat_id, attempt)
    before, result = seen[-1]
    return (before, result) if isinstance(result, Applied) else result


async def _follow_pin(
    pinned: PinnedManager, chat_id: int, old: UserSettings, new: UserSettings
) -> None:
    """Redraw the pinned messages when their look (or language) changed.

    Every address with its pin on is refreshed. The pins are switched on and off per
    address, on its card (`handlers.addresses`). Telegram errors are only logged: the
    background refresh catches up the edits later, and the next notice or «Обновить»
    lifts the primary.
    """
    if style_for(old) == style_for(new):
        return
    try:
        await pinned.refresh(chat_id, now_kyiv())
    except TelegramAPIError as exc:
        log.warning("Pinned messages of chat %s not updated: %s", chat_id, exc)


async def _stop_waiting(state: FSMContext) -> None:
    """Stop waiting for a typed value or name; any other state (the address flow) stays."""
    if await state.get_state() == SettingsInput.value.state:
        await state.clear()


def make_router() -> Router:
    """Opening the menu, its language screen and its address list, and its buttons.

    The commands (/settings, /language, /address), the reply buttons and the words (such
    as «настройки», or «мова», «язык» and «language») match in any FSM state, so the
    router goes before the address router, whose catch-all would take them for a street.
    The reply buttons match in either language, the old «📍 Изменить адрес» too: old
    keyboards stay on clients.
    """
    router = Router(name="settings")
    router.message.register(on_settings, Command("settings"))
    router.message.register(on_settings, F.text.in_(Texts.BTN_SETTINGS.variants))
    router.message.register(on_settings, Words(Texts.SETTINGS_WORDS))
    router.message.register(on_language, Command("language"))
    router.message.register(on_language, Words(Texts.LANGUAGE_WORDS))
    router.message.register(on_addresses, Command("address"))
    router.message.register(on_addresses, F.text.in_(Texts.BTN_ADDRESSES.variants))
    router.message.register(on_legacy_change_address, F.text.in_(Texts.BTN_CHANGE_ADDRESS.variants))
    router.callback_query.register(on_menu, Menu.filter())
    router.callback_query.register(on_legacy_button, F.data.startswith(LEGACY_PREFIXES))
    return router


def make_input_router() -> Router:
    """Typed values and names for the menu; it goes after the address router, so that
    commands and reply buttons are handled before any typed value."""
    router = Router(name="settings-input")
    router.message.register(on_input, StateFilter(SettingsInput.value), F.text)
    return router
