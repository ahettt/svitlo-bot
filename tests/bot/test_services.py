"""Bot use cases with a fake YASNO client, a tmp DB and the mocked bot."""

import asyncio
import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiogram.methods import SendMessage

from svitlo.bot import services
from svitlo.bot.pinned import PinnedManager
from svitlo.bot.services import (
    NEW,
    AddressDuplicate,
    AddressesFull,
    AddressGone,
    AddressQuery,
    GroupNotFound,
    GroupStatus,
    HouseChoices,
    HouseNotFound,
    NameTaken,
    NeedHouse,
    NeedInput,
    NoStreets,
    Renamed,
    Resolved,
    SavedAddress,
    StreetChoices,
    StreetSuggestions,
    Unavailable,
)
from svitlo.bot.texts import RU as texts
from svitlo.bot.texts import UK
from svitlo.emergency.dtek_house import DtekRecord, HouseState, OutageClass, Phase
from svitlo.engine.jobs import Engine
from svitlo.engine.notifier import Notifier, tomorrow_event_key
from svitlo.geo.bank import BankStatus
from svitlo.schedule.model import DayStatus, ScheduleDay, SlotState, from_yasno
from svitlo.sources.http import SourceError
from svitlo.sources.yasno import MAX_STREETS, House, Street, street_query_words
from svitlo.storage.db import Database
from svitlo.storage.repo import (
    Address,
    Bank,
    DtekMatch,
    DtekStatus,
    HistoryKind,
    Location,
    PinRecord,
    Repo,
    address_key,
)
from svitlo.timeutil import KYIV

# 2026-10-25: 04:00 EEST becomes 03:00 EET, so 03:00-04:00 repeats on the Kyiv clock.
BEFORE_DST_END = datetime(2026, 10, 25, 0, 58, tzinfo=UTC).astimezone(KYIV)  # 03:58 EEST
AFTER_DST_END = datetime(2026, 10, 25, 1, 0, tzinfo=UTC).astimezone(KYIV)  # 03:00 EET, 2 min on

FIXTURES = Path(__file__).parent.parent / "fixtures"
CHAT = 1001
NOW = datetime(2026, 10, 13, 8, 0, tzinfo=KYIV)
TODAY = date(2026, 10, 13)
TOMORROW = date(2026, 10, 14)
PCHILKY = Street(450, "вул. Пчілки Олени")
HOUSE_1 = House(20596, "1")


def planned() -> dict[str, Any]:
    return json.loads((FIXTURES / "yasno_planned_outages.json").read_text("utf-8"))


class FakeYasno:
    """In-memory YASNO: per-word street search, substring house search, groups by ids."""

    def __init__(
        self,
        streets: dict[str, list[Street]] | None = None,
        houses: dict[int, list[House]] | None = None,
        groups: dict[tuple[int, int], str] | None = None,
    ) -> None:
        self.streets = streets if streets is not None else {"пчілки": [PCHILKY]}
        self.houses = (
            houses
            if houses is not None
            else {450: [House(20597, "10"), HOUSE_1, House(20598, "1А"), House(20599, "11")]}
        )
        self.groups = groups if groups is not None else {(450, 20596): "57.1"}
        self.payload: dict[str, Any] = planned()
        self.etag = '"v1"'
        self.down = False
        self.street_queries: list[str] = []
        self.house_queries: list[str] = []
        self.outage_etags: list[str | None] = []
        self.resolved: list[tuple[str, str, int | None]] = []

    def _check(self) -> None:
        if self.down:
            raise SourceError("YASNO is down")

    async def planned_outages(self, etag: str | None) -> tuple[dict[str, Any] | None, str | None]:
        self.outage_etags.append(etag)
        self._check()
        if etag is not None and etag == self.etag:
            return None, self.etag  # 304 Not Modified, as YASNO answers If-None-Match
        return self.payload, self.etag

    async def find_streets(self, text: str) -> list[Street]:
        self._check()
        self.street_queries.append(text)
        found: dict[int, Street] = {}
        for word in street_query_words(text):
            for street in self.streets.get(word, []):
                found.setdefault(street.id, street)
        return list(found.values())[:MAX_STREETS]

    async def find_houses(self, street_id: int, text: str) -> list[House]:
        self._check()
        self.house_queries.append(text)
        houses = self.houses.get(street_id, [])
        return [h for h in houses if text.casefold() in h.label.casefold()][:20]

    async def get_group(self, street_id: int, house_id: int) -> str | None:
        self._check()
        return self.groups.get((street_id, house_id))

    async def resolve_group(
        self, street_label: str, house_label: str, street_id_hint: int | None
    ) -> str | None:
        self._check()
        self.resolved.append((street_label, house_label, street_id_hint))
        for house in self.houses.get(street_id_hint or 0, []):
            if house.label == house_label:
                return self.groups.get((street_id_hint or 0, house.id))
        return None


@pytest.fixture
async def repo(tmp_path: Path):
    async with Database(tmp_path / "svitlo.db") as db:
        yield Repo(db)


@pytest.fixture
def pinned(bot, repo: Repo) -> PinnedManager:
    return PinnedManager(bot, repo)


def schedule(group: str, day: date, status: DayStatus, off: range = range(0)) -> ScheduleDay:
    slots = tuple(SlotState.OFF if i in off else SlotState.ON for i in range(48))
    return ScheduleDay(group, day, status, slots, "yasno")


async def store_address(repo: Repo, group: str = "57.1", resolved_at: datetime = NOW) -> Address:
    """Store the chat's address and return the stored row (with its id)."""
    await repo.add_user(CHAT, resolved_at)
    location = Location(PCHILKY.label, "1", PCHILKY.id, group, "left", resolved_at)
    address = await repo.add_address(CHAT, location)
    assert address is not None
    return address


# --- parsing ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "street", "house"),
    [
        ("Пчілки 1", "Пчілки", "1"),
        ("  вул. Пчілки Олени,  1 ", "вул. Пчілки Олени", "1"),
        ("вул.Пчілки Олени,1", "вул.Пчілки Олени", "1"),
        ("Пчілки 15а", "Пчілки", "15а"),
        ("Пчілки 1 а", "Пчілки", "1а"),
        ("Пчілки, буд. 9/Б", "Пчілки", "9/Б"),
        ("Пчілки д.10,12", "Пчілки", "10,12"),
        ("Пчілки 1.", "Пчілки", "1"),
        ("Абрикосова 10 5", "Абрикосова 10", "5"),
        ("просп. 40-річчя Жовтня 12", "просп. 40-річчя Жовтня", "12"),
        ("Пчілки", "Пчілки", None),
        ("Садова 5 Бортничі", "Садова 5 Бортничі", None),
    ],
)
def test_parse_address(text: str, street: str, house: str | None) -> None:
    assert services.parse_address(text) == AddressQuery(street, house)


@pytest.mark.parametrize(
    ("text", "house"),
    [("15А", "15А"), (" буд. 9/Б ", "9/Б"), ("1 а", "1а"), ("Пчілки 1", None), ("привіт", None)],
)
def test_parse_house(text: str, house: str | None) -> None:
    assert services.parse_house(text) == house


