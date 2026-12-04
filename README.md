# Expense AI — Telegram Expense Tracker

A personal finance tracker you type to, over Telegram. Send *"45k taxi"*
and it records, categorizes and totals it. Everything runs on your own
machine: messages are parsed by plain code (`local_parser.py`) and balance
screenshots are read by a local OCR engine. There is no AI service, API key
or per-message cost. (The name predates that: it used to call an LLM.)

```
"45k taxi"                      -> expense, categorized "Transport" from your history
"salary 6,000,000"              -> income
"pie chart"                     -> chart image sent back
```

Balances, summaries and totals are slash commands (`/budget`, `/today`,
`/month`, `/total`, `/biggest`, ...).

---

## Features

- **Quick typed logging** of expenses and income, one amount per message
  (10 words at most). "Undo the last X", export and chart requests are
  understood too. Anything the bot isn't sure about records nothing and
  gets a reply showing what it does understand.
- **SQLite storage** (via SQLAlchemy).
- **Automatic categorization** into a starting set of categories (Food,
  Transport, Gym, Supplements, Health, Entertainment, Shopping, Education,
  Bills, Rent, Restaurants, Electronics, Subscriptions, Travel, Family,
  Gifts, Charity, Other), extendable any time with `/category add <name>` —
  new categories are only ever created by you, never guessed.
  Anything edible/drinkable — meals, snacks, coffee, any drink — is
  categorized "Food", with the specific item left in the description (e.g.
  "Cold drink") rather than split into its own category. Donations
  (charity, mosque/church/temple, someone in need) are categorized
  "Charity", separate from "Gifts" (presents/money for a specific person
  you know).
- **Running balance** (income − expenses), tracked per currency.
- **Monthly/weekly/daily summaries** with category breakdowns and
  percentages.
- **Undo**: "delete the last expense" (or income, or transfer). Editing or
  deleting an older entry isn't supported by message.
- **Day-by-day history**: `/history` shows one day's
  expenses/income/transfers at a time, with ◀/▶ buttons to page a day at a
  time — stays a fixed size no matter how much history accumulates.
- **Export**: CSV, Excel (.xlsx), JSON, or PDF.
- **Charts** (matplotlib): category pie chart, monthly/weekly spending bar
  charts, balance-over-time line chart.
- **Two separate money buckets — balance and savings**: "balance" is your
  day-to-day spendable money; "savings" is set aside and never counted in
  balance/spending figures. "Total" / "net worth" is the two combined.
  (There is currently no way to move money into savings by message.)
