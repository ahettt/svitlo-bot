"""«💡 Есть ли свет?», /light or a light word: whether there is power at each address now.

Decided 2026-10-24: an on-demand check, one line per address, the primary first,
from DTEK's per-house status read together with the stored schedule (`svitlo.bot.power`),
the schedule suspended while emergency shutdowns the DTEK channel announced cover the
address (`pinned.under_emergency`), as its pinned message shows it. With 2 or more
addresses each block starts with its address's name.

Before answering it asks DTEK about the chat's streets whose data is not fresh
(``dtek_check``, the DTEK poller's on-demand check), waiting `CHECK_TIMEOUT` at most; a
check that takes longer goes on by itself, and the answer is given from the rows stored
so far. Without ``dtek_check`` (``DTEK_HOUSE_ENABLED`` is off) the stored rows are not
read: every line says there is no DTEK data, with the plan.

v7's statistics («📊 Статистика», /stats, «статистика») were removed on 2026-10-24;
old keyboards and habits still send them, so they open this check. The message is never
pinned or edited, so it brings the reply keyboard, which heals old keyboards.
"""

import asyncio
import logging
from collections.abc import Mapping, Sequence

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction, ParseMode
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from svitlo.bot import keyboards
from svitlo.bot.handlers.address import ask_address
from svitlo.bot.handlers.common import Words
from svitlo.bot.pinned import ShownDays, address_tag, shown_days, under_emergency
from svitlo.bot.power import PowerStatus, power_status, status_line
from svitlo.bot.render import tagged
from svitlo.bot.services import NEW
from svitlo.bot.texts import Texts
from svitlo.engine.dtek_poll import DtekCheck
from svitlo.storage.repo import Address, DtekStatus, Repo
from svitlo.timeutil import now_kyiv

log = logging.getLogger(__name__)

CHECK_TIMEOUT = 20
"""Seconds the answer waits for DTEK's on-demand check before it uses the stored rows."""


async def on_light(
    message: Message,
    state: FSMContext,
    bot: Bot,
    repo: Repo,
    t: Texts,
    dtek_check: DtekCheck | None = None,
) -> None:
    """Answer with the power status of each of the chat's addresses; without one, ask
    for it.

    The FSM state is left alone, as «🔄» leaves it: an address flow or a typed value the
    bot waits for goes on after the answer.
    """
    chat_id = message.chat.id
    addresses = await repo.addresses_of(chat_id)
    if not addresses:
        await ask_address(message, state, t, t.ADDRESS_NEEDED, target=NEW)
        return
    ids = [address.id for address in addresses]
    rows: Mapping[int, DtekStatus] = {}
    if dtek_check is not None:
        await bot.send_chat_action(chat_id, ChatAction.TYPING)
        await _check(dtek_check, ids)
        rows = await repo.dtek_statuses(ids)
    now = now_kyiv()  # after the check, which may take a while
    emergencies = await repo.all_emergency_states()
    days: dict[str, ShownDays] = {}
    statuses: list[PowerStatus] = []
    for address in addresses:
        if address.group_key not in days:
            days[address.group_key] = await shown_days(repo, address.group_key, now.date())
        # Suspended while the DTEK channel's emergency covers the address, as its pin shows.
        shown = under_emergency(days[address.group_key], address.bank, emergencies)
        statuses.append(
            power_status(
                rows.get(address.id),
                shown.today,
                shown.planned_today,
                now,
                tomorrow=shown.tomorrow,
                planned_tomorrow=shown.planned_tomorrow,
            )
        )
    await message.answer(
        light_text(addresses, statuses, t),
        parse_mode=ParseMode.HTML,
        reply_markup=keyboards.main_menu(t),
    )


async def _check(dtek_check: DtekCheck, address_ids: Sequence[int]) -> None:
    """Run the on-demand check for `address_ids`, waiting `CHECK_TIMEOUT` at most. The
    check never raises; a timeout or an error anyway leaves the stored rows to answer
    from. Logged without a chat or address id, as every DTEK log line."""
    try:
        await asyncio.wait_for(dtek_check(address_ids), CHECK_TIMEOUT)
    except TimeoutError:
        log.info("DTEK check: no answer within %s s, answering from the stored rows", CHECK_TIMEOUT)
    except Exception as exc:
        log.warning("DTEK check failed (%s), answering from the stored rows", type(exc).__name__)


def light_text(addresses: Sequence[Address], statuses: Sequence[PowerStatus], t: Texts) -> str:
    """The answer (HTML): the status line of each address (`power.status_line`), in the
    order given, each under its address's name when there are 2 or more."""
    siblings = len(addresses)
    return "\n\n".join(
        tagged(status_line(status, t), address_tag(address, siblings, t.lang))
        for address, status in zip(addresses, statuses, strict=True)
    )


def make_router() -> Router:
    """/light, the reply button in either language and the typed words, in any FSM state,
    and the legacy statistics triggers (/stats, «📊 Статистика», «статистика»).

    It goes before the address router, whose catch-all would take them for a street.
    `Words` compares letters only, so «light» also matches «/light»: both answer here.
    """
    router = Router(name="light")
    router.message.register(on_light, Command("light"))
    router.message.register(on_light, F.text.in_(Texts.BTN_LIGHT.variants))
    router.message.register(on_light, Words(Texts.LIGHT_WORDS))
    router.message.register(on_light, Command("stats"))
    router.message.register(on_light, F.text.in_(Texts.BTN_STATS.variants))
    router.message.register(on_light, Words(Texts.LEGACY_STATS_WORDS))
    return router