# --- address search -----------------------------------------------------------


async def test_pchilky_1_auto_picks_the_single_street_and_house() -> None:
    yasno = FakeYasno()

    step = await services.search_address(yasno, "Пчілки 1")

    assert step == Resolved(PCHILKY, HOUSE_1, "57.1")
    assert yasno.house_queries == ["1"]


async def test_multiple_streets_return_choices() -> None:
    streets = [Street(2059, "пл. Спортивна"), Street(2194, "вул. Спортивна")]
    yasno = FakeYasno(streets={"спортивна": streets})

    step = await services.search_address(yasno, "Спортивна 5")

    assert step == StreetChoices(tuple(streets), "5")
    assert yasno.house_queries == []


async def test_unknown_house_returns_not_found() -> None:
    yasno = FakeYasno(houses={450: [House(20597, "10"), House(20599, "11")]})

    step = await services.search_address(yasno, "Пчілки 7")

    assert step == HouseNotFound(PCHILKY, "7")


async def test_street_typed_with_its_type_is_picked_among_namesakes() -> None:
    streets = [Street(2059, "пл. Спортивна"), Street(2194, "вул. Спортивна")]
    yasno = FakeYasno(
        streets={"спортивна": streets},
        houses={2194: [House(1, "5")]},
        groups={(2194, 1): "12.2"},
    )

    step = await services.search_address(yasno, "вулиця Спортивна 5")

    assert step == Resolved(streets[1], House(1, "5"), "12.2")


async def test_all_typed_words_narrow_the_streets() -> None:
    other = Street(77, "вул. Сажина Пантелеймона")
    yasno = FakeYasno(streets={"пчілки": [PCHILKY], "олени": [other, PCHILKY]})

    step = await services.search_address(yasno, "Олени Пчілки 1")

    assert step == Resolved(PCHILKY, HOUSE_1, "57.1")


async def test_capped_street_results_are_never_auto_picked() -> None:
    streets = [Street(i, f"вул. Садова {i}") for i in range(MAX_STREETS - 1)]
    streets.append(Street(99, "вул. Садова"))
    yasno = FakeYasno(streets={"садова": streets})

    step = await services.search_address(yasno, "вул. Садова 5")

    assert step == StreetChoices((Street(99, "вул. Садова"),), "5")


async def test_no_streets() -> None:
    yasno = FakeYasno()

    step = await services.search_address(yasno, "Абырвалг 1")

    assert step == NoStreets("Абырвалг")
    assert yasno.street_queries == ["Абырвалг"]  # nothing to suggest, so no more searches


async def test_ukrainian_street_needs_no_extra_searches() -> None:
    yasno = FakeYasno(streets={"пчілки": [PCHILKY], "олени": [PCHILKY]})

    step = await services.search_address(yasno, "Пчілки 1")

    assert step == Resolved(PCHILKY, HOUSE_1, "57.1")
    assert yasno.street_queries == ["Пчілки"]


async def test_russian_street_name_suggests_the_ukrainian_street() -> None:
    yasno = FakeYasno(streets={"пчілки": [PCHILKY], "олени": [PCHILKY]})

    step = await services.search_address(yasno, "Пчилки 1")

    assert step == StreetSuggestions((PCHILKY,), "1", "Пчилки")
    assert yasno.house_queries == []  # a suggestion is never picked without asking
    assert yasno.street_queries[0] == "Пчилки"
    assert len(yasno.street_queries) == 2


async def test_suggestions_offer_every_namesake_yasno_has() -> None:
    osokorky = Street(1, "вул. Садова (Осокорки)")
    zhuliany = Street(2, "вул.Садова (Жуляни)")
    other = Street(3, "вул. Садово-Ботанічна")
    yasno = FakeYasno(streets={"садова": [osokorky, other, zhuliany]})

    step = await services.search_address(yasno, "Садовая 5")

    assert step == StreetSuggestions((osokorky, zhuliany), "5", "Садовая")


async def test_suggestions_yasno_does_not_confirm_are_dropped() -> None:
    # YASNO answers the confirming search with a different street, whichever word it is.
    other = Street(77, "вул. Сажина Пантелеймона")
    yasno = FakeYasno(streets={"пчілки": [other], "олени": [other]})

    step = await services.search_address(yasno, "Пчилки 1")

    assert step == NoStreets("Пчилки")


async def test_suggestions_cost_at_most_5_street_searches() -> None:
    yasno = FakeYasno()

    # Dozens of streets are named after an Іван, each found by a different word.
    step = await services.search_address(yasno, "Ивана 5")

    assert step == NoStreets("Ивана")
    assert len(yasno.street_queries) == 1 + services.MAX_SUGGESTIONS == 6


async def test_yasno_failing_during_suggestions_is_unavailable() -> None:
    class FailsAfterFirstSearch(FakeYasno):
        async def find_streets(self, text: str) -> list[Street]:
            found = await super().find_streets(text)
            self.down = True
            return found

    step = await services.search_address(FailsAfterFirstSearch(), "Пчилки 1")

    assert step == Unavailable()


@pytest.mark.parametrize("text", ["1", "Ан 5", "  "])
async def test_text_without_street_words_needs_input(text: str) -> None:
    assert await services.search_address(FakeYasno(), text) == NeedInput()


async def test_street_without_house_asks_for_the_house() -> None:
    assert await services.search_address(FakeYasno(), "Пчілки") == NeedHouse(PCHILKY)


async def test_house_matching_ignores_case_and_keeps_the_yasno_label() -> None:
    yasno = FakeYasno(groups={(450, 20596): "57.1", (450, 20598): "2.2"})

    step = await services.search_address(yasno, "Пчілки 1а")

    assert step == Resolved(PCHILKY, House(20598, "1А"), "2.2")


async def test_close_house_variants_become_choices() -> None:
    houses = [House(1, "10"), House(2, "1А"), House(3, "21"), House(4, "1/2")]
    yasno = FakeYasno(houses={450: houses})

    step = await services.search_address(yasno, "Пчілки 1")

    assert step == HouseChoices(PCHILKY, "1", (House(2, "1А"), House(4, "1/2")))


async def test_unmatched_house_spelling_falls_back_to_its_number() -> None:
    yasno = FakeYasno(houses={450: [House(2, "1А"), House(5, "15")]})

    step = await services.search_address(yasno, "Пчілки 1-а")

    assert step == HouseChoices(PCHILKY, "1-а", (House(2, "1А"),))
    assert yasno.house_queries == ["1-а", "1"]


async def test_find_house_on_a_chosen_street() -> None:
    step = await services.find_house(FakeYasno(), PCHILKY, "1")

    assert step == Resolved(PCHILKY, HOUSE_1, "57.1")


async def test_pick_house_survives_a_renumbered_house_id() -> None:
    yasno = FakeYasno(houses={450: [House(30000, "1")]}, groups={(450, 30000): "57.1"})

    step = await services.pick_house(yasno, PCHILKY, House(20065, "1"))

    assert step == Resolved(PCHILKY, House(20065, "1"), "57.1")
    assert yasno.resolved == [(PCHILKY.label, "1", 450)]


