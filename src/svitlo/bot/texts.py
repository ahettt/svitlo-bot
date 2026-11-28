"""All UI strings, in Ukrainian (uk) and Russian (ru) side by side.

Each language-dependent string is one `Tr(uk=..., ru=...)` attribute of `Texts`:
`Texts.X` gives that pair, and `t.X` on a catalog (`UK`, `RU` or `tx(lang)`) gives its
value in that language. Language-neutral values (marks, number formats, typed words) are
plain attributes, the same through both catalogs. A pair whose two values differ in
shape (placeholders, dict keys, tuple length) fails at import.

Messages use HTML parse mode: templates may contain tags, and callers fill the
placeholders with `html.escape`-d user and source text.
"""

from __future__ import annotations

import string
from collections import Counter
from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar, overload

if TYPE_CHECKING:
    from svitlo.lang import Lang

_FORMATTER = string.Formatter()


class Tr[T]:
    """One string, or one dict or tuple of strings, in both languages.

    A descriptor on `Texts`: read on the class it is the pair itself, read on a catalog it
    is that catalog's value. It refuses to be text on its own (`str`, f-strings), so a
    pair can never reach a user by mistake.
    """

    __slots__ = ("name", "ru", "uk")

    def __init__(self, *, uk: T, ru: T) -> None:
        self.uk = uk
        self.ru = ru
        self.name = ""

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name
        _check_pair(name, self.uk, self.ru)

    @overload
    def __get__(self, obj: None, owner: type | None = None) -> Tr[T]: ...

    @overload
    def __get__(self, obj: Texts, owner: type | None = None) -> T: ...

    def __get__(self, obj: Texts | None, owner: type | None = None) -> Tr[T] | T:
        if obj is None:
            return self
        return getattr(self, obj.lang)

    @property
    def variants(self) -> frozenset[str]:
        """Both values of a string, e.g. to match a reply button in either language."""
        if not isinstance(self.uk, str) or not isinstance(self.ru, str):
            raise TypeError(f"{self.name} is not a string, so it has no variants")
        return frozenset((self.uk, self.ru))

    def __repr__(self) -> str:
        return f"Tr({self.name}, uk={self.uk!r}, ru={self.ru!r})"

    def __str__(self) -> str:
        raise TypeError(f"{self.name} has two languages: read it through a Texts catalog")

    def __format__(self, format_spec: str) -> str:
        raise TypeError(f"{self.name} has two languages: read it through a Texts catalog")


def _check_pair(key: str, uk: object, ru: object) -> None:
    """Raise ValueError, naming `key`, unless both values have the same shape."""
    if type(uk) is not type(ru):
        raise ValueError(f"{key}: uk is a {type(uk).__name__}, ru is a {type(ru).__name__}")
    if isinstance(uk, str) and isinstance(ru, str):
        if _fields(uk) != _fields(ru):
            raise ValueError(f"{key}: the placeholders differ: uk {uk!r}, ru {ru!r}")
    elif isinstance(uk, Mapping) and isinstance(ru, Mapping):
        if uk.keys() != ru.keys():
            raise ValueError(f"{key}: the keys differ: uk {list(uk)}, ru {list(ru)}")
        for name in uk:
            _check_pair(f"{key}[{name!r}]", uk[name], ru[name])
    elif isinstance(uk, tuple) and isinstance(ru, tuple):
        if len(uk) != len(ru):
            raise ValueError(f"{key}: uk has {len(uk)} items, ru has {len(ru)}")
        for index, (one, other) in enumerate(zip(uk, ru, strict=True)):
            _check_pair(f"{key}[{index}]", one, other)


def _fields(template: str) -> Counter[tuple[str, str | None, str | None]]:
    """The placeholders of a template, as (field name, conversion, format spec) counts."""
    return Counter(
        (field, conversion, spec)
        for _, field, spec, conversion in _FORMATTER.parse(template)
        if field is not None
    )