- **Balance sync from a screenshot** (`/sync`): send a screenshot of your
  banking app's card list and the bot reads each card's balance, sums them
  in Python, and compares against the tracked balance. It shows the
  per-card amounts it read (so a misread is visible) and asks whether to
  apply it as a correction or log the difference as a missed
  expense/income — nothing is written until you tap a button. Every card
  is also a button: tap one to leave it out of the total (say, a card
  whose money you don't track as part of your balance) and the message
  recalculates; tap again to count it. The screenshot is read on your
  machine and requires `SYNC_CARD_LAST4`; if any listed card isn't found,
  the bot says why and changes nothing.
- **Lending & borrowing**: recorded as a plain expense/income rather than a
  separate ledger — "Gave Aziz 300,000, he'll pay me back" is an expense,
  "Aziz paid me back 300,000" / "Borrowed 200k from Vali" is income.
- **Month-over-month insights**: `/month` (and the month-end recap) call
  out how this month's spending compares to last month, overall and by
  category.
- **Category drill-down**: on `/month` or `/week`, tap any category to see
  every expense in it for that period (date, amount, description) — handy
  for a vague bucket like "Other" you don't recognize at a glance. A
  "back" button returns to the summary.
- **No-spend streaks**: `/today` and the daily recap note how many days
  it's been since your last expense.
- **Proactive scheduled messages**: an evening spending recap, a month-end
  summary with insights, and a monthly "does this balance still look
  right?" nudge — sent to you without asking. Times are
  configurable (`DAILY_SUMMARY_HOUR`, `RECONCILIATION_HOUR`).
- **Automatic DB backups**: a consistent copy of the SQLite database is
  sent to you as a Telegram document on a schedule (`BACKUP_INTERVAL_HOURS`,
  default 24h) — a free offsite backup of your entire financial history.
- **Offline HTML dashboard**: `/dashboard` generates a self-contained
  report (balances, category breakdown, 6-month trend) as a single HTML
  file you can open in any browser, no internet connection needed.
- **Runs as a background service**: a launchd agent on macOS (~130MB, starts
  at login, relaunched automatically if it ever exits), or via Docker with
  `restart: unless-stopped` — both survive reboots; see Run below.

---

## Project Structure

```
expense_tracker/
├── expense_ai/
│   ├── bot.py                # Entrypoint: builds & runs the Telegram bot
│   ├── config.py              # Typed settings loaded from .env
│   ├── logging_setup.py       # Console + rotating file logging
│   ├── local_parser.py          # Parses typed messages (expense, income, undo, export, chart)
│   ├── card_ocr.py               # Local OCR of /sync card screenshots (RapidOCR, in a subprocess)
│   ├── finance.py              # Balance / summary / category math
│   ├── periods.py               # "this_month" -> (start, end) resolution
│   ├── keyboards.py               # Shared month/week ◀/▶ pagination keyboards
│   ├── reports.py               # matplotlib chart generation
│   ├── history.py                # Day-by-day ledger (expenses/income/transfers)
│   ├── income.py                  # Month-by-month income log
│   ├── dashboard.py                # Self-contained offline HTML report generator
│   ├── database/
│   │   ├── __init__.py           # Engine/session management, init_db()
│   │   ├── models.py              # SQLAlchemy ORM models (incl. CustomCategory)
│   │   └── repository.py          # All CRUD queries
│   ├── models/
│   │   └── schemas.py             # Pydantic schemas for parsed messages
│   ├── handlers/
│   │   ├── common.py               # Owner-only access guard
│   │   ├── commands.py              # /start, /help, /history, /income, /category, /dashboard, quick commands
│   │   ├── text.py                   # Handles typed messages
│   │   ├── photo.py                   # Routes /sync screenshots; other photos get a hint to type instead
│   │   ├── edit_search.py               # Undo last entry / export
│   │   ├── history.py                    # /history Prev/Next pagination callback
│   │   ├── income.py                      # /income Prev/Next pagination callback
│   │   ├── summary.py                     # /month, /week Prev/Next pagination callback
│   │   ├── scheduled.py                    # Proactive daily/month-end/reconciliation jobs
│   │   └── backup.py                       # Periodic DB backup sent as a Telegram document
│   └── tests/                    # pytest suite
├── deploy/                     # launchd agent template for running as a service
├── data/                       # SQLite DB (gitignored)
├── exports/                    # Generated CSV/XLSX/JSON/PDF/PNG files (gitignored)
├── logs/                       # Rotating log files (gitignored)
├── requirements.txt
├── .env.example
└── README.md
```

---

## Setup

### 1. Prerequisites

- Python 3.12+
- A Telegram bot token from [@BotFather](https://t.me/BotFather).

### 2. Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Then the local `/sync` screenshot OCR engine, which needs `--no-deps` so its
`opencv-python` dependency stays satisfied by the headless build pinned in
`requirements.txt` (the GUI build would drag in ~200MB of Mesa/X11 system
libraries this bot never uses):

```bash
pip install --no-deps rapidocr-onnxruntime==1.4.4
```

### 3. Configure

```bash
cp .env.example .env
```

Edit `.env`:

| Variable | Description |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Token from @BotFather |
| `TELEGRAM_ALLOWED_USER_ID` | Your Telegram numeric user ID; restricts the bot to you only. Leave empty to allow anyone with the token. |
| `DATABASE_PATH` | Path to the SQLite file (default `data/expenses.db`) |
| `DEFAULT_CURRENCY` | Currency assumed when the user doesn't mention one |
| `TZ` | IANA timezone (e.g. `Asia/Tashkent`). **Set this explicitly for Docker** — a container's clock is UTC by default regardless of the host machine's timezone, which otherwise makes every date/time the bot shows off by your UTC offset. |
| `SYNC_CARD_LAST4` | Comma-separated last-4 digits of the cards shown in your banking app (e.g. `1111,2222,3333,4444`). Required for `/sync`: a screenshot is only trusted when every listed card is found. |

To find your Telegram user ID, message [@userinfobot](https://t.me/userinfobot).

### 4. Run

**In the foreground** (for development):
```bash
python -m expense_ai.bot
```

**As a background service on macOS (recommended for always-on use):**

```bash
sed "s|__PROJECT_DIR__|$PWD|g" deploy/com.expense-ai.bot.plist.example \
  > ~/Library/LaunchAgents/com.expense-ai.bot.plist
launchctl load ~/Library/LaunchAgents/com.expense-ai.bot.plist
```

`RunAtLoad` + `KeepAlive` in that plist mean the bot starts when you log in
and is relaunched automatically if it ever exits — the same guarantee
`restart: unless-stopped` gives in Docker, for ~130MB instead of the ~3.1GB
Docker Desktop costs on macOS (a Linux VM plus an Electron dashboard, to run
one Python process). Manage it with:

```bash
launchctl list | grep expense-ai      # PID and last exit status
tail -f logs/bot.log                  # what it's doing
```

To stop it, or to restart after changing the code:
```bash
launchctl unload ~/Library/LaunchAgents/com.expense-ai.bot.plist
```

**Or with Docker**, which still works and is the better option on a Linux
server (where Docker has no VM/GUI overhead):
```bash
docker compose up -d --build
```
`restart: unless-stopped` brings it back after a reboot as long as Docker
starts at boot. Data/logs/exports are bind-mounted to `./data`, `./logs`,
`./exports`, so the SQLite database is the same file either way and you can
switch between the two freely — just don't run both at once, since two
pollers on one bot token conflict.

The bot initializes the SQLite database automatically on first run and
starts polling for Telegram messages.

---

## Usage examples

**Commands:** `/today`, `/week`, `/month` (spending summaries — `/week` and
`/month` have ◀/▶ buttons to page through past weeks/months, and `/month`
includes month-over-month insights), `/income` (this month's income, with
◀/▶ to page past months), `/budget` (balance), `/savings`, `/total`
(balance + savings), `/category list` / `/category add <name>`,
`/biggest`, `/chart`, `/export`, `/sync`, `/dashboard` (offline HTML
report), `/history` (optionally `/history 2026-06-15` for a specific date).

**Recording** (one amount per message, 10 words at most):
- "45k taxi"
- "85,000 groceries"
- "45k lunch food" (ending with a category name sets it)
- "salary 6,500,000"
- "freelance payment 350 dollars"

**Undo, export, charts:**
- "delete the last expense" (or income, or transfer)
- "export this month excel"
- "pie chart", "monthly spending chart"

**Lending & borrowing:** recorded as a plain expense/income, not a separate
loan ledger.
- "Gave Aziz 300,000" / "paid off my debt 300k" (expenses)
- "Aziz paid me back 300,000" / "Borrowed 200k from Vali" (income)

**Categories:**
- `/category list` — shows every category currently in use.
- `/category add Freelance Clients` — adds a new one you can categorize
  expenses/income into; the bot never invents categories on its own.

**Proactive (no message needed):** an evening recap of the day, a month-end
summary with month-over-month insights, a monthly "does this balance still
look right?" nudge, and a periodic database backup sent as a document — all
on a schedule (`DAILY_SUMMARY_HOUR`, `RECONCILIATION_HOUR`,
`BACKUP_INTERVAL_HOURS` in `.env`).

---

## Testing

```bash
python -m pytest expense_ai/tests/ -v
```

Tests cover the repository (CRUD), finance calculations (balance,
summaries, percentages), period resolution, message parsing and screenshot
reading. They run against an isolated temporary SQLite file — your
real data is never touched.

---

## Architecture notes

- **When in doubt, write nothing.** `local_parser.py` only accepts shapes
  it is sure about, and `card_ocr.py` only accepts a screenshot read that
  passes every guard.
- **Multi-currency is additive, not converted.** Since there's no
  reliable exchange-rate source wired in, balances/summaries report each
  currency separately rather than guessing a conversion rate.
- **`database/repository.py` is the only place that writes raw SQL
  queries** — every other module (finance, handlers, exports, charts)
  goes through it, so storage details stay swappable.

---

## Extending

The architecture is designed so these can be added without restructuring:

- **Editing, search, transfers, manual balance correction**: as slash
  commands in `handlers/commands.py`; the repository and `finance.py`
  functions they need largely exist.
- **Budget planning / recurring expenses**: new SQLAlchemy models next to
  `Expense`/`Income` in `database/models.py` and new repository functions.
- **Multiple users**: add a `telegram_user_id` column to `Expense`/
  `Income`, scope every repository query by it, and drop the
  single-owner restriction in `handlers/common.py`.
- **Web dashboard**: the `database/repository.py` functions are already
  framework-agnostic — a FastAPI app could import them directly.

---

## Troubleshooting

- **"This bot is private."** — Set `TELEGRAM_ALLOWED_USER_ID` to your own
  ID, or leave it blank during testing.
- **"I couldn't read that screenshot"** — the reply says why. If you added
  or removed a card, update `SYNC_CARD_LAST4`; details are in `logs/bot.log`.
- **Charts say "not enough data"** — you need at least one expense in the
  requested period for a chart to be generated.