async def test_pick_house_without_a_group() -> None:
    step = await services.pick_house(FakeYasno(groups={}), PCHILKY, HOUSE_1)

    assert step == GroupNotFound(PCHILKY, HOUSE_1)


async def test_source_errors_become_unavailable() -> None:
    yasno = FakeYasno()
    yasno.down = True

    assert await services.search_address(yasno, "Пчілки 1") == Unavailable()
    assert await services.find_house(yasno, PCHILKY, "1") == Unavailable()
    assert await services.pick_house(yasno, PCHILKY, HOUSE_1) == Unavailable()


# --- saving and the bank ------------------------------------------------------


async def test_save_address_stores_labels_group_and_confident_bank(bot, repo: Repo) -> None:
    saved = await services.save_address(
        FakeYasno(), repo, CHAT, Resolved(PCHILKY, HOUSE_1, "57.1"), NOW, target=NEW
    )

    expected = Address(CHAT, PCHILKY.label, "1", 450, "57.1", "left", NOW)
    assert saved.address.location == expected.location
    assert saved.address.id == 1  # the stored row, not the address built before saving
    assert await repo.addresses_of(CHAT) == [saved.address]
    assert (saved.bank.status, saved.bank.districts) == (BankStatus.AUTO, ("Дарницький",))
    # The schedule to show after the confirmation; the handler sends and pins it.
    assert saved.days.today == await repo.get_schedule_day("57.1", TODAY)
    assert saved.days.today.slots[18:25] == (SlotState.OFF,) * 7  # 09:00-12:30
    assert saved.days.fetched_at == NOW
    assert bot.calls == []


async def test_save_address_leaves_an_uncertain_bank_empty(
    repo: Repo, caplog: pytest.LogCaptureFixture
) -> None:
    street = Street(900, "вул. Українки Лесі")
    caplog.set_level(logging.INFO, logger="svitlo.bot.services")

    saved = await services.save_address(
        FakeYasno(), repo, CHAT, Resolved(street, House(5, "5"), "53.1"), NOW, target=NEW
    )

    assert saved.bank.status is BankStatus.AMBIGUOUS
    assert saved.address.bank is None
    assert (await repo.get_address(CHAT, saved.address.id)).bank is None
    assert "вул. Українки Лесі" in caplog.text


async def test_save_address_shows_a_placeholder_when_yasno_is_down(repo: Repo) -> None:
    yasno = FakeYasno()
    yasno.down = True

    saved = await services.save_address(
        yasno, repo, CHAT, Resolved(PCHILKY, HOUSE_1, "57.1"), NOW, target=NEW
    )

    assert saved.days.today.status is DayStatus.UNKNOWN
    assert (saved.days.today.group_key, saved.days.today.day) == ("57.1", TODAY)
    assert await repo.addresses_of(CHAT) == [saved.address]


def publish_tomorrow(yasno: FakeYasno, group: str = "57.1") -> None:
    """Make the fake YASNO answer with a published tomorrow (outage 00:00–12:00) for `group`."""
    tomorrow = yasno.payload[group]["tomorrow"]
    tomorrow["status"] = "ScheduleApplies"
    tomorrow["slots"] = [
        {"start": 0, "end": 720, "type": "Definite"},
        {"start": 720, "end": 1440, "type": "NotPlanned"},
    ]


async def test_save_address_before_publication_has_no_tomorrow(repo: Repo) -> None:
    saved = await services.save_address(
        FakeYasno(), repo, CHAT, Resolved(PCHILKY, HOUSE_1, "57.1"), NOW, target=NEW
    )

    assert saved.days.tomorrow is None  # WaitingForSchedule in the fixture


async def test_save_address_after_publication_returns_tomorrow_and_claims_its_notice(
    repo: Repo,
) -> None:
    yasno = FakeYasno()
    publish_tomorrow(yasno)
    await services.fetch_schedule(yasno, repo, NOW - timedelta(hours=1))  # published earlier

    saved = await services.save_address(
        yasno, repo, CHAT, Resolved(PCHILKY, HOUSE_1, "57.1"), NOW, target=NEW
    )

    tomorrow = saved.days.tomorrow
    assert tomorrow is not None
    assert (tomorrow.group_key, tomorrow.day) == ("57.1", TOMORROW)
    assert tomorrow.slots[:24] == (SlotState.OFF,) * 24
    # The tomorrow notice is already marked as delivered to this address, so it is never pushed.
    key = address_key(tomorrow_event_key(tomorrow), saved.address.id)
    assert not await repo.mark_delivered(key, CHAT, NOW)


async def test_forced_fetch_publishing_tomorrow_during_registration_sends_it_once(
    bot, repo: Repo, pinned: PinnedManager
) -> None:
    other = 2002
    await repo.add_user(other, NOW, language="ru")
    await repo.add_address(other, Location(PCHILKY.label, "10", 450, "57.1", "left", NOW))
    yasno = FakeYasno()
    await services.fetch_schedule(yasno, repo, NOW - timedelta(hours=1))  # tomorrow WAITING
    publish_tomorrow(yasno)
    notifier = Notifier(bot, repo, pinned)

    async def on_change(old: ScheduleDay | None, new: ScheduleDay) -> None:
        await notifier.schedule_changed(old, new, NOW)

    saved = await services.save_address(
        yasno, repo, CHAT, Resolved(PCHILKY, HOUSE_1, "57.1"), NOW, on_change, target=NEW
    )

    assert saved.days.tomorrow is not None
    pushed = [r for r in bot.requests_of(SendMessage) if texts.TOMORROW_PUBLISHED in r.text]
    assert [r.chat_id for r in pushed] == [other]  # the new user gets it from save_address only


async def test_a_broadcast_triggered_by_a_registration_uses_each_recipients_language(
    bot, repo: Repo, pinned: PinnedManager
) -> None:
    """The registering user writes in Russian; the user it notifies chose Ukrainian."""
    other = 2002
    await repo.add_user(other, NOW, language="uk")
    await repo.add_address(other, Location(PCHILKY.label, "10", 450, "57.1", "left", NOW))
    await repo.add_user(CHAT, NOW, language="ru")
    yasno = FakeYasno()
    await services.fetch_schedule(yasno, repo, NOW - timedelta(hours=1))  # tomorrow WAITING
    publish_tomorrow(yasno)
    notifier = Notifier(bot, repo, pinned)

    async def on_change(old: ScheduleDay | None, new: ScheduleDay) -> None:
        await notifier.schedule_changed(old, new, NOW)

    await services.save_address(
        yasno, repo, CHAT, Resolved(PCHILKY, HOUSE_1, "57.1"), NOW, on_change, target=NEW
    )

    (pushed,) = bot.requests_of(SendMessage)
    assert pushed.chat_id == other
    assert pushed.text.startswith(UK.TOMORROW_PUBLISHED + "\n\n")