class Texts:
    """The UI strings in one language: `t.X` is string X in `t.lang`.

    Compositions are written per language in the class body, where a name is still the
    raw `Tr`: `BANK_WHY.uk` / `BANK_WHY.ru`.
    """

    __slots__ = ("lang",)

    def __init__(self, lang: Lang) -> None:
        self.lang = lang

    # --- Schedule day (render.py) -------------------------------------------------

    MONTHS_GENITIVE = Tr(
        uk=(
            "січня",
            "лютого",
            "березня",
            "квітня",
            "травня",
            "червня",
            "липня",
            "серпня",
            "вересня",
            "жовтня",
            "листопада",
            "грудня",
        ),
        ru=(
            "января",
            "февраля",
            "марта",
            "апреля",
            "мая",
            "июня",
            "июля",
            "августа",
            "сентября",
            "октября",
            "ноября",
            "декабря",
        ),
    )
    DATE = "{day} {month}"
    DAY_TODAY = Tr(uk="Сьогодні, {date}", ru="Сегодня, {date}")
    DAY_TOMORROW = Tr(uk="Завтра, {date}", ru="Завтра, {date}")
    DAY_HEADER = Tr(
        uk="<b>📅 {when} · група {group}</b>",
        ru="<b>📅 {when} · группа {group}</b>",
    )
    ADDRESS_LINE = "📍 {address}"
    ADDRESS_LABEL = "{street}, {house}"

    # Default marks of the ranges: power on, outage, possible outage, no data. Users may
    # choose others (prefs.MARK_PRESETS or their own); {mark} below is always escaped.
    MARK_ON = "✅"
    MARK_OFF = "❌"
    MARK_POSSIBLE = "❔"
    MARK_UNKNOWN = "❓"

    # One line per run of equal half-hour slots; the whole day is shown, past included.
    # POSSIBLE lines carry no suffix (48 alternating runs must fit in ~1000 characters);
    # POSSIBLE_NOTE explains the possible mark once, under the ranges.
    RANGE = "{mark} {start}–{end}"
    # The default ✅ and ❌ lines, for code that quotes a range.
    RANGE_ON = RANGE.replace("{mark}", MARK_ON)
    RANGE_OFF = RANGE.replace("{mark}", MARK_OFF)
    # A range's length when the user shows durations: « (30 мин)», « (9 ч)», « (3,5 ч)».
    DURATION = " ({length})"
    LENGTH_MINUTES = Tr(uk="{minutes} хв", ru="{minutes} мин")
    # {hours} has a decimal comma.
    LENGTH_HOURS = Tr(uk="{hours} год", ru="{hours} ч")
    POSSIBLE_NOTE = Tr(uk="{mark} — можливе відключення", ru="{mark} — возможное отключение")
    # The outages-only view of a day without any.
    NO_OUTAGES_LINE = Tr(uk="{mark} Відключень немає", ru="{mark} Отключений нет")

    STATUS_WAITING = Tr(uk="⏳ Графік ще не опубліковано", ru="⏳ График ещё не опубликован")
    # YASNO suspends the schedule; the planned one follows under PLANNED_HEADING when known.
    STATUS_EMERGENCY = Tr(
        uk="🚨 Екстрені відключення — графік зараз не діє",
        ru="🚨 Экстренные отключения — график сейчас не действует",
    )
    PLANNED_HEADING = Tr(uk="Плановий графік:", ru="Плановый график:")
    STATUS_UNKNOWN = Tr(uk="❓ Немає даних про графік", ru="❓ Нет данных о графике")

    UPDATED_AT = Tr(uk="<i>Оновлено: {time}</i>", ru="<i>Обновлено: {time}</i>")
    # The pinned schedule message's heading once its own no longer fits (e.g. on a new day).
    PIN_HEADING_NEUTRAL = Tr(uk="📅 <b>Графік</b>", ru="📅 <b>График</b>")

    # --- Onboarding, address flow and «Обновить» (handlers) -----------------------

    BTN_REFRESH = Tr(uk="🔄 Оновити", ru="🔄 Обновить")
    BTN_CHANGE_ADDRESS = Tr(uk="📍 Змінити адресу", ru="📍 Изменить адрес")
    BTN_SETTINGS = Tr(uk="⚙️ Налаштування", ru="⚙️ Настройки")
    # The reply button of the address list (v6).
    BTN_ADDRESSES = Tr(uk="📍 Адреси", ru="📍 Адреса")
    # The reply button of the light check (v9, handlers/light.py), in place of 📊.
    BTN_LIGHT = Tr(uk="💡 Чи є світло?", ru="💡 Есть ли свет?")
    # Legacy: the reply button of v7's statistics, removed on 2026-10-24. No keyboard
    # shows it, but old clients' keyboards still send it until their next plain reply; it
    # opens the light check. The same word in both languages, a pair so that a filter can
    # match `.variants`.
    BTN_STATS = Tr(uk="📊 Статистика", ru="📊 Статистика")
    # Typed messages that open the light check, compared by their letters only, ignoring
    # case (handlers/common.Words), so BTN_LIGHT typed as text matches too.
    LIGHT_WORDS = (
        "свет",
        "світло",
        "есть ли свет",
        "чи є світло",
        "есть свет",
        "є світло",
        "light",
    )
    # Legacy: the typed words of v7's statistics; they open the light check now.
    LEGACY_STATS_WORDS = ("статистика", "stats")

    # The bot's command menu (set on startup), in display order.
    BOT_COMMANDS = Tr(
        uk={
            "start": "Почати й показати мої адреси",
            "settings": "Нагадування, графіки, тихі години, оформлення",
            "address": "Мої адреси",
            "light": "Чи є світло за моїми адресами",
            "language": "Мова інтерфейсу",
            "help": "Що вміє бот",
        },
        ru={
            "start": "Начать и показать мои адреса",
            "settings": "Напоминания, графики, тихие часы, оформление",
            "address": "Мои адреса",
            "light": "Есть ли свет по моим адресам",
            "language": "Язык интерфейса",
            "help": "Что умеет бот",
        },
    )

    START = Tr(
        uk=(
            "👋 Привіт! Я стежу за графіком відключень світла в Києві для ваших адрес: "
            "закріплюю графік на сьогодні й повідомляю про зміни."
        ),
        ru=(
            "👋 Привет! Я слежу за графиком отключений света в Киеве для ваших адресов: "
            "держу закреплённым график на сегодня и сообщаю об изменениях."
        ),
    )
    ASK_ADDRESS = Tr(
        uk="Введіть вулицю й номер будинку українською, наприклад: Пчілки 1",
        ru="Введите улицу и номер дома по-украински, например: Пчілки 1",
    )
    CURRENT_ADDRESS = Tr(
        uk=(
            "Ваша адреса: {address} · група {group}.\n"
            "Додати ще одну або змінити — кнопка «📍 Адреси»."
        ),
        ru=(
            "Ваш адрес: {address} · группа {group}.\n"
            "Добавить ещё один или изменить — кнопка «📍 Адреса»."
        ),
    )
    # /start with 2+ addresses; {items} is one menu.address_line per address, joined by "\n".
    CURRENT_ADDRESSES = Tr(
        uk="Ваші адреси:\n{items}\nКерувати ними — кнопка «📍 Адреси».",
        ru="Ваши адреса:\n{items}\nУправлять ими — кнопка «📍 Адреса».",
    )
    HELP = Tr(
        uk=(
            "Я стежу за графіком відключень світла в Києві для ваших адрес. Закріплене "
            "повідомлення кожної адреси показує її графік на сьогодні.\n"
            "Якщо ДТЕК зареєструє відключення за вашою адресою, я напишу.\n\n"
            "🔄 Оновити — свіжий графік кожної адреси на сьогодні й на завтра, якщо його "
            "вже опубліковано.\n"
            "📍 Адреси — додати адресу, перейменувати, змінити чи видалити (або команда "
            "/address).\n"
            "💡 Чи є світло? — чи є зараз світло за кожною адресою: дані ДТЕК разом із "
            "графіком (або команда /light, або напишіть «світло»).\n"
            "⚙️ Налаштування — нагадування, розсилка графіків, сповіщення, тихі години й "
            "оформлення (або команда /settings, або просто напишіть «налаштування»).\n"
            "🌐 /language — мова бота: українська чи російська (або напишіть «мова»)."
        ),
        ru=(
            "Я слежу за графиком отключений света в Киеве для ваших адресов. Закреплённое "
            "сообщение каждого адреса показывает его график на сегодня.\n"
            "Если ДТЭК зарегистрирует отключение по вашему адресу, я напишу.\n\n"
            "🔄 Обновить — свежий график каждого адреса на сегодня и на завтра, если он уже "
            "опубликован.\n"
            "📍 Адреса — добавить адрес, переименовать, изменить или удалить (или команда "
            "/address).\n"
            "💡 Есть ли свет? — есть ли сейчас свет по каждому адресу: данные ДТЭК вместе с "
            "графиком (или команда /light, или напишите «свет»).\n"
            "⚙️ Настройки — напоминания, рассылка графиков, оповещения, тихие часы и оформление "
            "(или команда /settings, или просто напишите «настройки»).\n"
            "🌐 /language — язык бота: украинский или русский (или напишите «язык»)."
        ),
    )
    OTHER_TEXT = Tr(
        uk="Свіжий графік — кнопка «🔄 Оновити», ваші адреси — «📍 Адреси».",
        ru="Свежий график — кнопка «🔄 Обновить», ваши адреса — «📍 Адреса».",
    )
    # Intros shown above ASK_ADDRESS (ask_address(intro=...)), never with the «Пчілки 1»
    # example themselves: ru values may not contain Ukrainian letters.
    ASK_ADDRESS_NEW = Tr(uk="➕ Нова адреса: {name}.", ru="➕ Новый адрес: {name}.")
    ASK_ADDRESS_EDIT = Tr(uk="📍 Нова адреса для «{name}».", ru="📍 Новый адрес для «{name}».")

    ADDRESS_NEEDED = Tr(uk="Спочатку вкажіть адресу.", ru="Сначала укажите адрес.")
    ADDRESS_NOT_UNDERSTOOD = Tr(uk="Адресу не розпізнано.", ru="Не понял адрес.")
    STREET_NOT_FOUND = Tr(
        uk=(
            "Вулицю не знайдено. Напишіть назву українською або спробуйте інше слово з назви, "
            "наприклад прізвище: «Пчілки 1»."
        ),
        ru=(
            "Не нашёл такую улицу. Напишите название по-украински или попробуйте другое слово "
            "из названия, например фамилию: «Пчілки 1»."
        ),
    )
    CHOOSE_STREET = Tr(
        uk="Оберіть вулицю. Якщо вашої немає в списку, напишіть назву точніше.",
        ru="Выберите улицу. Если вашей нет в списке, напишите название точнее.",
    )
    STREET_SUGGESTIONS = Tr(
        uk="«{query}» не знайдено. Можливо, ви мали на увазі:",
        ru="Не нашёл «{query}». Возможно, вы имели в виду:",
    )
    STREET_CHOSEN = Tr(uk="Вулиця: {street}", ru="Улица: {street}")
    ASK_HOUSE = Tr(
        uk="Вулиця: {street}\nТепер надішліть номер будинку, наприклад: 1 або 15А",
        ru="Улица: {street}\nТеперь отправьте номер дома, например: 1 или 15А",
    )
    CHOOSE_HOUSE = Tr(
        uk=(
            "Будинку «{house}» на {street} немає — оберіть будинок зі списку або надішліть номер "
            "ще раз."
        ),
        ru=(
            "На улице {street} нет дома «{house}» — выберите дом из списка или отправьте номер ещё "
            "раз."
        ),
    )
    HOUSE_CHOSEN = Tr(uk="Будинок: {house}", ru="Дом: {house}")
    HOUSE_NOT_FOUND = Tr(
        uk="Будинку «{house}» на {street} немає. Перевірте номер і надішліть його ще раз.",
        ru="На улице {street} нет дома «{house}». Проверьте номер и отправьте его ещё раз.",
    )
    GROUP_NOT_FOUND = Tr(
        uk=(
            "YASNO не знає групи для адреси {address}. Спробуйте інший номер будинку або іншу "
            "адресу."
        ),
        ru=(
            "YASNO не знает группу для адреса {address}. Попробуйте другой номер дома или другой "
            "адрес."
        ),
    )
    SOURCE_DOWN = Tr(
        uk="YASNO зараз не відповідає. Спробуйте ще раз за хвилину.",
        ru="YASNO сейчас не отвечает. Попробуйте ещё раз через минуту.",
    )
    STALE_CHOICE = Tr(
        uk="Цей список уже неактуальний. Надішліть адресу ще раз.",
        ru="Этот список уже неактуален. Отправьте адрес ещё раз.",
    )
    # Alerts (and messages) of the multi-address flows.
    ADDRESS_GONE = Tr(uk="Цієї адреси вже немає.", ru="Этого адреса уже нет.")
    # {count} is repo.MAX_ADDRESSES (5): «адрес/адресов» are full words next to it.
    ADDRESSES_FULL = Tr(
        uk="Можна зберегти не більше {count} адрес — видаліть одну, щоб додати іншу.",
        ru="Можно сохранить не больше {count} адресов — удалите один, чтобы добавить другой.",
    )
    # The same building cannot be saved twice.
    ADDRESS_DUPLICATE = Tr(
        uk="Цю адресу вже збережено як «{name}».",
        ru="Этот адрес уже сохранён как «{name}».",
    )
    STALE_LIST = Tr(
        uk="Цей список уже неактуальний. Відкрийте «📍 Адреси» ще раз.",
        ru="Этот список уже неактуален. Откройте «📍 Адреса» ещё раз.",
    )
    STALE_FLOW = Tr(
        uk="Це введення адреси вже неактуальне. Відкрийте «📍 Адреси» ще раз.",
        ru="Этот ввод адреса уже неактуален. Откройте «📍 Адреса» ещё раз.",
    )
    # A legacy bank button in a chat with 2+ addresses.
    CHOOSE_ADDRESS_FIRST = Tr(
        uk="У вас кілька адрес: оберіть потрібну в «📍 Адреси».",
        ru="У вас несколько адресов: выберите нужный в «📍 Адреса».",
    )

    ADDRESS_SAVED = Tr(
        uk="✅ Адресу збережено: {address}\nГрупа: <b>{group}</b>",
        ru="✅ Адрес сохранён: {address}\nГруппа: <b>{group}</b>",
    )
    # The confirmation when the chat has 2+ addresses.
    ADDRESS_SAVED_NAMED = Tr(
        uk="✅ Адресу «{name}» збережено: {address}\nГрупа: <b>{group}</b>",
        ru="✅ Адрес «{name}» сохранён: {address}\nГруппа: <b>{group}</b>",
    )

    # Bank of the Dnipro: emergency outages are sometimes announced for one bank only.
    BANK_NAMES = Tr(
        uk={"left": "лівий", "right": "правий"},
        ru={"left": "левый", "right": "правый"},
    )
    DISTRICT = Tr(uk="{names} р-н", ru="{names} р-н")
    DISTRICTS = Tr(uk="{names} р-ни", ru="{names} р-ны")
    BANK_DETECTED = Tr(uk="🗺 {districts}, {bank} берег", ru="🗺 {districts}, {bank} берег")
    BANK_SET = Tr(uk="🗺 Берег: {bank}", ru="🗺 Берег: {bank}")
    BANK_UNSET = Tr(
        uk=(
            "🗺 Берег не вказано. Про екстрені відключення на одному березі я напишу з позначкою, "
            "якого берега вони стосуються."
        ),
        ru=(
            "🗺 Берег не указан. Об экстренных отключениях на одном берегу я напишу "
            "с пометкой, к какому берегу они относятся."
        ),
    )
    BANK_WHY = Tr(
        uk="Екстрені відключення іноді оголошують лише для одного берега.",
        ru="Экстренные отключения иногда объявляют только для одного берега.",
    )
    BANK_SUGGESTED = Tr(
        uk="🗺 Схоже, це {bank} берег{districts}. Правильно?\n" + BANK_WHY.uk,
        ru="🗺 Похоже, это {bank} берег{districts}. Верно?\n" + BANK_WHY.ru,
    )
    BANK_SUGGESTED_DISTRICTS = " ({districts})"
    BANK_ASK = Tr(
        uk="🗺 Лівий чи правий берег?\n" + BANK_WHY.uk,
        ru="🗺 Левый или правый берег?\n" + BANK_WHY.ru,
    )
    BTN_BANK = Tr(
        uk={"left": "Лівий", "right": "Правий"},
        ru={"left": "Левый", "right": "Правый"},
    )
    BTN_BANK_YES = Tr(uk="✅ Так, {bank}", ru="✅ Да, {bank}")
    BTN_BANK_UNKNOWN = Tr(uk="Не знаю", ru="Не знаю")
    BTN_BANK_CHANGE = Tr(uk="Змінити берег", ru="Изменить берег")
    BANK_SAVED = Tr(uk="Збережено", ru="Сохранено")

    # «Обновить»
    GROUP_CHANGED = Tr(
        uk="🔁 Група вашої адреси змінилася: {old} → {new}",
        ru="🔁 Группа вашего адреса изменилась: {old} → {new}",
    )
    GROUP_NOT_CONFIRMED = Tr(
        uk=(
            "⚠️ YASNO більше не знаходить адресу {address}. Показано графік групи {group}; якщо "
            "адреса змінилася, змініть її в «📍 Адреси»."
        ),
        ru=(
            "⚠️ YASNO больше не находит адрес {address}. Показываю график группы {group}; "
            "если адрес изменился, измените его в «📍 Адреса»."
        ),
    )
    REFRESH_FAILED = Tr(
        uk="⚠️ Не вдалося отримати свіжі дані — показано останній збережений графік.",
        ru="⚠️ Не удалось получить свежие данные — показан последний сохранённый график.",
    )

    # --- Power status (bot/power.py): the «💡» answer and the pin line --------------------

    # DTEK's per-house record read together with the stored schedule (owner, 2026-10-24):
    # power is said only for fresh data, no record and the plan on now. Times are HH:MM,
    # or EMERGENCY_WHEN for a time on another day more than 12 h away. {until} is
    # POWER_UNTIL, or empty when the end of the current run of the plan is unknown; {eta}
    # is POWER_ETA, or empty when the record has no estimated end.
    POWER_UNTIL = " до {time}"
    POWER_ETA = Tr(uk=", орієнтовно до {time}", ru=", ориентировочно до {time}")
    # The reason of an open record by its class (emergency.dtek_house.OutageClass); a
    # stabilization record (a scheduled outage) has none.
    POWER_REASONS = Tr(
        uk={
            "accident": "аварія",
            "planned": "планові роботи",
            "emergency_city": "екстрені відключення",
            "other": "відключення",
        },
        ru={
            "accident": "авария",
            "planned": "плановые работы",
            "emergency_city": "экстренные отключения",
            "other": "отключение",
        },
    )
    # The lines that state DTEK's fresh answer end with POWER_FRESHNESS: DTEK's update
    # stamp, else when the bot last got an answer for the street.
    POWER_FRESHNESS = Tr(uk=" (ДТЕК, {time})", ru=" (ДТЭК, {time})")
    POWER_OUTAGE = Tr(
        uk="🔴 Світла немає — {reason}, з {start}{eta}",
        ru="🔴 Света нет — {reason}, с {start}{eta}",
    )
    POWER_STABILIZATION = Tr(
        uk="⚫ ДТЕК підтверджує: відключення за графіком{eta}",
        ru="⚫ ДТЭК подтверждает: отключение по графику{eta}",
    )
    # A record gone near or after its estimated end: it may come back with a new one.
    # {ended} is POWER_ENDED: capitalized in POWER_EXPIRED, which it starts, as given in
    # POWER_PIN_EXPIRED.
    POWER_ENDED = Tr(
        uk={"eta": "орієнтовний час ({time}) минув", "gone": "запис про відключення зник"},
        ru={
            "eta": "ориентировочное время ({time}) истекло",
            "gone": "запись об отключении пропала",
        },
    )
    POWER_EXPIRED = Tr(
        uk="❔ {ended}, закінчення ще не підтверджено",
        ru="❔ {ended}, окончание пока не подтверждено",
    )
    POWER_ON = Tr(uk="🟢 Світло є", ru="🟢 Свет есть")
    POWER_PLAN_OFF = Tr(
        uk="⚫ За графіком світла немає{until}", ru="⚫ По графику света нет{until}"
    )
    POWER_PLAN_POSSIBLE = Tr(
        uk="❔ За графіком можливе відключення{until}; аварій за адресою немає",
        ru="❔ По графику возможно отключение{until}; аварий по адресу нет",
    )
    # No record while no schedule is published for now: no claim that power is on.
    POWER_PLAN_UNKNOWN = Tr(
        uk="❔ ДТЕК не реєструє аварій за адресою, але даних про графік немає",
        ru="❔ ДТЭК не регистрирует аварий по адресу, но данных о графике нет",
    )
    POWER_EMERGENCY = Tr(
        uk="⚠️ Екстрені відключення: графік не діє; ДТЕК за адресою відключення не показує",
        ru=(
            "⚠️ Экстренные отключения: график не действует; ДТЭК по адресу отключения не показывает"
        ),
    )
    # Without a usable DTEK answer the line says why, and POWER_PLAN follows on its own line.
    POWER_UNKNOWN_HOUSE = Tr(uk="❔ ДТЕК не знає цього будинку", ru="❔ ДТЭК не знает этот дом")
    # DTEK keeps no status for the house (voluntarily, cek) and sends users to its ОСББ/ЖЕК.
    POWER_NOT_WATCHED = Tr(
        uk="❔ ДТЕК не показує стан цього будинку (ОСББ/ЖЕК)",
        ru="❔ ДТЭК не ведёт статус этого дома (ОСББ/ЖЭК)",
    )
    # No row: the house was never polled, or DTEK_HOUSE_ENABLED is off.
    POWER_NO_DATA = Tr(uk="❔ Немає даних ДТЕК", ru="❔ Нет данных ДТЭК")
    # No answer for the street for 30 minutes or more, with the time of its last data (DTEK's
    # stamp, else when it came): «time» for HH:MM, «date» when the time carries its date
    # (EMERGENCY_WHEN), «never» when the house was never answered with a usable value.
    POWER_STALE = Tr(
        uk={
            "time": "❔ Немає свіжих даних ДТЕК (останні — о {time})",
            "date": "❔ Немає свіжих даних ДТЕК (останні — {time})",
            "never": "❔ Немає свіжих даних ДТЕК",
        },
        ru={
            "time": "❔ Нет свежих данных ДТЭК (последние — в {time})",
            "date": "❔ Нет свежих данных ДТЭК (последние — {time})",
            "never": "❔ Нет свежих данных ДТЭК",
        },
    )
    # The plan now, keyed by schedule.model.SlotState, plus an emergency day.
    POWER_PLAN = Tr(
        uk={
            "on": "📅 За графіком відключень немає{until}",
            "off": "📅 За графіком світла немає{until}",
            "possible": "📅 За графіком можливе відключення{until}",
            "unknown": "📅 Немає даних про графік",
            "emergency": "📅 Екстрені відключення: графік не діє",
        },
        ru={
            "on": "📅 По графику отключений нет{until}",
            "off": "📅 По графику света нет{until}",
            "possible": "📅 По графику возможно отключение{until}",
            "unknown": "📅 Нет данных о графике",
            "emergency": "📅 Экстренные отключения: график не действует",
        },
    )
    # The pinned message's line while DTEK has an open record that is no stabilization
    # (power.MAX_PIN_UNITS at most); {reason} is POWER_REASONS, capitalized. No clock, so
    # it changes only with the record.
    POWER_PIN = Tr(
        uk="🔴 {reason} (ДТЕК): світла немає{eta}", ru="🔴 {reason} (ДТЭК): света нет{eta}"
    )
    POWER_PIN_EXPIRED = Tr(
        uk="❔ {reason} (ДТЕК): {ended}, закінчення ще не підтверджено",
        ru="❔ {reason} (ДТЭК): {ended}, окончание пока не подтверждено",
    )

    # --- Settings menu (bot/menu.py, handlers/settings.py) ------------------------

    # Typed messages that open the settings, compared by their letters only, ignoring case.
    SETTINGS_WORDS = (
        "настройки",
        "настройка",
        "меню",
        "menu",
        "settings",
        "налаштування",
        "параметры",
    )
    # Typed messages that open the language screen, compared the same way.
    LANGUAGE_WORDS = ("мова", "язык", "language")

    BTN_BACK = Tr(uk="← Назад", ru="← Назад")
    BTN_CHOSEN = "✓ {label}"
    VALUE_ON = Tr(uk="увімк.", ru="вкл")
    VALUE_OFF = Tr(uk="вимк.", ru="выкл")
    VALUE_YES = Tr(uk="так", ru="да")
    VALUE_NO = Tr(uk="ні", ru="нет")
    SETTINGS_SAVED = Tr(uk="Збережено", ru="Сохранено")
    SETTINGS_INVALID = Tr(
        uk="Такого варіанта немає. Відкрийте налаштування ще раз.",
        ru="Такого варианта нет. Откройте настройки ещё раз.",
    )
    SETTINGS_RESET = Tr(uk="Налаштування скинуто", ru="Настройки сброшены")
    # A button of the old one-screen settings was tapped.
    MENU_UPDATED = Tr(uk="Меню оновлено", ru="Меню обновилось")
    MENU_UNAVAILABLE = Tr(
        uk="Це меню вже недоступне. Відкрийте «⚙️ Налаштування» ще раз.",
        ru="Это меню уже недоступно. Откройте «⚙️ Настройки» ещё раз.",
    )
    BUTTON_OUTDATED = Tr(
        uk="Ця кнопка більше не працює. Відкрийте «⚙️ Налаштування» ще раз.",
        ru="Эта кнопка больше не работает. Откройте «⚙️ Настройки» ещё раз.",
    )

    # The main screen: one summary line per section, then a button per section.
    MENU_MAIN = Tr(uk="⚙️ <b>Налаштування</b>\n\n{summary}", ru="⚙️ <b>Настройки</b>\n\n{summary}")
    SUMMARY_REMIND = Tr(uk="⏰ Нагадування: {value}", ru="⏰ Напоминания: {value}")
    SUMMARY_SCHEDULE = Tr(uk="📅 Графіки: {value}", ru="📅 Графики: {value}")
    SUMMARY_ALERTS = Tr(
        uk="🚨 Екстрені та аварії: {value}",
        ru="🚨 Экстренные и аварии: {value}",
    )
    SUMMARY_QUIET = Tr(uk="🌙 Тихі години: {value}", ru="🌙 Тихие часы: {value}")
    SUMMARY_LOOK = Tr(uk="🎨 Оформлення: {value}", ru="🎨 Оформление: {value}")
    SUMMARY_ADDRESS = Tr(uk="📍 Адреса: {value}", ru="📍 Адрес: {value}")
    SUMMARY_LANGUAGE = Tr(uk="🌐 Мова: {value}", ru="🌐 Язык: {value}")
    SUMMARY_REMIND_BOTH = Tr(
        uk="за {minutes} хв до відключення та до увімкнення",
        ru="за {minutes} мин до отключения и до включения",
    )
    SUMMARY_REMIND_OFF = Tr(
        uk="за {minutes} хв до відключення",
        ru="за {minutes} мин до отключения",
    )
    SUMMARY_REMIND_ON = Tr(
        uk="за {minutes} хв до увімкнення",
        ru="за {minutes} мин до включения",
    )
    SUMMARY_REMIND_SPLIT = Tr(
        uk="за {off} хв до відключення, за {on} хв до увімкнення",
        ru="за {off} мин до отключения, за {on} мин до включения",
    )
    SUMMARY_SCHEDULED = Tr(uk="за часом ({times})", ru="по времени ({times})")
    SUMMARY_ALERTS_ALL = Tr(uk="усі увімк.", ru="все вкл")
    # In the order of the toggles.
    ALERT_NAMES = Tr(
        uk=("екстрені", "аварії в районі", "аварії по місту"),
        ru=("экстренные", "аварии в районе", "аварии по городу"),
    )
    SUMMARY_QUIET_LOUD = Tr(
        uk="{window}, екстрені зі звуком",
        ru="{window}, экстренные со звуком",
    )
    SUMMARY_DURATIONS = Tr(uk="тривалість {value}", ru="длительность {value}")
    SUMMARY_ADDRESS_VALUE = Tr(
        uk="{address} · група {group}",
        ru="{address} · группа {group}",
    )
    ADDRESS_NONE = Tr(uk="не вказано", ru="не указан")
    BTN_SECTION_REMIND = Tr(uk="⏰ Нагадування", ru="⏰ Напоминания")
    BTN_SECTION_SCHEDULE = Tr(uk="📅 Графіки", ru="📅 Графики")
    BTN_SECTION_ALERTS = Tr(uk="🚨 Екстрені та аварії", ru="🚨 Экстренные и аварии")
    BTN_SECTION_QUIET = Tr(uk="🌙 Тихі години", ru="🌙 Тихие часы")
    BTN_SECTION_LOOK = Tr(uk="🎨 Оформлення", ru="🎨 Оформление")
    # Bilingual, so a user who cannot read the current language still finds the switch.
    BTN_SECTION_LANGUAGE = "🌐 Мова / Язык"
    BTN_RESET = Tr(uk="♻️ Скинути", ru="♻️ Сбросить")
    BTN_CLOSE = Tr(uk="✖️ Закрити", ru="✖️ Закрыть")

    # ⏰ Reminders. {mark} is the user's possible-outage mark.
    MENU_REMIND = Tr(
        uk=(
            "⏰ <b>Нагадування</b>\n\n"
            "За скільки хвилин нагадати перед відключенням світла й перед його увімкненням."
        ),
        ru=(
            "⏰ <b>Напоминания</b>\n\n"
            "За сколько минут напомнить перед отключением света и перед его включением."
        ),
    )
    REMIND_MINUTES = Tr(uk="{minutes} хв", ru="{minutes} мин")
    REMIND_NONE = Tr(uk="не нагадувати", ru="не напоминать")
    BTN_REMIND_OFF_PICK = Tr(
        uk="Перед відключенням: {value} ›",
        ru="Перед отключением: {value} ›",
    )
    BTN_REMIND_ON_PICK = Tr(uk="Перед увімкненням: {value} ›", ru="Перед включением: {value} ›")
    BTN_REMIND_POSSIBLE = Tr(
        uk="Про можливі {mark}: {value}",
        ru="О возможных {mark}: {value}",
    )
    MENU_REMIND_PICK = Tr(
        uk={
            "off": "⏰ <b>Перед відключенням</b>\n\nЗа скільки хвилин до відключення нагадати?",
            "on": "⏰ <b>Перед увімкненням</b>\n\nЗа скільки хвилин до увімкнення нагадати?",
        },
        ru={
            "off": "⏰ <b>Перед отключением</b>\n\nЗа сколько минут до отключения напомнить?",
            "on": "⏰ <b>Перед включением</b>\n\nЗа сколько минут до включения напомнить?",
        },
    )
    BTN_REMIND_NONE = Tr(uk="Не нагадувати", ru="Не напоминать")
    BTN_CUSTOM = Tr(uk="✏️ Своє", ru="✏️ Своё")
    BTN_CUSTOM_VALUE = Tr(uk="✏️ Своє: {value}", ru="✏️ Своё: {value}")

    # 📅 Schedule messages
    MENU_SCHEDULE = Tr(
        uk="📅 <b>Графіки</b>\n\nЯк і коли надсилати графік. Кнопка «🔄 Оновити» працює завжди.",
        ru=(
            "📅 <b>Графики</b>\n\nКак и когда присылать график. Кнопка «🔄 Обновить» работает "
            "всегда."
        ),
    )
    MODE_NAMES = Tr(
        uk={"instant": "одразу", "scheduled": "за часом", "off": "вимк."},
        ru={"instant": "сразу", "scheduled": "по времени", "off": "выкл"},
    )
    TOMORROW_NAMES = Tr(
        uk={"instant": "одразу", "digest": "у розсилці", "off": "не надсилати"},
        ru={"instant": "сразу", "digest": "в рассылку", "off": "не присылать"},
    )
    TIMES_NONE = Tr(uk="не вибрано", ru="не выбрано")
    BTN_SCHEDULE_MODE = Tr(uk="Як надсилати: {value} ›", ru="Как присылать: {value} ›")
    BTN_SCHEDULE_TIMES = Tr(
        uk="🕐 Час розсилки: {value} ›",
        ru="🕐 Время рассылки: {value} ›",
    )
    BTN_SCHEDULE_TOMORROW = Tr(
        uk="Графік на завтра: {value} ›",
        ru="График на завтра: {value} ›",
    )
    BTN_SCHEDULE_TODAY = Tr(
        uk="Зміни на сьогодні: {value}",
        ru="Изменения на сегодня: {value}",
    )
    BTN_SCHEDULE_POSSIBLE = Tr(uk="Можливі {mark}: {value}", ru="Возможные {mark}: {value}")
    VALUE_SHOW = Tr(uk="показувати", ru="показывать")
    VALUE_HIDE = Tr(uk="приховувати", ru="скрывать")
    BTN_ONLY_SCHEDULED = Tr(uk="🕐 Лише за розкладом", ru="🕐 Только по расписанию")
    MENU_MODE = Tr(
        uk=(
            "📅 <b>Як надсилати графіки</b>\n\n"
            "<b>Одразу</b> — коли графік змінюється.\n"
            "<b>За часом</b> — ще й у вибраний час, до 6 разів на день. Щоб графік надходив лише "
            "за часом, натисніть «🕐 Лише за розкладом».\n"
            "<b>Вимк.</b> — графіки не надходять; закріплене повідомлення й «🔄 Оновити» працюють."
        ),
        ru=(
            "📅 <b>Как присылать графики</b>\n\n"
            "<b>Сразу</b> — когда график меняется.\n"
            "<b>По времени</b> — ещё и в выбранное время, до 6 раз в день. Чтобы график приходил "
            "только по времени, нажмите «🕐 Только по расписанию».\n"
            "<b>Выкл</b> — графики не приходят; закреплённое сообщение и «🔄 Обновить» работают."
        ),
    )
    BTN_MODE = Tr(
        uk={"instant": "Одразу", "scheduled": "За часом", "off": "Вимк."},
        ru={"instant": "Сразу", "scheduled": "По времени", "off": "Выкл"},
    )
    MENU_TIMES = Tr(
        uk=(
            "🕐 <b>Час розсилки</b>\n\n"
            "У цей час (за київським часом) надійде графік. Можна вибрати до {count} разів на "
            "день; ❌ прибирає час."
        ),
        ru=(
            "🕐 <b>Время рассылки</b>\n\n"
            "В это время (по Киеву) придёт график. Можно выбрать до {count} раз в день; "
            "❌ убирает время."
        ),
    )
    TIMES_EMPTY = Tr(uk="Час ще не вибрано.", ru="Время пока не выбрано.")
    TIMES_INACTIVE = Tr(
        uk="Розсилка працює, лише коли в «Як надсилати» вибрано «За часом».",
        ru="Рассылка придёт, когда в «Как присылать» выбрано «По времени».",
    )
    TIMES_FULL = Tr(
        uk="Можна не більше {count} разів на день — приберіть один час, щоб додати інший.",
        ru="Можно не больше {count} раз в день — уберите одно время, чтобы добавить другое.",
    )
    BTN_TIME_REMOVE = "❌ {time}"
    BTN_TIME_ADD = Tr(uk="➕ Додати", ru="➕ Добавить")
    BTN_TIME_TYPE = Tr(uk="✏️ Ввести час", ru="✏️ Ввести время")
    MENU_HOURS = Tr(
        uk="🕐 <b>Час розсилки</b>\n\nОберіть годину:",
        ru="🕐 <b>Время рассылки</b>\n\nВыберите час:",
    )
    MENU_MINUTES = Tr(
        uk="🕐 <b>Час розсилки</b>\n\nОберіть час:",
        ru="🕐 <b>Время рассылки</b>\n\nВыберите время:",
    )
    MENU_TOMORROW = Tr(
        uk=(
            "📅 <b>Графік на завтра</b>\n\n"
            "<b>Одразу</b> — щойно його опублікують (зазвичай між 20:00 і 21:45) і після кожної "
            "зміни.\n"
            "<b>У розсилці</b> — разом із розсилкою за часом. Оберіть для неї пізній час, "
            "наприклад 21:30 або 22:00, коли графік на завтра вже опубліковано.\n"
            "<b>Не надсилати</b> — графік на завтра не надходить."
        ),
        ru=(
            "📅 <b>График на завтра</b>\n\n"
            "<b>Сразу</b> — как только его опубликуют (обычно в 20:00–21:45) и при каждом "
            "изменении.\n"
            "<b>В рассылку</b> — вместе с рассылкой по времени. Выберите для неё позднее время, "
            "например 21:30 или 22:00, когда график на завтра уже опубликован.\n"
            "<b>Не присылать</b> — график на завтра не приходит."
        ),
    )
    TOMORROW_INSTANT_FOR_NOW = Tr(
        uk="Поки розсилка за часом вимкнена, графік на завтра надходить одразу.",
        ru="Пока рассылка по времени не включена, график на завтра приходит сразу.",
    )
    BTN_TOMORROW = Tr(
        uk={"instant": "Одразу", "digest": "У розсилці", "off": "Не надсилати"},
        ru={"instant": "Сразу", "digest": "В рассылку", "off": "Не присылать"},
    )

    # 🚨 Emergencies and accidents
    MENU_ALERTS = Tr(
        uk=(
            "🚨 <b>Екстрені та аварії</b>\n\n"
            "<b>Екстрені</b> — коли графіки не діють у Києві, на вашому березі або для вашої "
            "групи.\n"
            "<b>Аварії в районі</b> — аварійні відключення у вашому районі.\n"
            "<b>Аварії по місту</b> — аварійні відключення в усіх районах Києва."
        ),
        ru=(
            "🚨 <b>Экстренные и аварии</b>\n\n"
            "<b>Экстренные</b> — когда графики не действуют в Киеве, на вашем берегу или для вашей "
            "группы.\n"
            "<b>Аварии в районе</b> — аварийные отключения в вашем районе.\n"
            "<b>Аварии по городу</b> — аварийные отключения во всех районах Киева."
        ),
    )
    BTN_ALERT_EMERGENCY = Tr(uk="🚨 Екстрені: {value}", ru="🚨 Экстренные: {value}")
    BTN_ALERT_DISTRICT = Tr(uk="⚠️ Аварії в районі: {value}", ru="⚠️ Аварии в районе: {value}")
    BTN_ALERT_CITY = Tr(uk="⚠️ Аварії по місту: {value}", ru="⚠️ Аварии по городу: {value}")

    # 🌙 Quiet hours
    QUIET_OFF = Tr(uk="вимкнено", ru="выкл")
    QUIET_WINDOW = "{start}–{end}"
    MENU_QUIET = Tr(
        uk=(
            "🌙 <b>Тихі години</b>\n\n"
            "У тихі години повідомлення надходять без звуку. Зараз: <b>{quiet}</b>."
        ),
        ru=(
            "🌙 <b>Тихие часы</b>\n\nВ тихие часы сообщения приходят без звука. Сейчас: "
            "<b>{quiet}</b>."
        ),
    )
    QUIET_SOUND_HINT = Tr(
        uk=(
            "«Екстрені зі звуком»: повідомлення про початок екстрених відключень і про аварії "
            "надходитимуть зі звуком навіть у тихі години."
        ),
        ru=(
            "«Экстренные со звуком»: о начале экстренных отключений и об авариях телефон зазвенит "
            "и в тихие часы."
        ),
    )
    BTN_QUIET = Tr(
        uk={
            "off": "Вимк.",
            "22-07": "22–07",
            "23-07": "23–07",
            "23-08": "23–08",
            "00-08": "00–08",
        },
        ru={"off": "Выкл", "22-07": "22–07", "23-07": "23–07", "23-08": "23–08", "00-08": "00–08"},
    )
    BTN_QUIET_CUSTOM = Tr(uk="✏️ Свій час", ru="✏️ Своё время")
    BTN_QUIET_CUSTOM_VALUE = Tr(uk="✏️ Свій: {window}", ru="✏️ Своё: {window}")
    BTN_QUIET_SOUND = Tr(
        uk="🔔 Екстрені зі звуком: {value}",
        ru="🔔 Экстренные со звуком: {value}",
    )
    MENU_QUIET_START = Tr(
        uk=(
            "🌙 <b>Тихі години</b>\n\n"
            "З якої години? Щоб указати час із хвилинами, натисніть «✏️ Ввести час»."
        ),
        ru=(
            "🌙 <b>Тихие часы</b>\n\nС какого часа? Время с минутами можно написать: «✏️ Ввести "
            "время»."
        ),
    )
    MENU_QUIET_END = Tr(
        uk="🌙 <b>Тихі години з {start}</b>\n\nДо якої години?",
        ru="🌙 <b>Тихие часы с {start}</b>\n\nДо какого часа?",
    )

    # 🎨 Look. {preview} is a rendered sample day.
    MENU_LOOK = Tr(
        uk="🎨 <b>Оформлення</b>\n\nГрафік матиме такий вигляд:\n\n{preview}",
        ru="🎨 <b>Оформление</b>\n\nТак выглядит график:\n\n{preview}",
    )
    VIEW_NAMES = Tr(
        uk={"day": "цілий день", "outages": "лише відключення"},
        ru={"day": "весь день", "outages": "только отключения"},
    )
    DURATION_NAMES = Tr(
        uk={"off": "вимк.", "outages": "для відключень", "all": "для всіх проміжків"},
        ru={"off": "выкл", "outages": "у отключений", "all": "у всех"},
    )
    BTN_LOOK_MARKS = Tr(uk="Значки: {marks} ›", ru="Значки: {marks} ›")
    BTN_LOOK_VIEW = Tr(uk="Вигляд: {value}", ru="Вид: {value}")
    BTN_LOOK_DURATIONS = Tr(uk="Тривалість: {value}", ru="Длительность: {value}")
    MENU_MARKS = Tr(
        uk=(
            "🎨 <b>Значки</b>\n\n"
            "Світло є, відключення й можливе відключення. Оберіть набір або надішліть свої емодзі: "
            "«✏️ Свої»."
        ),
        ru=(
            "🎨 <b>Значки</b>\n\n"
            "Свет есть, отключение и возможное отключение. Выберите набор или пришлите свои "
            "эмодзи: «✏️ Свои»."
        ),
    )
    BTN_MARKS_CUSTOM = Tr(uk="✏️ Свої", ru="✏️ Свои")
    BTN_MARKS_CUSTOM_VALUE = Tr(uk="✏️ Свої: {marks}", ru="✏️ Свои: {marks}")

    # 🗺 The bank of an address (the 📍 Адреса screens reuse these)
    BANK_NONE = Tr(uk="не вказано", ru="не указан")
    BTN_ADDRESS_SET = Tr(uk="✏️ Вказати адресу", ru="✏️ Указать адрес")
    BTN_ADDRESS_BANK = Tr(uk="🗺 Берег: {bank} ›", ru="🗺 Берег: {bank} ›")
    MENU_BANK = Tr(
        uk="🗺 <b>Берег</b>\n\nНа якому березі ваша адреса? " + BANK_WHY.uk,
        ru="🗺 <b>Берег</b>\n\nНа каком берегу ваш адрес? " + BANK_WHY.ru,
    )

    # 📍 Addresses (v6). A name is the user's own text: render.address_name in buttons,
    # render.address_name_html (escaped) in messages, so {name} below is HTML-safe.
    ADDRESS_NAME_DEFAULT = Tr(uk="🏠 Дім", ru="🏠 Дом")  # an address whose stored name is NULL
    # The first line of a message about one of 2+ addresses (render.tagged).
    ADDRESS_TAG = "<b>{name}</b>"
    PRIMARY_MARK = "⭐"  # after the primary's list line and list button, with 2+ addresses
    SUMMARY_ADDRESSES = Tr(uk="📍 Адреси: {value}", ru="📍 Адреса: {value}")  # MAIN, 2+
    MENU_ADDRESSES = Tr(
        uk="📍 <b>Адреси ({count} з {limit})</b>\n\n{items}",
        ru="📍 <b>Адреса ({count} из {limit})</b>\n\n{items}",
    )
    MENU_ADDRESSES_EMPTY = Tr(
        uk="📍 <b>Адреси</b>\n\nАдресу ще не вказано.",
        ru="📍 <b>Адреса</b>\n\nАдрес ещё не указан.",
    )
    # A line of the list and of /start; {address} is ADDRESS_LABEL, escaped.
    ADDRESS_ITEM = Tr(
        uk="<b>{name}</b> — {address} · група {group}",
        ru="<b>{name}</b> — {address} · группа {group}",
    )
    ADDRESS_ITEM_MUTED = "{item} 🔕"
    # Inline button text is not HTML: {name} is render.address_name.
    BTN_ADDRESS_OPEN = "{name} ›"
    BTN_ADDRESS_OPEN_MUTED = "{name} 🔕 ›"
    BTN_ADDRESS_ADD = Tr(uk="➕ Додати адресу", ru="➕ Добавить адрес")
    MENU_ADDRESS_CARD = Tr(
        uk="<b>{name}</b>\n\n📍 {address}\nГрупа: <b>{group}</b>\n🗺 Берег: {bank}",
        ru="<b>{name}</b>\n\n📍 {address}\nГруппа: <b>{group}</b>\n🗺 Берег: {bank}",
    )
    # Notifications off silence every message about the address; its pin still updates.
    ADDRESS_MUTED_NOTE = Tr(
        uk="🔕 Сповіщення про цю адресу вимкнено, але її закріплений графік оновлюється.",
        ru="🔕 Уведомления об этом адресе выключены, но его закреплённый график обновляется.",
    )
    ADDRESS_PRIMARY_NOTE = Tr(uk="⭐ Основна адреса", ru="⭐ Основной адрес")  # 2+ addresses
    BTN_ADDRESS_RENAME = Tr(uk="✏️ Назва ›", ru="✏️ Название ›")
    BTN_ADDRESS_NOTIFY = Tr(uk="🔔 Сповіщення: {value}", ru="🔔 Уведомления: {value}")
    BTN_ADDRESS_PIN = Tr(uk="📌 Закріплювати: {value}", ru="📌 Закреплять: {value}")
    BTN_ADDRESS_PRIMARY = Tr(uk="⭐ Зробити основною", ru="⭐ Сделать основным")
    BTN_ADDRESS_DELETE = Tr(uk="🗑 Видалити ›", ru="🗑 Удалить ›")
    # «24» is literal (inputs.MAX_NAME_CHARS): the menu formats only {min}, {max}, {count}.
    # Renaming an address (under its tag), and again after every refusal.
    NAME_PROMPT = Tr(
        uk="✏️ Напишіть нову назву адреси, до 24 символів. Наприклад: 🏢 Офіс",
        ru="✏️ Напишите новое название адреса, до 24 символов. Например: 🏢 Офис",
    )
    # The name of a second or later address.
    NAME_PROMPT_NEW = Tr(
        uk=(
            "➕ <b>Нова адреса</b>\n\n"
            "Як її назвати? Напишіть назву, до 24 символів. Наприклад: 💼 Робота"
        ),
        ru=(
            "➕ <b>Новый адрес</b>\n\n"
            "Как его назвать? Напишите название, до 24 символов. Например: 💼 Работа"
        ),
    )
    # Deleting an address only unpins its message.
    MENU_ADDRESS_DELETE = Tr(
        uk=(
            "🗑 <b>Видалити «{name}»?</b>\n\n"
            "Закріплений графік цієї адреси буде відкріплено, повідомлення залишаться в чаті."
        ),
        ru=(
            "🗑 <b>Удалить «{name}»?</b>\n\n"
            "Закреплённый график этого адреса открепится, сообщения останутся в чате."
        ),
    )
    # The last address may be deleted too, after this confirmation.
    MENU_ADDRESS_DELETE_LAST = Tr(
        uk=(
            "🗑 <b>Видалити «{name}»?</b>\n\n"
            "Це ваша остання адреса: графіки й сповіщення не надходитимуть, доки ви не вкажете "
            "нову. Закріплений графік буде відкріплено, повідомлення залишаться в чаті."
        ),
        ru=(
            "🗑 <b>Удалить «{name}»?</b>\n\n"
            "Это ваш последний адрес: графики и уведомления не будут приходить, пока вы не "
            "укажете новый. Закреплённый график открепится, сообщения останутся в чате."
        ),
    )
    BTN_ADDRESS_DELETE_CONFIRM = Tr(uk="🗑 Так, видалити", ru="🗑 Да, удалить")
    # An alert, a message, and INPUT_ERROR["taken"].
    NAME_TAKEN = Tr(
        uk="Таку назву вже має інша адреса.",
        ru="Такое название уже есть у другого адреса.",
    )
    ADDRESS_DELETED = Tr(uk="Адресу видалено", ru="Адрес удалён")  # toast
    ADDRESS_PRIMARY_SET = Tr(uk="Тепер це основна адреса", ru="Теперь это основной адрес")

    # ♻️ Reset
    MENU_RESET = Tr(
        uk=(
            "♻️ <b>Скинути налаштування?</b>\n\nНагадування, розсилка, сповіщення, тихі години й "
            "оформлення стануть такими, як на початку. Адреси й мова залишаться."
        ),
        ru=(
            "♻️ <b>Сбросить настройки?</b>\n\nНапоминания, рассылка, оповещения, тихие часы и "
            "оформление станут как в начале. Адреса и язык останутся."
        ),
    )
    BTN_RESET_CONFIRM = Tr(uk="♻️ Так, скинути", ru="♻️ Да, сбросить")

    # 🌐 Language. The screen is bilingual and each language is named in itself, with no
    # flags, so it reads the same whichever language is current.
    MENU_LANGUAGE = "🌐 <b>Мова / Язык</b>\n\nОберіть мову інтерфейсу.\nВыберите язык интерфейса."
    LANG_NAMES: ClassVar[Mapping[str, str]] = MappingProxyType(
        {"uk": "Українська", "ru": "Русский"}
    )
    # Sent with the reply keyboard of the new language after a switch.
    LANGUAGE_CHANGED = Tr(uk="✅ Мову змінено: українська.", ru="✅ Язык изменён: русский.")

    # Typed values, keyed by bot.menu.Input; {min}, {max} and {count} are the limits.
    INPUT_PROMPT = Tr(
        uk={
            "roff": (
                "✏️ Напишіть, за скільки хвилин до відключення нагадати: число від {min} до {max}, "
                "наприклад 20."
            ),
            "ron": (
                "✏️ Напишіть, за скільки хвилин до увімкнення нагадати: число від {min} до {max}, "
                "наприклад 20."
            ),
            "time": "✏️ Напишіть час за київським часом, наприклад 7:30 або 21:00.",
            "quiet": "✏️ Напишіть початок і кінець тихих годин, наприклад 23:30-7:00.",
            "marks": (
                "✏️ Надішліть 2 або 3 емодзі: світло є, відключення і, якщо хочете, можливе "
                "відключення. Наприклад: 🟢 🔴 🟡"
            ),
        },
        ru={
            "roff": (
                "✏️ Напишите, за сколько минут до отключения напомнить: число от {min} до {max}, "
                "например 20."
            ),
            "ron": (
                "✏️ Напишите, за сколько минут до включения напомнить: число от {min} до {max}, "
                "например 20."
            ),
            "time": "✏️ Напишите время по Киеву, например 7:30 или 21:00.",
            "quiet": "✏️ Напишите начало и конец тихих часов, например 23:30-7:00.",
            "marks": (
                "✏️ Пришлите 2 или 3 эмодзи: свет есть, отключение и, если хотите, возможное "
                "отключение. Например: 🟢 🔴 🟡"
            ),
        },
    )
    # Why typed text was refused, keyed by bot.inputs.InputError and bot.menu.Problem.
    INPUT_ERROR = Tr(
        uk={
            "not_number": "Число не розпізнано.",
            "out_of_range": "Можна від {min} до {max} хвилин.",
            "not_emoji": "Потрібні емодзі, наприклад 🟢 🔴.",
            "count": "Потрібно 2 або 3 емодзі.",
            "duplicate": "Значки мають бути різними.",
            "too_long": "Кожен значок — одне емодзі.",
            "not_time": "Час не розпізнано.",
            "full": TIMES_FULL.uk,
            "same": "Початок і кінець мають бути різними.",
            "name_long": "Назва — від 1 до 24 символів.",
            "name_chars": "Назва не може містити &lt;, &gt;, &amp; і переноси рядків.",
            "taken": NAME_TAKEN.uk,
        },
        ru={
            "not_number": "Не понял число.",
            "out_of_range": "Можно от {min} до {max} минут.",
            "not_emoji": "Нужны эмодзи, например 🟢 🔴.",
            "count": "Нужно 2 или 3 эмодзи.",
            "duplicate": "Значки должны быть разными.",
            "too_long": "Каждый значок — одно эмодзи.",
            "not_time": "Не понял время.",
            "full": TIMES_FULL.ru,
            "same": "Начало и конец должны быть разными.",
            "name_long": "Название — от 1 до 24 символов.",
            "name_chars": "Название не может содержать &lt;, &gt;, &amp; и переносы строк.",
            "taken": NAME_TAKEN.ru,
        },
    )
    INPUT_FAILED = "⚠️ {error}\n\n{prompt}"
    INPUT_SAVED = Tr(uk="✅ Збережено", ru="✅ Сохранено")

    # --- Notifications (engine/notifier.py) ---------------------------------------

    # Headings of schedule messages: the user's schedule follows them (today, then tomorrow
    # once published), and the message is pinned with its heading kept until midnight.
    TODAY_CHANGED = Tr(
        uk="⚡ <b>Графік на сьогодні змінився</b>",
        ru="⚡ <b>График на сегодня изменился</b>",
    )
    # Tomorrow's schedule: sent as soon as it is published, and again on every change.
    TOMORROW_PUBLISHED = Tr(
        uk="📅 <b>Опубліковано графік на завтра</b>",
        ru="📅 <b>Опубликован график на завтра</b>",
    )
    TOMORROW_CHANGED = Tr(
        uk="🔄 <b>Графік на завтра змінився</b>",
        ru="🔄 <b>График на завтра изменился</b>",
    )
    # A scheduled digest, sent at a time the user chose; {time} is that time (HH:MM).
    DIGEST_HEADING = Tr(uk="🕐 <b>Графік · {time}</b>", ru="🕐 <b>График · {time}</b>")
    # YASNO's per-group day status «EmergencyShutdowns». A Kyiv-wide emergency in the DTEK
    # channel on the same day is the same news: each user gets whichever message comes first.
    GROUP_EMERGENCY_ON = Tr(
        uk=(
            "🚨 <b>Екстрені відключення для групи {group}</b>\n"
            "За даними YASNO, графік на сьогодні не діє."
        ),
        ru=(
            "🚨 <b>Экстренные отключения для группы {group}</b>\n"
            "По данным YASNO, график на сегодня не действует."
        ),
    )
    GROUP_EMERGENCY_OFF = Tr(
        uk="✅ <b>Екстрені відключення для групи {group} завершилися</b>\nЗнову діє графік.",
        ru=(
            "✅ <b>Экстренные отключения для группы {group} закончились</b>\nСнова действует "
            "график."
        ),
    )
    # Reminders N minutes (the user's setting) before a change; {minutes} is the real time left.
    REMIND_OFF = Tr(
        uk="⏰ За {minutes} хв — відключення (до {end})",
        ru="⏰ Через {minutes} мин отключение (до {end})",
    )
    # The end is not known yet.
    REMIND_OFF_OPEN = Tr(
        uk="⏰ За {minutes} хв — відключення",
        ru="⏰ Через {minutes} мин отключение",
    )
    REMIND_POSSIBLE = Tr(
        uk="⏰ За {minutes} хв — можливе відключення",
        ru="⏰ Через {minutes} мин возможно отключение",
    )
    REMIND_ON = Tr(
        uk="⏰ За {minutes} хв мають увімкнути світло",
        ru="⏰ Через {minutes} мин должны дать свет",
    )

    # Emergency outages announced in the DTEK channel for all of Kyiv or for one bank.
    EMERGENCY_WHERE = Tr(
        uk={
            "kyiv": "в Києві",
            "left": "на лівому березі Києва",
            "right": "на правому березі Києва",
        },
        ru={"kyiv": "в Киеве", "left": "на левом берегу Киева", "right": "на правом берегу Киева"},
    )
    EMERGENCY_ON = Tr(
        uk="🚨 <b>Екстрені відключення {where}</b>\nГрафіки відключень зараз не діють.",
        ru="🚨 <b>Экстренные отключения {where}</b>\nГрафики отключений сейчас не действуют.",
    )
    EMERGENCY_OFF = Tr(
        uk="✅ <b>Екстрені відключення {where} скасовано</b>\nГрафіки відключень знову діють.",
        ru="✅ <b>Экстренные отключения {where} отменены</b>\nСнова действуют графики отключений.",
    )
    EMERGENCY_UNCLEAR = Tr(
        uk=(
            "❔ <b>Невідомо, чи тривають екстрені відключення</b>\n"
            "Про екстрені відключення {where} повідомили {when}, але скасування так і не оголосили."
        ),
        ru=(
            "❔ <b>Статус экстренных отключений неясен</b>\n"
            "Об экстренных отключениях {where} сообщили {when}, но сообщения об отмене так и не "
            "было."
        ),
    )
    EMERGENCY_WHEN = Tr(uk="{date} о {time}", ru="{date} в {time}")
    # Users with an unknown bank get one-bank news with a condition, plus the bank buttons.
    BANK_PREPOSITIONAL = Tr(
        uk={"left": "лівому", "right": "правому"},
        ru={"left": "левом", "right": "правом"},
    )
    EMERGENCY_ON_IF_BANK = Tr(
        uk=(
            "🚨 <b>Екстрені відключення {where}</b>\n"
            "Якщо ваша адреса на {bank} березі, графіки відключень зараз не діють."
        ),
        ru=(
            "🚨 <b>Экстренные отключения {where}</b>\n"
            "Если ваш адрес на {bank} берегу, графики отключений сейчас не действуют."
        ),
    )
    EMERGENCY_OFF_IF_BANK = Tr(
        uk=(
            "✅ <b>Екстрені відключення {where} скасовано</b>\n"
            "Якщо ваша адреса на {bank} березі, графіки відключень знову діють."
        ),
        ru=(
            "✅ <b>Экстренные отключения {where} отменены</b>\n"
            "Если ваш адрес на {bank} берегу, снова действуют графики отключений."
        ),
    )
    EMERGENCY_UNCLEAR_IF_BANK = Tr(
        uk=EMERGENCY_UNCLEAR.uk + "\nЦе стосується вас, якщо ваша адреса на {bank} березі.",
        ru=EMERGENCY_UNCLEAR.ru + "\nЭто касается вас, если ваш адрес на {bank} берегу.",
    )
    BANK_UNKNOWN_HINT = Tr(
        uk="Вкажіть берег вашої адреси, і я надсилатиму лише те, що стосується вас:",
        ru="Укажите берег вашего адреса, и я буду присылать только то, что касается вас:",
    )

    # Accident outages the DTEK channel posts for named districts, one bank or all of Kyiv.
    # {districts} is DISTRICT/DISTRICTS. DTEK never posts their end, so nothing promises one.
    ACCIDENT_YOURS = Tr(
        uk="⚠️ <b>Аварійні відключення за вашою адресою</b> ({districts})\nГрафік зараз не діє.",
        ru=(
            "⚠️ <b>Аварийные отключения в вашем районе</b> ({districts})\nГрафик сейчас не "
            "действует."
        ),
    )
    ACCIDENT_YOURS_PARTIAL = Tr(
        uk=(
            "⚠️ <b>Аварійні відключення в частині районів, зокрема у вашому</b> ({districts})\n"
            "Там, де вимкнули світло, графік зараз не діє."
        ),
        ru=(
            "⚠️ <b>Аварийные отключения в части районов, включая ваш</b> ({districts})\n"
            "Там, где отключили свет, график сейчас не действует."
        ),
    )
    # The user's street spans several districts, or the street's district is not known.
    ACCIDENT_IF = Tr(
        uk=(
            "⚠️ <b>Аварійні відключення</b> ({districts})\n"
            "Якщо ваша адреса там, графік зараз не діє."
        ),
        ru=(
            "⚠️ <b>Аварийные отключения</b> ({districts})\nЕсли ваш адрес там, график сейчас не "
            "действует."
        ),
    )
    ACCIDENT_CITY = Tr(
        uk="⚠️ <b>Аварійні відключення в Києві</b> — графіки зараз не діють.",
        ru="⚠️ <b>Аварийные отключения в Киеве</b> — графики сейчас не действуют.",
    )

    # DTEK's per-house records at the address (v9; owner, 2026-10-24): text only, never
    # pinned, with the usual sound. Times as in the «💡» answer (power.clock_text): HH:MM, or
    # EMERGENCY_WHEN for a time on another day more than 12 h away. {eta} is POWER_ETA, or
    # empty without an estimated end; {reason} is POWER_REASONS (capitalized in DTEK_OPENED).
    # A stabilization record (a scheduled outage) gets no notice of its own. No notice says
    # that power is on: DTEK's records leave scheduled outages out.
    DTEK_OPENED = Tr(
        uk="🔴 <b>{reason} за вашою адресою</b> (ДТЕК): світла немає з {start}{eta}.",
        ru="🔴 <b>{reason} по вашему адресу</b> (ДТЭК): света нет с {start}{eta}.",
    )
    # The estimated end moved by 30 minutes or more; {before} is the previous one.
    DTEK_MOVED = Tr(
        uk="🔁 <b>ДТЕК переніс час увімкнення</b>: світла немає{eta} (було до {before}).",
        ru="🔁 <b>ДТЭК перенёс время включения</b>: света нет{eta} (было до {before}).",
    )
    # Another cause: a record of another class, the same one or one in its place.
    DTEK_CAUSE = Tr(
        uk="🔴 <b>ДТЕК змінив причину</b>: {reason}, світла немає{eta}.",
        ru="🔴 <b>ДТЭК изменил причину</b>: {reason}, света нет{eta}.",
    )
    # DTEK closed the record ({what}: DTEK_CLOSED_WHAT of its class, {start} its start),
    # keyed by the plan now: schedule.model.SlotState, «unknown» with no schedule for now,
    # «emergency» on an emergency day; or «stabilization» when a scheduled outage stands in
    # its place ({eta}: that one's end). DTEK closing a record never means that power came
    # back, so only the plan's «on» says that it should be there.
    DTEK_CLOSED_WHAT = Tr(
        uk={
            "accident": "аварію (була з {start})",
            "planned": "планові роботи (були з {start})",
            "emergency_city": "екстрені відключення (були з {start})",
            "other": "відключення (було з {start})",
        },
        ru={
            "accident": "аварию (была с {start})",
            "planned": "плановые работы (были с {start})",
            "emergency_city": "экстренные отключения (были с {start})",
            "other": "отключение (было с {start})",
        },
    )
    DTEK_CLOSED = Tr(
        uk={
            "on": "🟢 <b>ДТЕК закрив {what}</b> — світло має бути.",
            "off": "⚫ <b>ДТЕК закрив {what}</b>, але за графіком світла немає{until}.",
            "possible": (
                "❔ <b>ДТЕК закрив {what}</b>, але за графіком можливе відключення{until}."
            ),
            "unknown": "❔ <b>ДТЕК закрив {what}</b>, але даних про графік немає.",
            "emergency": (
                "⚠️ <b>ДТЕК закрив {what}</b>, але тривають екстрені відключення — графік "
                "зараз не діє."
            ),
            "stabilization": "⚫ <b>ДТЕК закрив {what}</b>; зараз відключення за графіком{eta}.",
        },
        ru={
            "on": "🟢 <b>ДТЭК закрыл {what}</b> — свет должен быть.",
            "off": "⚫ <b>ДТЭК закрыл {what}</b>, но по графику света нет{until}.",
            "possible": "❔ <b>ДТЭК закрыл {what}</b>, но по графику возможно отключение{until}.",
            "unknown": "❔ <b>ДТЭК закрыл {what}</b>, но данных о графике нет.",
            "emergency": (
                "⚠️ <b>ДТЭК закрыл {what}</b>, но идут экстренные отключения — график сейчас не "
                "действует."
            ),
            "stabilization": "⚫ <b>ДТЭК закрыл {what}</b>; сейчас отключение по графику{eta}.",
        },
    )
    # A record DTEK closed and then listed again (the same start): told whatever its
    # estimated end, as the closing said power should be back. {what} is DTEK_REOPENED_WHAT
    # of its class, the reason as the object of «показує» / «показывает».
    DTEK_REOPENED_WHAT = Tr(
        uk={
            "accident": "аварію",
            "planned": "планові роботи",
            "emergency_city": "екстрені відключення",
            "other": "відключення",
        },
        ru={
            "accident": "аварию",
            "planned": "плановые работы",
            "emergency_city": "экстренные отключения",
            "other": "отключение",
        },
    )
    DTEK_REOPENED = Tr(
        uk="🔴 <b>ДТЕК знову показує {what} за вашою адресою</b>: світла немає{eta}.",
        ru="🔴 <b>ДТЭК снова показывает {what} по вашему адресу</b>: света нет{eta}.",
    )

    # Admin alerts (ADMIN_CHAT_ID) and the admin report. Legacy «alerts» and «ukrenergo»:
    # collected for the history until 2026-10-24 and never a stale alert; kept so that the
    # report names their old outages within its 31-day window. «dtek_house» (v8) alerts
    # after an hour without an answer (v9); the report's REPORT_DTEK lines, which sum up
    # its outages, name it themselves.
    SOURCE_NAMES = Tr(
        uk={
            "yasno": "YASNO",
            "mirror": "дзеркало графіків на GitHub",
            "tg": "канал ДТЕК (t.me/s/dtek_ua)",
            "dtek_house": "статус будинків ДТЕК (dtek-kem.com.ua)",
            "alerts": "тривоги Києва (siren.pp.ua / alerts.in.ua)",  # legacy
            "ukrenergo": "канал Укренерго (t.me/s/Ukrenergo)",  # legacy
        },
        ru={
            "yasno": "YASNO",
            "mirror": "зеркало графиков на GitHub",
            "tg": "канал ДТЭК (t.me/s/dtek_ua)",
            "dtek_house": "статус домов ДТЭК (dtek-kem.com.ua)",
            "alerts": "тревоги Киева (siren.pp.ua / alerts.in.ua)",  # legacy
            "ukrenergo": "канал Укрэнерго (t.me/s/Ukrenergo)",  # legacy
        },
    )
    ADMIN_SOURCE_STALE = Tr(
        uk=(
            "⚠️ <b>Немає свіжих даних: {source}</b>\n"
            "Уже {minutes} хв без успішної відповіді (остання: {since}).\n"
            "Помилка: {error}"
        ),
        ru=(
            "⚠️ <b>Нет свежих данных: {source}</b>\n"
            "Уже {minutes} мин без успешного ответа (последний: {since}).\n"
            "Ошибка: {error}"
        ),
    )
    ADMIN_NEVER_OK = Tr(uk="немає з моменту запуску", ru="не было с запуска")
    ADMIN_NO_ERROR = "—"

    # --- Admin report (/report, admin chat only) ----------------------------------

    # analytics/report.render_report: a title, one block per Kyiv day (its date, the
    # sources' outages, the DTEK lines), then the totals. About DTEK and the sources' health
    # only (owner, 2026-10-24). In neither BOT_COMMANDS nor HELP. Rows are "label: number"
    # so that no noun follows a number. Times are HH:MM on the Kyiv wall clock (with
    # REPORT_DATE in front when on another day), {length} and the like are LENGTH_MINUTES or
    # LENGTH_HOURS, a missing value is REPORT_NONE.
    REPORT_TITLE = Tr(
        uk="📈 <b>Звіт</b> · {start}–{end} · днів: {days}",
        ru="📈 <b>Отчёт</b> · {start}–{end} · дней: {days}",
    )
    REPORT_DATE = "{day:02d}.{month:02d}"  # 18.10
    REPORT_DAY = "<b>{date}</b>"
    REPORT_NONE = "—"
    # {source} is SOURCE_NAMES (or the source's own name); {error} is cut and escaped.
    REPORT_DOWNTIME = Tr(
        uk="Без відповіді: {source}, {start}–{end} ({length}) · помилка: {error}",
        ru="Без ответа: {source}, {start}–{end} ({length}) · ошибка: {error}",
    )
    # DTEK's per-house records (v8; shown to users since v9: the «💡» answer, the
    # DTEK notices and the pin line), after the downtime lines from the window's first day
    # with DTEK data on; «none» on a later day without any, and in the totals of a window
    # without any. «day» sums the collector's day: its requests and outcomes, its outages
    # ({longest} is a length, REPORT_NONE without one), the records by phase, the reads it
    # skipped, and the latest coverage numbers (REPORT_NONE before the day's first hourly
    # row). A closed record means that DTEK closed it, never that power returned; an
    # «expired» one vanished at or near its estimated end and may come back. {times} are
    # the starts of records with DTEK's emergency-outage marker.
    REPORT_DTEK = Tr(
        uk={
            "day": (
                "ДТЕК, статус будинків · запитів: {requests} · заглушок: {stub} · "
                "403/hCaptcha: {forbidden} · помилок 400: {bad_request} · невідомих вулиць: "
                "{unknown_street} · інших помилок: {failed} · без відповіді: {outages} "
                "(найдовше {longest})\n"
                "Записи ДТЕК · відкрито: {opened} · змінено: {changed} · минув орієнтовний "
                "час: {expired} · знову з’явилися: {reopened} · ДТЕК закрив запис: {closed} · "
                "відкинуто: {discarded} · не прочитано: {unreadable}\n"
                "Будинки ДТЕК · відстежується: {houses} · адрес не зіставлено: {unmatched} · "
                "неоднозначних: {ambiguous_houses} · жодного разу не знайдено: {never_seen} · "
                "з іншою групою: {group_mismatch}"
            ),
            "none": "ДТЕК, статус будинків: даних немає",
            "marker": "ДТЕК, статус будинків · маркер екстрених відключень, початок: {times}",
        },
        ru={
            "day": (
                "ДТЭК, статус домов · запросов: {requests} · заглушек: {stub} · "
                "403/hCaptcha: {forbidden} · ошибок 400: {bad_request} · неизвестных улиц: "
                "{unknown_street} · прочих ошибок: {failed} · без ответа: {outages} "
                "(дольше всего {longest})\n"
                "Записи ДТЭК · открыто: {opened} · изменено: {changed} · прошло "
                "ориентировочное время: {expired} · появились снова: {reopened} · ДТЭК закрыл "
                "запись: {closed} · отброшено: {discarded} · не прочитано: {unreadable}\n"
                "Дома ДТЭК · отслеживается: {houses} · адресов не сопоставлено: {unmatched} · "
                "неоднозначных: {ambiguous_houses} · ни разу не найдено: {never_seen} · "
                "с другой группой: {group_mismatch}"
            ),
            "none": "ДТЭК, статус домов: данных нет",
            "marker": "ДТЭК, статус домов · маркер экстренных отключений, начало: {times}",
        },
    )
    # After REPORT_DTEK["day"] in the totals, over every day of the window, today included:
    # {share} is the stubs per 100 requests («0,4», REPORT_NONE without requests);
    # {classes} and {plans} count the opened records as "REPORT_DTEK_CLASSES: number" and
    # "REPORT_DTEK_PLAN: number", the plan being the schedule of the record's group at its
    # start, never the power.
    REPORT_DTEK_TOTALS = Tr(
        uk=(
            "ДТЕК за період · частка заглушок, %: {share}\n"
            "Відкриті записи ДТЕК за класами: {classes}\n"
            "Відкриті записи ДТЕК за графіком на початок: {plans}"
        ),
        ru=(
            "ДТЭК за период · доля заглушек, %: {share}\n"
            "Открытые записи ДТЭК по классам: {classes}\n"
            "Открытые записи ДТЭК по графику на начало: {plans}"
        ),
    )
    # DTEK's own wordings that fit no class, escaped and cut: at most 5, then «+N».
    REPORT_DTEK_TYPES = Tr(
        uk="Невідомі типи записів ДТЕК: {types}",
        ru="Неизвестные типы записей ДТЭК: {types}",
    )
    # A DTEK record's class (emergency.dtek_house.OutageClass); «emergency_city» is the
    # page's city-wide emergency-outage marker.
    REPORT_DTEK_CLASSES = Tr(
        uk={
            "accident": "аварія",
            "planned": "планові роботи",
            "emergency_city": "екстрені відключення (маркер)",
            "stabilization": "стабілізаційні",
            "other": "інше",
        },
        ru={
            "accident": "авария",
            "planned": "плановые работы",
            "emergency_city": "экстренные отключения (маркер)",
            "stabilization": "стабилизационные",
            "other": "другое",
        },
    )
    # The planned state of a record's group at its start (the history's plan_at_start):
    # a slot state, an emergency day, or «none» without a known schedule.
    REPORT_DTEK_PLAN = Tr(
        uk={
            "on": "світло є",
            "off": "світла немає",
            "possible": "можливе відключення",
            "unknown": "невідомо",
            "emergency": "екстрені відключення",
            "none": "немає даних",
        },
        ru={
            "on": "свет есть",
            "off": "света нет",
            "possible": "возможное отключение",
            "unknown": "неизвестно",
            "emergency": "экстренные отключения",
            "none": "нет данных",
        },
    )
    # The end of an outage that still goes on at the report's time.
    REPORT_NOW = Tr(uk="зараз", ru="сейчас")
    # The heading of the last block: the DTEK totals of the window follow it.
    REPORT_TOTALS = Tr(uk="<b>Підсумки</b>", ru="<b>Итоги</b>")
    REPORT_FAILED = Tr(
        uk="⚠️ Не вдалося скласти звіт: подробиці в журналі.",
        ru="⚠️ Не удалось составить отчёт: подробности в журнале.",
    )

    # --- The release message (engine Notifier.announce) ---------------------------

    # Sent once to users who registered before the v6 release, with the reply keyboard:
    # theirs lacks «📍 Адреса», and a keyboard changes only with a message that carries one.
    # «5» is repo.MAX_ADDRESSES: «адрес/адресов» are full words next to it.
    ANNOUNCE_PLAN6 = Tr(
        uk=(
            "🆕 <b>Бот оновився</b>\n"
            "Тепер можна зберегти до 5 адрес: у кожної своя назва, своє закріплене "
            "повідомлення й свої сповіщення. Натисніть «📍 Адреси» або напишіть «налаштування»."
        ),
        ru=(
            "🆕 <b>Бот обновился</b>\n"
            "Теперь можно сохранить до 5 адресов: у каждого своё название, своё закреплённое "
            "сообщение и свои уведомления. Нажмите «📍 Адреса» или напишите «настройки»."
        ),
    )


UK = Texts("uk")
RU = Texts("ru")


def tx(lang: Lang) -> Texts:
    """The catalog of `lang`."""
    match lang:
        case "uk":
            return UK
        case "ru":
            return RU
    raise ValueError(f"Unknown language: {lang!r}")
