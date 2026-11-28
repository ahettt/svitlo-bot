"""Telegram handlers: onboarding, «Обновить», the light check («💡», /light), settings, the
address flow, the admin report (/report) and the deletion of the notices the bot's own
pins leave in the chat.

Handlers read their dependencies from the Dispatcher's workflow data
(``Dispatcher(repo=..., yasno=..., pinned=...)``):

- ``repo``: `svitlo.storage.repo.Repo`
- ``yasno``: `svitlo.sources.yasno.YasnoClient`
- ``pinned``: the single shared `svitlo.bot.pinned.PinnedManager`
- ``on_schedule_change`` (optional): a `svitlo.bot.services.ChangeHandler` that gets every
  day a forced fetch («Обновить», a new address) changed, so the notifier sees it too.
- ``dtek_check`` (optional): a `svitlo.engine.dtek_poll.DtekCheck`, the DTEK poller's
  on-demand check the light check awaits before it reads ``dtek_status``; None while
  ``DTEK_HOUSE_ENABLED`` is off.
- ``admin_chat_id`` (optional): ``ADMIN_CHAT_ID``, the only chat where /report answers
  (`svitlo.bot.handlers.admin.AdminChat`); without it no chat is the admin chat.

Handlers may also declare ``lang: Lang`` (`svitlo.lang`) and ``t: Texts``
(`svitlo.bot.texts`): the chat's interface language and its catalog, injected by
`svitlo.bot.i18n.LanguageMiddleware`, which wraps every handler below.
"""

from aiogram import Router

from svitlo.bot.handlers import (
    address,
    admin,
    fallback,
    light,
    refresh,
    service,
    settings,
    start,
)
from svitlo.bot.i18n import LanguageMiddleware


def make_router() -> Router:
    """A new router with every handler; global triggers match before any free text.

    The service router is first: it takes only the bot's own pin notices, which carry no
    text, and being first keeps any future catch-all from swallowing them. Commands (the
    admin chat's /report among them), reply buttons and the typed words (light, settings)
    come next. The address router follows: its catch-all text handler would swallow any of
    them, and it answers /report from any other chat. Typed settings values come after it
    (they are free text too), and the fallback answers any button nobody took.

    `LanguageMiddleware` is an inner middleware of this root router, so it wraps the
    handlers of every included router, the service router too (it skips updates the bot
    wrote itself).
    """
    router = Router(name="svitlo")
    language = LanguageMiddleware()
    router.message.middleware(language)
    router.callback_query.middleware(language)
    router.include_routers(
        service.make_router(),
        start.make_router(),
        admin.make_router(),
        refresh.make_router(),
        light.make_router(),
        settings.make_router(),
        address.make_router(),
        settings.make_input_router(),
        fallback.make_router(),
    )
    return router