async def test_tomorrow_already_delivered_is_still_part_of_the_schedule(repo: Repo) -> None:
    yasno = FakeYasno()
    publish_tomorrow(yasno)
    await services.fetch_schedule(yasno, repo, NOW - timedelta(hours=1))
    stored = await repo.get_schedule_day("57.1", TOMORROW)
    assert stored is not None
    first = await services.save_address(
        yasno, repo, CHAT, Resolved(PCHILKY, HOUSE_1, "57.1"), NOW, target=NEW
    )
    key = address_key(tomorrow_event_key(stored), first.address.id)
    await repo.mark_delivered(key, CHAT, NOW)  # pushed earlier (or claimed by that save)

    saved = await services.save_address(
        yasno, repo, CHAT, Resolved(PCHILKY, HOUSE_1, "57.1"), NOW, target=first.address.id
    )

    assert saved.days.tomorrow == stored  # one schedule message: today, then tomorrow


async def test_an_address_saved_again_carries_its_dtek_row_into_the_schedule_message(
    repo: Repo,
) -> None:
    """The schedule message after the confirmation is pinned as rendered: with the address's
    DTEK row, as `refresh` shows it (a new address has none yet)."""
    yasno = FakeYasno()
    first = await services.save_address(
        yasno, repo, CHAT, Resolved(PCHILKY, HOUSE_1, "57.1"), NOW, target=NEW
    )
    assert first.days.dtek is None
    accident = DtekRecord(
        NOW - timedelta(minutes=30), NOW + timedelta(hours=3), "2", OutageClass.ACCIDENT
    )
    row = DtekStatus(
        first.address.id, DtekMatch.OK, NOW, HouseState(Phase.OPEN, accident), NOW, NOW
    )
    assert await repo.save_dtek_statuses([row]) == 1

    saved = await services.save_address(
        yasno, repo, CHAT, Resolved(PCHILKY, HOUSE_1, "57.1"), NOW, target=first.address.id
    )

    assert isinstance(saved, SavedAddress)
    assert saved.days.dtek == row


async def test_an_address_moved_to_another_house_loses_the_old_houses_dtek_row(
    repo: Repo,
) -> None:
    """The row described the house the address left: its schedule message, its pin and «💡»
    must not show that house's record. The poller writes a row of the new house at its next
    answer."""
    yasno = FakeYasno()
    first = await services.save_address(
        yasno, repo, CHAT, Resolved(PCHILKY, HOUSE_1, "57.1"), NOW, target=NEW
    )
    accident = DtekRecord(
        NOW - timedelta(minutes=30), NOW + timedelta(hours=3), "2", OutageClass.ACCIDENT
    )
    row = DtekStatus(
        first.address.id, DtekMatch.OK, NOW, HouseState(Phase.OPEN, accident), NOW, NOW
    )
    assert await repo.save_dtek_statuses([row]) == 1

    saved = await services.save_address(
        yasno,
        repo,
        CHAT,
        Resolved(PCHILKY, House(20597, "3"), "57.1"),
        NOW,
        target=first.address.id,
    )

    assert isinstance(saved, SavedAddress)
    assert saved.address.id == first.address.id
    assert saved.days.dtek is None
    assert await repo.dtek_status(first.address.id) is None


async def test_choose_bank_stores_the_choice_and_logs_it(
    repo: Repo, caplog: pytest.LogCaptureFixture
) -> None:
    await repo.add_user(CHAT, NOW)
    stored = await repo.add_address(
        CHAT, Location("вул. Українки Лесі", "5", 900, "53.1", None, NOW)
    )
    caplog.set_level(logging.INFO, logger="svitlo.bot.services")

    address = await services.choose_bank(repo, CHAT, "right", address_id=stored.id)

    assert address is not None
    assert address.bank == "right"
    assert (await repo.get_address(CHAT, stored.id)).bank == "right"
    assert "вул. Українки Лесі" in caplog.text
    assert "right" in caplog.text


async def test_choose_bank_unknown_stores_null(repo: Repo) -> None:
    stored = await store_address(repo)

    address = await services.choose_bank(repo, CHAT, None, address_id=stored.id)

    assert address is not None
    assert address.bank is None
    assert (await repo.get_address(CHAT, stored.id)).bank is None


async def test_choose_bank_without_an_address(repo: Repo) -> None:
    assert await services.choose_bank(repo, CHAT, "left", address_id=1) is None


async def test_reresolve_group_and_choose_bank_write_only_that_address(repo: Repo) -> None:
    other = 2002
    await repo.add_user(other, NOW)
    theirs = await repo.add_address(other, Location(PCHILKY.label, "10", 450, "53.1", None, NOW))
    mine = await store_address(repo, group="53.1", resolved_at=NOW - timedelta(hours=1))
    assert theirs is not None and mine.id != theirs.id

    check = await services.reresolve_group(FakeYasno(), repo, mine, NOW)
    chosen = await services.choose_bank(repo, CHAT, "right", address_id=mine.id)

    assert check.status is GroupStatus.CHANGED
    assert chosen is not None and chosen.bank == "right"
    assert [(a.id, a.group_key, a.bank) for a in await repo.addresses_of(CHAT)] == [
        (mine.id, "57.1", "right")
    ]
    assert await repo.addresses_of(other) == [theirs]  # untouched


# --- several addresses: targets, names and the bank (v6) -----------------

OTHER = 2002
LESI = Street(900, "вул. Українки Лесі")
LESI_5 = Resolved(LESI, House(5, "5"), "53.1")
PCHILKY_1 = Resolved(PCHILKY, HOUSE_1, "57.1")
WORK = "💼 Работа"


async def add(
    repo: Repo,
    house: str,
    *,
    name: str | None = None,
    chat_id: int = CHAT,
    street: str = PCHILKY.label,
    group: str = "57.1",
    bank: Bank | None = "left",
    resolved_at: datetime = NOW,
    notify: bool = True,
    pin: bool = True,
) -> Address:
    """Store an address of the chat (and its user, in Russian) through the Repo API."""
    await repo.add_user(chat_id, NOW, language="ru")
    location = Location(street, house, PCHILKY.id, group, bank, resolved_at)
    stored = await repo.add_address(chat_id, location, name=name, notify=notify, pin=pin)
    assert stored is not None
    return stored


async def test_save_address_new_adds_a_second_address_with_its_name(repo: Repo) -> None:
    first = await add(repo, "10")

    saved = await services.save_address(
        FakeYasno(), repo, CHAT, PCHILKY_1, NOW, target=NEW, name=WORK
    )

    assert isinstance(saved, SavedAddress)
    assert (saved.address.name, saved.address.position) == (WORK, first.position + 1)
    assert saved.address.location == Location(PCHILKY.label, "1", 450, "57.1", "left", NOW)
    assert saved.count == 2
    assert await repo.addresses_of(CHAT) == [first, saved.address]


async def test_save_address_new_without_a_name_stores_the_default_name(repo: Repo) -> None:
    first = await add(repo, "10", name=WORK)

    saved = await services.save_address(FakeYasno(), repo, CHAT, PCHILKY_1, NOW, target=NEW)

    assert isinstance(saved, SavedAddress)
    assert saved.address.name is None
    assert saved.count == 2
    assert await repo.addresses_of(CHAT) == [first, saved.address]


