# svitlo-bot

[![CI](https://github.com/ahettt/svitlo-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/ahettt/svitlo-bot/actions/workflows/ci.yml)

A Telegram bot for Kyiv power-outage schedules. A user saves one or more addresses; the
bot finds each address's outage group, keeps a pinned message with today's and tomorrow's
schedule up to date, sends reminders before outages and before power returns, and tells
whether there is power at the address right now. The interface is in Ukrainian and
Russian, picked from the user's Telegram language.

## What it does

- **Addresses:** up to five per chat, each with a name («🏠 Дім», «💼 Робота»). Streets
  are matched against a bank of Kyiv streets with typo-tolerant suggestions
  («Пчилки» → «вул. Пчілки Олени»), then confirmed with YASNO's address search.
- **Pinned schedule:** one message per address, edited in place when the schedule
  changes, moved to the new day at midnight, with a short note of what changed.
- **Notifications:** schedule changes, tomorrow's schedule when it is published,
  reminders 5–60 minutes before an outage or before power returns, quiet hours,
  optional daily digests.
- **"Is there power?":** reads DTEK's outage record for the house at the moment the
  button is pressed: an open record means no power (with the reason and the estimated
  end), no record means power.
- **Emergencies:** follows DTEK's Telegram channel for city-wide emergency shutdowns and
  district accidents and tells the users of the affected districts.
- **Admin:** a `/report` with source health and DTEK statistics, alerts when a source
  stops answering.

## Example messages

The pinned schedule:

```
📅 Сьогодні, 13 жовтня · група 57.1
📍 вул. Пчілки Олени, 1

✅ 00:00–09:00
❌ 09:00–12:30
✅ 12:30–20:00
❔ 20:00–20:30
✅ 20:30–24:00

❔ — можливе відключення

📅 Завтра, 14 жовтня · група 57.1

❌ 00:00–04:00
✅ 04:00–14:00
❌ 14:00–17:30
✅ 17:30–24:00

Оновлено: 13:00
```

"Is there power?" with two saved addresses:

```
🏠 Дім
🔴 Світла немає — аварія, з 09:30, орієнтовно до 13:30 (ДТЕК, 09:54)

💼 Робота
❔ ДТЕК не знає цього будинку
📅 За графіком світла немає до 12:30
```

A reminder and an accident notice:

```
⏰ За 30 хв — відключення (до 12:30)
```
```
⚠️ Аварійні відключення за вашою адресою (Дарницький р-н)
Графік зараз не діє.
```

`scripts/dump_texts.py` renders every message the bot can send, in both languages.

## How it works

Data sources:

| Source | Used for |
|---|---|
| YASNO public API | outage groups for an address, today's and tomorrow's schedule |
| DTEK KEM outage page (its JSON endpoint) | the outage record of a specific house |
| DTEK's Telegram channel (`t.me/s/…` web preview) | city-wide emergencies and district accidents |
| Community mirror of DTEK data (GitHub) | fallback and cross-check when YASNO fails |
| Kyiv street register | the street bank behind address matching (`scripts/street_bank/`) |

Background jobs run on APScheduler in Kyiv time: the schedule is polled every two
minutes with `If-None-Match` and exponential backoff, the DTEK channel every 90 seconds,
DTEK house records for the streets of saved addresses every 30 seconds, and reminders
every minute. All interval checks use UTC-based elapsed time, so the repeated hour of a
daylight-saving change does not stall or double anything.

Other details:

- State is SQLite (aiosqlite) with versioned schema migrations and tested rollbacks.
- A message that would exceed Telegram's limit drops optional details step by step
  instead of being cut.
- Logs never contain street names, house numbers or chat ids at the default level.
- `DTEK_HOUSE_ENABLED=false` stops every request to DTEK's site.

## Stack

Python 3.12, aiogram 3, APScheduler, aiosqlite, httpx, BeautifulSoup, pydantic-settings,
pytest, uv, Docker.

## Run it

```bash
cp .env.example .env    # set BOT_TOKEN from @BotFather
uv sync
uv run svitlo
```

With Docker: `docker compose up -d --build` (state is kept in `./data`).

## Tests

```bash
uv run pytest
```

The tests use recorded API answers and a fake Telegram Bot API; they need no network.
They cover parsing of every source, the schedule engine, notifications and reminders,
the address flow, migrations, and the daylight-saving edge cases.

## License

[MIT](LICENSE)