async def test_save_address_with_an_id_updates_that_address_in_place(repo: Repo) -> None:
    primary = await add(repo, "1")
    second = await add(repo, "10", name=WORK, notify=False, pin=False)
    await repo.save_pin(PinRecord(second.id, CHAT, 300, TODAY, "h"))

    saved = await services.save_address(
        FakeYasno(), repo, CHAT, LESI_5, NOW + timedelta(minutes=1), target=second.id
    )

    assert isinstance(saved, SavedAddress)
    stored = saved.address
    assert (stored.id, stored.position, stored.name) == (second.id, second.position, WORK)
    assert (stored.notify, stored.pin) == (False, False)
    assert (stored.street_label, stored.house_label, stored.group_key) == (LESI.label, "5", "53.1")
    assert saved.count == 2
    assert await repo.addresses_of(CHAT) == [primary, stored]
    assert await repo.get_pin(second.id) is not None  # an UPDATE: the pin row stays


async def test_save_address_with_another_chats_id_is_gone(repo: Repo) -> None:
    theirs = await add(repo, "10", chat_id=OTHER)
    mine = await add(repo, "1")
    yasno = FakeYasno()

    result = await services.save_address(yasno, repo, CHAT, LESI_5, NOW, target=theirs.id)

    assert result == AddressGone()
    assert await repo.addresses_of(OTHER) == [theirs]
    assert await repo.addresses_of(CHAT) == [mine]
    assert yasno.outage_etags == []  # refused before the forced fetch


async def test_save_address_with_a_deleted_id_is_gone(repo: Repo) -> None:
    primary = await add(repo, "1")
    second = await add(repo, "10", name=WORK)
    await repo.delete_address(CHAT, second.id)
    yasno = FakeYasno()

    result = await services.save_address(yasno, repo, CHAT, LESI_5, NOW, target=second.id)

    assert result == AddressGone()
    assert await repo.addresses_of(CHAT) == [primary]
    assert yasno.outage_etags == []


async def test_save_address_new_at_the_limit_is_full(repo: Repo) -> None:
    for n in range(2, 7):
        await add(repo, str(n), name=None if n == 2 else f"A{n}")
    yasno = FakeYasno()

    result = await services.save_address(yasno, repo, CHAT, PCHILKY_1, NOW, target=NEW, name="Дача")

    assert result == AddressesFull()
    assert len(await repo.addresses_of(CHAT)) == 5
    assert yasno.outage_etags == []


async def test_save_address_refuses_a_building_already_saved(repo: Repo) -> None:
    existing = await add(repo, "1а ", street="вул.  Пчілки  Олени")  # case and spaces
    yasno = FakeYasno()
    resolved = Resolved(PCHILKY, House(20598, "1А"), "57.1")

    result = await services.save_address(yasno, repo, CHAT, resolved, NOW, target=NEW, name=WORK)

    assert result == AddressDuplicate(existing)
    assert await repo.addresses_of(CHAT) == [existing]
    assert yasno.outage_etags == []


async def test_a_double_tapped_new_address_is_stored_once(repo: Repo) -> None:
    await add(repo, "10")
    yasno = FakeYasno()

    results = await asyncio.gather(
        *(
            services.save_address(yasno, repo, CHAT, PCHILKY_1, NOW, target=NEW, name=WORK)
            for _ in range(2)
        )
    )

    (saved,) = [r for r in results if isinstance(r, SavedAddress)]
    assert [r for r in results if r is not saved] == [AddressDuplicate(saved.address)]
    assert len(await repo.addresses_of(CHAT)) == 2


async def test_a_double_tapped_first_address_is_stored_once(repo: Repo) -> None:
    yasno = FakeYasno()

    results = await asyncio.gather(
        *(services.save_address(yasno, repo, CHAT, PCHILKY_1, NOW, target=NEW) for _ in range(2))
    )

    (stored,) = await repo.addresses_of(CHAT)  # the second tap finds it saved already
    assert (stored.street_label, stored.house_label) == (PCHILKY.label, "1")
    assert sorted(type(r).__name__ for r in results) == ["AddressDuplicate", "SavedAddress"]


async def test_save_address_may_save_an_address_to_its_own_building(repo: Repo) -> None:
    primary = await add(repo, "1", resolved_at=NOW - timedelta(hours=1))
    await add(repo, "10", name=WORK)

    saved = await services.save_address(FakeYasno(), repo, CHAT, PCHILKY_1, NOW, target=primary.id)

    assert isinstance(saved, SavedAddress)
    assert saved.address == replace(primary, resolved_at=NOW)


@pytest.mark.parametrize(
    ("existing", "name"),
    [
        (WORK, "💼 РАБОТА"),
        (None, texts.ADDRESS_NAME_DEFAULT.lower()),
        (None, UK.ADDRESS_NAME_DEFAULT),
        (None, None),  # a second address with the default name
    ],
    ids=["custom-in-another-case", "default-ru-lowercase", "default-uk", "default-twice"],
)
async def test_save_address_new_refuses_a_taken_name(
    repo: Repo, existing: str | None, name: str | None
) -> None:
    owner = await add(repo, "10", name=existing)
    yasno = FakeYasno()

    result = await services.save_address(yasno, repo, CHAT, PCHILKY_1, NOW, target=NEW, name=name)

    assert result == NameTaken(owner)
    assert await repo.addresses_of(CHAT) == [owner]
    assert yasno.outage_etags == []


async def test_only_the_new_target_inserts(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    inserts: list[int] = []
    original = Repo.add_address

    async def spy(self: Repo, chat_id: int, *args: Any, **kwargs: Any) -> Address | None:
        inserts.append(chat_id)
        return await original(self, chat_id, *args, **kwargs)

    monkeypatch.setattr(Repo, "add_address", spy)
    building = Resolved(PCHILKY, House(20597, "10"), "57.1")

    first = await services.save_address(FakeYasno(), repo, CHAT, PCHILKY_1, NOW, target=NEW)
    assert isinstance(first, SavedAddress)
    assert inserts == [CHAT]
    target = first.address.id
    await services.save_address(FakeYasno(), repo, CHAT, building, NOW, target=target)
    await services.save_address(FakeYasno(), repo, CHAT, LESI_5, NOW, target=target)
    assert inserts == [CHAT]
    await services.save_address(FakeYasno(), repo, CHAT, building, NOW, target=NEW, name=WORK)
    assert inserts == [CHAT, CHAT]
    assert len(await repo.addresses_of(CHAT)) == 2


async def test_choose_bank_changes_only_that_address(repo: Repo) -> None:
    primary = await add(repo, "1", bank=None)
    second = await add(repo, "10", name=WORK, bank=None)

    chosen = await services.choose_bank(repo, CHAT, "right", address_id=second.id)

    assert chosen == replace(second, bank="right")
    assert await repo.addresses_of(CHAT) == [primary, chosen]


async def test_choose_bank_with_another_chats_id_stores_nothing(repo: Repo) -> None:
    theirs = await add(repo, "10", chat_id=OTHER, bank=None)
    mine = await add(repo, "1", bank=None)

    assert await services.choose_bank(repo, CHAT, "right", address_id=theirs.id) is None

    assert await repo.addresses_of(OTHER) == [theirs]
    assert await repo.addresses_of(CHAT) == [mine]


async def test_rename_address_stores_a_custom_name(repo: Repo) -> None:
    await add(repo, "1")
    second = await add(repo, "10", name=WORK)

    result = await services.rename_address(repo, CHAT, second.id, "🏢 Офис")

    assert result == Renamed(replace(second, name="🏢 Офис"))
    assert (await repo.get_address(CHAT, second.id)).name == "🏢 Офис"


@pytest.mark.parametrize(
    ("taken", "name"),
    [
        (None, UK.ADDRESS_NAME_DEFAULT.upper()),  # the default name, read in Ukrainian
        (None, texts.ADDRESS_NAME_DEFAULT.lower()),  # and in Russian
        ("Дача мамы", "дача   МАМЫ"),  # custom names differing in case and spaces only
    ],
    ids=["default-uk", "default-ru", "custom"],
)
async def test_rename_address_refuses_a_name_another_address_has(
    repo: Repo, taken: str | None, name: str
) -> None:
    owner = await add(repo, "1", name=taken)
    second = await add(repo, "10", name=WORK)

    result = await services.rename_address(repo, CHAT, second.id, name)

    assert result == NameTaken(owner)
    assert await repo.addresses_of(CHAT) == [owner, second]


@pytest.mark.parametrize("name", [WORK, "💼 работа"])
async def test_rename_address_to_its_own_name_is_allowed(repo: Repo, name: str) -> None:
    await add(repo, "1")
    second = await add(repo, "10", name=WORK)

    result = await services.rename_address(repo, CHAT, second.id, name)

    assert result == Renamed(replace(second, name=name))


async def test_rename_address_of_a_missing_or_foreign_address_is_gone(repo: Repo) -> None:
    theirs = await add(repo, "1", chat_id=OTHER, name=WORK)
    await add(repo, "1")
    gone = await add(repo, "10", name="Дача")
    await repo.delete_address(CHAT, gone.id)

    assert await services.rename_address(repo, CHAT, gone.id, "🏢 Офис") == AddressGone()
    assert await services.rename_address(repo, CHAT, theirs.id, "🏢 Офис") == AddressGone()
    assert await repo.addresses_of(OTHER) == [theirs]


def test_name_owner_excludes_the_address_itself() -> None:
    home = Address(CHAT, PCHILKY.label, "1", 450, "57.1", "left", NOW, id=1)
    work = replace(home, house_label="10", id=2, position=2, name=WORK)
    addresses = [home, work]

    assert services.name_owner(addresses, None) == home
    assert services.name_owner(addresses, UK.ADDRESS_NAME_DEFAULT, exclude=home.id) is None
    assert services.name_owner(addresses, "💼 работа", exclude=home.id) == work
    assert services.name_owner(addresses, "💼 работа", exclude=work.id) is None
    assert services.name_owner(addresses, "🏢 Офис") is None


# --- forced fetch, group re-check and «Обновить» ------------------------------


async def test_fetch_schedule_skips_if_none_match_and_stores_every_day(repo: Repo) -> None:
    yasno = FakeYasno()

    assert await services.fetch_schedule(yasno, repo, NOW) is True

    assert yasno.outage_etags == [None]
    today = await repo.get_schedule_day("57.1", TODAY)
    assert today is not None
    assert today.status is DayStatus.SCHEDULE_APPLIES
    assert await repo.get_schedule_day("53.1", TOMORROW) is not None
    state = await repo.get_source_state(services.YASNO_SOURCE)
    assert (state.last_ok_at, state.etag) == (NOW, '"v1"')


async def test_fetch_schedule_reuses_data_fetched_less_than_30_s_ago(repo: Repo) -> None:
    yasno = FakeYasno()
    await services.fetch_schedule(yasno, repo, NOW)

    assert await services.fetch_schedule(yasno, repo, NOW + timedelta(seconds=29)) is True
    assert yasno.outage_etags == [None]

    await services.fetch_schedule(yasno, repo, NOW + timedelta(seconds=30))
    assert yasno.outage_etags == [None, None]


async def test_fetch_schedule_reports_changed_days(repo: Repo) -> None:
    yasno = FakeYasno()
    await services.fetch_schedule(yasno, repo, NOW)
    before = await repo.get_schedule_day("57.1", TODAY)
    yasno.payload["57.1"]["today"]["slots"] = [
        {"start": 0, "end": 600, "type": "NotPlanned"},
        {"start": 600, "end": 720, "type": "Definite"},
        {"start": 720, "end": 1440, "type": "NotPlanned"},
    ]
    changes: list[tuple[ScheduleDay | None, ScheduleDay]] = []

    async def on_change(old: ScheduleDay | None, new: ScheduleDay) -> None:
        changes.append((old, new))

    await services.fetch_schedule(yasno, repo, NOW + timedelta(minutes=1), on_change)

    assert len(changes) == 1
    old, new = changes[0]
    assert old == before
    assert (new.group_key, new.day) == ("57.1", TODAY)
    assert await repo.get_schedule_day("57.1", TODAY) == new


async def test_fetch_schedule_freshness_is_real_time_across_the_dst_change(repo: Repo) -> None:
    await repo.record_source_ok(services.YASNO_SOURCE, BEFORE_DST_END)
    yasno = FakeYasno()

    assert await services.fetch_schedule(yasno, repo, AFTER_DST_END) is True

    assert yasno.outage_etags == [None]  # 2 min old, although the clock reads 58 min earlier


async def test_fetch_schedule_failure_keeps_stored_data(repo: Repo) -> None:
    yasno = FakeYasno()
    await services.fetch_schedule(yasno, repo, NOW)
    yasno.down = True

    assert await services.fetch_schedule(yasno, repo, NOW + timedelta(minutes=5)) is False

    assert await repo.get_schedule_day("57.1", TODAY) is not None
    assert (await repo.get_source_state(services.YASNO_SOURCE)).last_ok_at == NOW


# --- history of the forced fetch ----------------------------------------------

UPDATED_ON = datetime(2026, 10, 12, 17, 48, 14, tzinfo=UTC)  # every group's updatedOn


class UnusedMirror:
    async def fetch(self, now: datetime) -> dict[str, Any]:
        raise AssertionError("poll_yasno never asks the mirror")


async def no_posts(before: int | None) -> list[Any]:
    return []


async def test_fetch_schedule_records_every_version_with_its_updated_on(repo: Repo) -> None:
    changes: list[tuple[ScheduleDay | None, ScheduleDay]] = []

    async def on_change(old: ScheduleDay | None, new: ScheduleDay) -> None:
        changes.append((old, new))

    assert await services.fetch_schedule(FakeYasno(), repo, NOW, on_change) is True

    days = from_yasno(planned())
    versions = await repo.schedule_versions(source=services.YASNO_SOURCE)
    assert [v.day for v in versions] == days
    assert {v.source_updated_at for v in versions} == {UPDATED_ON}
    assert {v.source_updated_at.tzinfo for v in versions if v.source_updated_at} == {KYIV}
    assert {(v.seen_at, v.origin) for v in versions} == {(NOW, "live")}
    assert changes == [(None, day) for day in days]  # on_change runs as before


async def test_save_address_records_the_versions_of_its_forced_fetch(repo: Repo) -> None:
    await services.save_address(
        FakeYasno(), repo, CHAT, Resolved(PCHILKY, HOUSE_1, "57.1"), NOW, target=NEW
    )

    assert len(await repo.schedule_versions()) == len(from_yasno(planned()))


async def test_poll_after_a_forced_fetch_gets_a_304_and_loses_no_version(bot, repo: Repo) -> None:
    yasno = FakeYasno()
    await services.fetch_schedule(yasno, repo, NOW)  # stores the ETag "v1"
    recorded = await repo.schedule_versions()
    assert len(recorded) == len(from_yasno(planned()))
    pinned = PinnedManager(bot, repo)
    engine = Engine(
        repo=repo,
        yasno=yasno,
        mirror=UnusedMirror(),
        fetch_posts=no_posts,
        pinned=pinned,
        notifier=Notifier(bot, repo, pinned),
        clock=lambda: NOW,
    )

    await engine.poll_yasno(NOW + timedelta(minutes=2))

    assert yasno.outage_etags == [None, '"v1"']  # 304: the poll never sees that payload
    assert await repo.schedule_versions() == recorded

    yasno.etag = '"v2"'  # the same content under a new ETag
    await engine.poll_yasno(NOW + timedelta(minutes=4))

    assert yasno.outage_etags == [None, '"v1"', '"v1"']  # answered 200 this time
    assert await repo.schedule_versions() == recorded  # no duplicates
    # The poll's own write of that answer dedupes against the forced fetch's rows.
    later = NOW + timedelta(minutes=4)
    assert await repo.record_versions(from_yasno(planned()), later, UPDATED_ON) == 0


async def test_a_second_forced_fetch_with_the_same_answer_records_nothing(repo: Repo) -> None:
    yasno = FakeYasno()
    await services.fetch_schedule(yasno, repo, NOW)
    recorded = await repo.schedule_versions()

    assert await services.fetch_schedule(yasno, repo, NOW + services.FRESH_FOR) is True

    assert yasno.outage_etags == [None, None]  # fetched again, past FRESH_FOR
    assert await repo.schedule_versions() == recorded


async def test_a_forced_fetch_records_a_changed_day_once(repo: Repo) -> None:
    yasno = FakeYasno()
    await services.fetch_schedule(yasno, repo, NOW)
    count = len(await repo.schedule_versions())
    yasno.payload["57.1"]["today"]["slots"] = [{"start": 0, "end": 1440, "type": "Definite"}]
    later = NOW + timedelta(minutes=5)

    await services.fetch_schedule(yasno, repo, later)

    versions = await repo.schedule_versions()
    assert len(versions) == count + 1
    new = versions[-1]
    assert (new.day.group_key, new.day.day, new.seen_at) == ("57.1", TODAY, later)
    assert new.day.slots == (SlotState.OFF,) * 48


async def test_a_failed_forced_fetch_records_no_history(repo: Repo) -> None:
    yasno = FakeYasno()
    yasno.down = True

    assert await services.fetch_schedule(yasno, repo, NOW) is False

    assert await repo.history_counts() == (0, 0)


async def test_a_forced_fetch_after_poll_failures_records_one_source_up(repo: Repo) -> None:
    last_ok = NOW - timedelta(hours=1)
    await repo.record_source_ok(services.YASNO_SOURCE, last_ok)
    await repo.record_source_failure(services.YASNO_SOURCE, NOW - timedelta(minutes=4), "timeout")
    await repo.record_source_failure(services.YASNO_SOURCE, NOW - timedelta(minutes=2), "timeout")

    assert await services.fetch_schedule(FakeYasno(), repo, NOW) is True
    await services.fetch_schedule(FakeYasno(), repo, NOW + services.FRESH_FOR)  # still up

    ups = await repo.history_events(HistoryKind.SOURCE_UP)
    assert len(ups) == 1
    up = ups[0].event
    assert (up.source, up.at) == (services.YASNO_SOURCE, NOW)
    assert dict(up.payload) == {"failures": 2, "last_ok_at": last_ok.isoformat()}
    assert len(await repo.history_events(HistoryKind.SOURCE_DOWN)) == 1


async def test_forced_fetch_still_works_when_history_cannot_be_written(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db_path = tmp_path / "broken.db"
    changes: list[ScheduleDay] = []

    async def on_change(old: ScheduleDay | None, new: ScheduleDay) -> None:
        changes.append(new)

    async with Database(db_path) as db:
        repo = Repo(db)
        await db.conn.execute("DROP TABLE schedule_versions")
        await db.conn.commit()
        with caplog.at_level(logging.WARNING, logger="svitlo.storage.repo"):
            assert await services.fetch_schedule(FakeYasno(), repo, NOW, on_change) is True

        days = from_yasno(planned())
        assert changes == days
        assert await repo.get_schedule_day("57.1", TODAY) is not None
        assert (await repo.get_source_state(services.YASNO_SOURCE)).etag == '"v1"'
        with closing(sqlite3.connect(db_path)) as raw:  # committed, nothing rolled back
            assert raw.execute("SELECT COUNT(*) FROM schedule_days").fetchone() == (len(days),)
    assert "History not recorded" in caplog.text


async def test_reresolve_group_detects_a_change(repo: Repo) -> None:
    address = await store_address(repo, group="53.1", resolved_at=NOW - timedelta(hours=1))

    check = await services.reresolve_group(FakeYasno(), repo, address, NOW)

    assert check.status is GroupStatus.CHANGED
    assert (check.old_group, check.address.group_key) == ("53.1", "57.1")
    stored = await repo.get_address(CHAT, address.id)
    assert (stored.group_key, stored.resolved_at) == ("57.1", NOW)


async def test_reresolve_group_keeps_the_group_when_yasno_fails(repo: Repo) -> None:
    address = await store_address(repo, resolved_at=NOW - timedelta(hours=1))
    yasno = FakeYasno()
    yasno.down = True

    check = await services.reresolve_group(yasno, repo, address, NOW)

    assert check.status is GroupStatus.FAILED
    assert check.address == address


async def test_reresolve_group_when_yasno_no_longer_finds_the_house(repo: Repo) -> None:
    address = await store_address(repo, resolved_at=NOW - timedelta(hours=1))

    check = await services.reresolve_group(FakeYasno(houses={}), repo, address, NOW)

    assert check.status is GroupStatus.NOT_FOUND
    assert (await repo.get_address(CHAT, address.id)).group_key == "57.1"


async def test_reresolve_group_freshness_is_real_time_across_the_dst_change(repo: Repo) -> None:
    address = await store_address(repo, resolved_at=BEFORE_DST_END)
    yasno = FakeYasno()

    check = await services.reresolve_group(yasno, repo, address, AFTER_DST_END)

    assert check.status is GroupStatus.SAME  # looked up again: 2 min passed, not -58
    assert yasno.resolved == [(PCHILKY.label, "1", 450)]


async def test_reresolve_group_skips_a_fresh_lookup(repo: Repo) -> None:
    address = await store_address(repo, resolved_at=NOW - timedelta(seconds=10))
    yasno = FakeYasno()

    check = await services.reresolve_group(yasno, repo, address, NOW)

    assert check.status is GroupStatus.RECENT
    assert yasno.resolved == []


async def test_refresh_addresses_returns_the_schedule_to_show(bot, repo: Repo) -> None:
    await store_address(repo, resolved_at=NOW - timedelta(hours=1))
    yasno = FakeYasno()

    (result,) = await services.refresh_addresses(yasno, repo, CHAT, NOW)

    assert result.check.status is GroupStatus.SAME
    assert result.fresh is True
    assert (result.days.today.group_key, result.days.today.day) == ("57.1", TODAY)
    assert result.days.tomorrow is None  # WaitingForSchedule in the fixture
    assert result.days.fetched_at == NOW
    assert yasno.outage_etags == [None]
    assert bot.calls == []  # the handler sends the reply and pins it


@pytest.mark.parametrize(
    ("status", "shown"),
    [
        ("ScheduleApplies", True),
        ("NoOutages", True),
        ("WaitingForSchedule", False),
        ("EmergencyShutdowns", False),
    ],
)
async def test_refresh_addresses_shows_tomorrow_only_once_it_is_known(
    repo: Repo, status: str, shown: bool
) -> None:
    await store_address(repo, resolved_at=NOW - timedelta(hours=1))
    yasno = FakeYasno()
    tomorrow = yasno.payload["57.1"]["tomorrow"]
    tomorrow["status"] = status
    if status == "ScheduleApplies":
        tomorrow["slots"] = [
            {"start": 0, "end": 720, "type": "Definite"},
            {"start": 720, "end": 1440, "type": "NotPlanned"},
        ]

    (result,) = await services.refresh_addresses(yasno, repo, CHAT, NOW)

    assert (result.days.tomorrow is not None) is shown
    if shown:
        assert result.days.tomorrow.day == TOMORROW


async def test_refresh_addresses_uses_a_changed_group(repo: Repo) -> None:
    await store_address(repo, group="53.1", resolved_at=NOW - timedelta(hours=1))

    (result,) = await services.refresh_addresses(FakeYasno(), repo, CHAT, NOW)

    assert result.check.status is GroupStatus.CHANGED
    assert result.days.today.group_key == "57.1"


async def test_refresh_addresses_with_yasno_down_shows_stored_data(repo: Repo) -> None:
    await store_address(repo, resolved_at=NOW - timedelta(hours=1))
    stored = schedule("57.1", TODAY, DayStatus.SCHEDULE_APPLIES, off=range(30, 34))
    fetched_at = NOW - timedelta(hours=2)
    await repo.upsert_schedule_day(stored, fetched_at)
    yasno = FakeYasno()
    yasno.down = True

    (result,) = await services.refresh_addresses(yasno, repo, CHAT, NOW)

    assert result.fresh is False
    assert result.check.status is GroupStatus.FAILED
    assert result.days.today == stored
    assert result.days.fetched_at == fetched_at


async def test_refresh_addresses_without_any_data_shows_a_placeholder(repo: Repo) -> None:
    await store_address(repo, resolved_at=NOW - timedelta(hours=1))
    yasno = FakeYasno()
    yasno.down = True

    (result,) = await services.refresh_addresses(yasno, repo, CHAT, NOW)

    assert result.days.today.status is DayStatus.UNKNOWN
    assert result.days.fetched_at is None


async def test_refresh_addresses_shows_the_planned_schedule_of_an_emergency_day(repo: Repo) -> None:
    await store_address(repo, resolved_at=NOW - timedelta(hours=1))
    plan = schedule("57.1", TODAY, DayStatus.SCHEDULE_APPLIES, off=range(18, 25))
    await repo.upsert_planned_day(plan, "yasno", NOW - timedelta(hours=1))
    yasno = FakeYasno()
    yasno.payload["57.1"]["today"].update(status="EmergencyShutdowns", slots=[])

    (result,) = await services.refresh_addresses(yasno, repo, CHAT, NOW)

    assert result.days.today.status is DayStatus.EMERGENCY
    assert result.days.planned_today == plan


# --- «Обновить» with several addresses (v6) --------------------------------

HOUR_AGO = NOW - timedelta(hours=1)


def yasno_knowing_every_house() -> FakeYasno:
    """Groups for Пчілки 1, 10 and 11, so every re-check finds its address."""
    return FakeYasno(groups={(450, 20596): "57.1", (450, 20597): "57.1", (450, 20599): "57.1"})


async def test_refresh_addresses_puts_the_primary_last_and_fetches_once(repo: Repo) -> None:
    ids = [
        (await add(repo, house, resolved_at=HOUR_AGO, name=house)).id for house in ["1", "10", "11"]
    ]
    yasno = yasno_knowing_every_house()

    results = await services.refresh_addresses(yasno, repo, CHAT, NOW)

    assert [r.check.address.id for r in results] == ids[::-1]  # positions 3, 2, then 1
    assert yasno.outage_etags == [None]  # one forced fetch for the whole chat
    assert {r.fresh for r in results} == {True}
    assert len(yasno.resolved) == 3

    await repo.make_primary(CHAT, ids[2])
    again = await services.refresh_addresses(yasno, repo, CHAT, NOW)

    assert [r.check.address.id for r in again] == [ids[1], ids[0], ids[2]]
    assert yasno.outage_etags == [None]  # fetched less than 30 s ago


async def test_refresh_addresses_rechecks_only_addresses_resolved_over_30_s_ago(
    repo: Repo,
) -> None:
    old = await add(repo, "1", resolved_at=HOUR_AGO)
    recent = await add(repo, "10", name=WORK, group="53.1", resolved_at=NOW - timedelta(seconds=10))
    yasno = yasno_knowing_every_house()

    second, primary = await services.refresh_addresses(yasno, repo, CHAT, NOW)

    assert (second.check.address.id, second.check.status) == (recent.id, GroupStatus.RECENT)
    assert (primary.check.address.id, primary.check.status) == (old.id, GroupStatus.SAME)
    assert yasno.resolved == [(PCHILKY.label, "1", 450)]
    # Each address shows its own group's schedule.
    assert (second.days.today.group_key, primary.days.today.group_key) == ("53.1", "57.1")
    assert second.days.today.day == primary.days.today.day == TODAY


async def test_refresh_addresses_without_an_address_is_empty(repo: Repo) -> None:
    yasno = FakeYasno()

    assert await services.refresh_addresses(yasno, repo, CHAT, NOW) == []
    assert yasno.outage_etags == []


async def test_refresh_addresses_leaves_out_an_address_deleted_meanwhile(repo: Repo) -> None:
    primary = await add(repo, "1", resolved_at=HOUR_AGO)
    second = await add(repo, "10", name=WORK, resolved_at=HOUR_AGO)
    yasno = yasno_knowing_every_house()
    fetch = yasno.planned_outages

    async def deleted_during_the_fetch(etag: str | None) -> Any:
        await repo.delete_address(CHAT, second.id)
        return await fetch(etag)

    yasno.planned_outages = deleted_during_the_fetch  # type: ignore[method-assign]

    results = await services.refresh_addresses(yasno, repo, CHAT, NOW)

    assert [r.check.address.id for r in results] == [primary.id]
