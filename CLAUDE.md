# Expense AI — CLAUDE.md

Personal (single-user) Telegram expense tracker. You type a short message,
plain code parses it into a typed action, which is validated with Pydantic
and applied to a SQLite DB via SQLAlchemy. Full feature list and setup
steps are in `README.md` — this file covers what a coding agent needs to
work in the codebase productively.

**There is no LLM anywhere in this project, by the owner's explicit
decision** (the "AI" in the name is historical). The provider had been
failing for months while everyday use ran on the local parser. Don't add an
LLM or other remote AI call back without being asked. The local OCR model
used by `/sync` is not an LLM and stays.

## Architecture (read this before changing behavior)

Message flow: `handlers/text.py` → `handlers/dispatch.py::build_response`
→ `local_parser.try_parse_locally` (returns an `AnyIntent` from
`models/schemas.py`, or None) → the DB action and reply →
`database/repository.py` is the **only** module allowed to write raw
queries; everything else (finance, handlers, exports, charts) goes through
it.

`build_response` always returns a reply: when the parser returns None it
answers with `UNKNOWN_MESSAGE` and writes nothing. Every example in that
message is exercised by `tests/test_dispatch.py` — keep the two in step.

### Two money buckets: balance vs. savings

This is the trickiest domain concept and has been the source of past
bugs — read `database/models.py`'s `Transfer` docstring before touching
balance logic.

- `Expense`/`Income` rows have an `account` field (`"balance"` or
  `"savings"`), almost always `"balance"`.
- `Transfer` rows represent movement between buckets (`from_account` →
  `to_account`) **or** an outside-world correction when one side is
  `None` (`/sync` → `finance.reconcile_balance`). Transfers are
  deliberately never counted as income/expense in summaries.
- "Total"/"net worth" = balance + savings combined.
- A balance correction is never income; a transfer is an intentional move
  between the two buckets. Don't conflate the two when adding features — a
  past bug did exactly that (deleting a savings entry silently became a
  transfer). Nothing currently creates bucket-to-bucket transfers
  (`finance.transfer_funds` has no caller since the LLM was removed).
- Lending/borrowing money is deliberately just a plain `Expense`/`Income`
  now, not a separate ledger — lending is an expense, getting repaid (or
  borrowing) is income. There used to be a dedicated `Debt` model/ledger;
  it was removed (along with `SavingsGoal`, which had zero real usage) in
  favor of this simpler model, at the cost of lending/repayment briefly
  distorting a month's spend/income totals — an accepted tradeoff given
  how rarely it happens. Don't reintroduce a separate debt ledger without
  discussing it first. Because there's no ledger, the only thing telling
  an expense from an income here is *direction*, and the word "borrowed"
  doesn't carry it: "Borrowed 200k from Vali" is money in, but "505k payed
  of borrowed money" is the user paying a loan off — money out (this was
  booked as income once, inflating the balance by the amount that had just
  left). `local_parser._try_debt_repayment` owns that case: it logs only the
  unmistakable "I'm repaying" shape and otherwise abstains.

### Categories are dynamic, not just the fixed list

`CATEGORIES` in `models/schemas.py` is the *starting* set, not the full
one — `finance.known_categories(session)` is the actual source of truth
(fixed list + anything added via `/category add <name>`, stored in the
`CustomCategory` table). Because that requires a DB session, categories
are **not** validated/coerced in `ExpenseIntent` itself — every caller
that stores a category (`dispatch.py`'s "expense" branch,
`balance_sync.py`'s missed-transaction flow) is expected to run it through
`finance.coerce_category(session, category)` first. New categories are
only ever created by explicit `/category add` command; deciding "is this
worth its own category" is a call left to the user.

### The parser (`local_parser.py`)

It covers plain expense, income, "undo/delete the last X", export and
chart — see that module's docstring for the rules. It's intentionally
paranoid about false positives: an abstain records nothing and costs a
retype, a wrong accept writes bad data. `_COMMAND_VERBS` exists because
"show everything over 500000" or "change grocery expense to 95000" would
otherwise be recorded as new expenses. When an expense's category can't be
confidently resolved it logs "Other" with `category_confirmed=False` and
`dispatch.py` attaches a one-tap recategorize keyboard. That includes words
history has only ever filed under "Other": "Other" never wins the keyword
vote, or an unplaced word would confirm itself and the buttons would stop
appearing (this happened with "phone bill"). Check a rule change
against the real message history before trusting it.

The "What was this for?" step after `/sync`'s "log missed expense" button
(`balance_sync.handle_missed_transaction_description`) uses
`local_parser.categorize_description` and the same one-tap keyboard.

### Local `/sync` screenshot OCR (`card_ocr.py`)

`handlers/balance_sync.py` reads every `/sync` screenshot with
`card_ocr.extract_card_read`; there is no other reader. Two design points
that are load-bearing and were both settled by measurement (numbers in
that module's docstring):

- **RapidOCR (PP-OCRv4 via onnxruntime), not Tesseract.** Tesseract
  misreads digits on this app's font in a consistent `3`→`5` way in every
  configuration tried, and once dropped a whole card line; RapidOCR read
  all 12 amounts and 4 card numbers exactly across three real screenshots,
  cropped *or* full-frame — so no crop geometry is assumed, only the `sum`
  suffix every balance carries.
- **It runs as a short-lived subprocess** (`python -m expense_ai.card_ocr`),
  not in-process. onnxruntime never gives memory back within a process
  (`del engine; gc.collect()` recovered 8MB of 168MB), and inference is
  ~1.1s of CPU that would block the asyncio event loop. A process that
  exits returns everything; measured parent RSS stays flat at ~22MB across
  repeated syncs. Cold start is ~1.1s end to end.

`read_problem` (and `verify_read`, its boolean form) is the safety
boundary: it only trusts a read when every card in `SYNC_CARD_LAST4` was
found *and* the amount count matches, and amounts need their decimal
separator (a dropped one would read `1034226.06` as `103422606`). Anything
else raises `UnreadableScreenshot`, whose message is shown to the user,
and nothing is written. Keep it that way: unlike a miscategorized expense,
a wrong number here writes a corrupted balance. Because there's no
fallback, an OCR quirk now fails the sync outright — fix the parsing of
that quirk (with its verbatim OCR lines as a test) rather than loosening a
guard. The reply also itemizes each card's amount rather than only the
total, which is what makes a misread catchable by the user before they tap
a button — don't collapse that back to a single figure.

**Leaving a card out of the total.** Each card is a button under the sync
message; tapping it re-renders the whole message with that card not
counted (`balance_sync.toggle_sync_card` → `_render_sync_view`). Three
things are load-bearing:

- The read is stored (`SyncRead`) and the button carries only
  `sync:tog:{read_id}:{card_index}`, because four amounts don't fit in
  Telegram's 64-byte `callback_data`. Every render — the first reply and
  every tap — goes through `_render_sync_view`, which regenerates the
  apply/log buttons' amounts, so the buttons on screen can never disagree
  with the total shown above them. Don't build a sync message any other
  way.
- Exclusion happens *after* `verify_read`, never inside it: the
  every-card-found guard must keep seeing the whole screenshot, or a
  dropped card line would look like a deliberate exclusion.
- Excluding every card is refused (it would "sync" the balance to zero),
  and a correction applied with cards left out records which ones in its
  `Transfer.note` — otherwise a standing gap between the cards and the
  tracked balance is unexplainable weeks later. The selection is per sync
  and is not remembered for the next one.

**Trial: `/syncwidget`** (`handlers/sync_widget.py`) shows the latest read
as a Telegram HTML widget (Bot API 10.4) with a toggle per card. It is
read-only on money and works on its own copy of the read. The installed
python-telegram-bot speaks only Bot API 8.2, so widget methods go through
`Bot.do_api_request`, taps arrive unparsed in `Update.api_kwargs` (a
`TypeHandler` in group -1), and `bot.ALLOWED_UPDATES` adds `"widget_query"`
to the library's list — that last change touches every update the bot
receives, so it's the first thing to revert if polling misbehaves. The
widget's script only displays preformatted strings from its state; keep
arithmetic in Python.

As of December 2026 Telegram refuses every `sendWidget` from this bot with
`INPUT_MEDIA_WIDGET_NOT_ALLOWED` — even a bare widget without
`allow_queries` — which the docs don't explain beyond widgets "rolling out
in steps". So `/syncwidget` is left out of `BOT_COMMANDS` (hidden from the
menu) but still registered: typing it retries, and it replies with
Telegram's reason while widgets stay unavailable. Put it back in the menu
once a send succeeds.

`handlers/photo.py` only routes `/sync` screenshots and points any other
photo back to typing the expense.

### What the LLM removal dropped

Editing or deleting a specific past entry by description, search, declaring
a balance or savings in prose, savings transfers, free-text history, the
retry queue for LLM outages, and receipt-photo/free-text-query features
removed earlier. If the owner wants one back, build it as a slash command
or buttons. Existing databases may still contain orphan tables
(`pending_messages`, `debts`, `savings_goals`, `receipts`); they're unread.

### Category drill-down (`/month`, `/week`)

`handlers/summary.py`'s `month_summary_view`/`week_summary_view` build a
summary's `(text, markup)` together — the markup is the period's nav row
(`keyboards.month_nav_keyboard`/`week_nav_keyboard`) plus one button per
category from `keyboards.category_drill_keyboard`, so a category is always
tappable, not just after a page/drill round trip. `handlers/commands.py`'s
`handle_month_command`/`handle_week_command` call these same two functions
for the very first `/month`/`/week` message — don't reimplement that view
separately there, or the first message and later pages/drills will drift
apart.

Tapping a category (`catdrill:{month|week}:{period_value}:{category}`,
handled by `handle_category_drill_callback`) swaps the card for
`finance.render_category_detail`'s output — every expense in that
category for the same period, date/amount/description, via a single
`repository.list_expenses(category=...)` call (no new query surface
needed). A "back" button (`catback:...`, `handle_category_back_callback`)
calls `month_summary_view`/`week_summary_view` again to restore the
summary exactly as it was. `period_value` reuses the same encoding
`summary_month:`/`summary_week:` already use ("YYYY-MM" / the week's
Monday in ISO format) so the drill/back callbacks can jump straight back
into the right period without a third format to keep in sync.

Not wired into `/today` or `/income` — scoped to `/month`/`/week` only,
matching where the request for this came from.

### Timezone

There is no per-request timezone handling — the whole app assumes the
process's own system clock *is* the user's local time, and everywhere
uses naive `dt.datetime.now()`/`dt.date.today()` (period boundaries in
`periods.py`, storage defaults in `database/models.py`/`repository.py`,
history-log dates in `history.py`). `bot.py::_apply_timezone()` sets `TZ` (from `settings.timezone`,
env var `TZ`) and calls `time.tzset()` once at startup specifically so
that assumption holds — this matters most for Docker, where the
container's clock defaults to UTC regardless of the host machine's
timezone (this was a real bug: history timestamps were off by the user's
UTC offset until `TZ` was wired up). Don't reintroduce explicit
`dt.timezone.utc` anywhere in storage/period code — it would silently
diverge from every other naive-local `dt.datetime.now()` call again.

### Access control

`handlers/common.py::restrict_to_owner` rejects any Telegram user whose ID
doesn't match `TELEGRAM_ALLOWED_USER_ID`. This is a single-user bot by
design — see README's "Extending" section for what multi-user would
require (not currently implemented).

### When Telegram can't be reached

The owner's link to Telegram drops for seconds at a time, usually right
after a record was written, so a failed reply must never invite a retype.

- `telegram_request.RetryingRequest` (every call except `getUpdates`)
  repeats a request only if it provably never left the machine. Don't widen
  it to read timeouts: Telegram may have delivered the message, and a second
  "Expense recorded" looks like a double entry.
- `bot.handle_error` says "saved" or "nothing was saved" from fact, not
  guesswork: `bot.begin_update` (group -2) resets a `ContextVar` per update
  and `database.session_scope` sets it when a commit changed one of
  `_USER_RECORDS`. A new table holding the user's own data belongs in that
  tuple. This relies on handlers and the error handler sharing one asyncio
  task, so a handler registered with `block=False` would break it.
- A category tap applies even when Telegram refuses to acknowledge it
  (`handle_recategorize_callback`). The `/sync` buttons deliberately don't:
  a correction from an hours-old screenshot would corrupt the balance.

### Proactive scheduled jobs

`handlers/scheduled.py` (daily recap, month-end summary, monthly
reconciliation prompt) and `handlers/backup.py` (DB backup) aren't
triggered by a user message at all — they're `job_queue.run_daily`/
`run_monthly`/`run_repeating` jobs registered in `bot.py::build_application`,
so each sends directly via `context.bot.send_message`/`send_document` to
`settings.telegram_allowed_user_id` as the chat_id (valid because this is a
private 1:1 bot — chat_id equals user_id there) rather than replying to an
update. If `TELEGRAM_ALLOWED_USER_ID` isn't set, they log a warning and
skip rather than raising, since there's nowhere to send the message.
`run_daily`/`run_monthly` need an explicit `tzinfo` on the `time`/`when`
argument (`zoneinfo.ZoneInfo(settings.timezone)`) or APScheduler defaults
to UTC regardless of `_apply_timezone()`.

### Settings is a singleton captured at import time — a testing gotcha

Every module does `from expense_ai.config import settings`, which binds a
*direct reference* to whatever object `expense_ai.config.settings` was at
that module's own first import (during pytest collection, before any
fixture runs). `tests/conftest.py::isolated_db` reassigns the
`expense_ai.config.settings` *attribute* to a fresh test-specific
`Settings()` instance, but that reassignment is invisible to modules that
already hold the old direct reference — so mutating the module attribute
alone does **not** isolate them. The fixture works around this by also
patching fields directly on the original shared instance in place
(`monkeypatch.setattr(original_settings, "database_path", ...)`) — and
critically, it captures `original_settings = config_module.settings`
*before* reassigning `config_module.settings`, otherwise it grabs the new
object instead of the one everything else is bound to. This bit
`handlers/backup.py::send_db_backup` specifically, since it opens
`settings.database_path` via raw `sqlite3.connect` rather than going
through `session_scope()`/the SQLAlchemy engine (which the fixture patches
via `db_module.engine`/`SessionLocal`, sidestepping the singleton issue
entirely) — a test that looked isolated was silently reading the real
`data/expenses.db`. If you add a new field to `Settings` that a test needs
to vary (a new API key, a new path, ...), add it to the "patch fields on
`original_settings` too" block in `conftest.py`, not just the env var.

## Commands

```bash
source .venv/bin/activate
python -m pytest expense_ai/tests/ -v     # run tests (isolated temp SQLite, never touches data/expenses.db)
python -m expense_ai.bot                  # run the bot in the foreground
```

**Deployment is a launchd agent, not Docker** (`deploy/com.expense-ai.bot.plist.example`
→ `~/Library/LaunchAgents/com.expense-ai.bot.plist`). `RunAtLoad` +
`KeepAlive` are the equivalent of `restart: unless-stopped`, verified by
`kill -9`ing it and watching launchd relaunch it. Docker Desktop was
dropped because it cost ~3.1GB of RAM (a ~1.2GB Linux VM plus a ~1.9GB
Electron dashboard) to run a 131MB Python process; nothing here needs
containers — it's one process and a SQLite file. The `Dockerfile` and
`docker-compose.yml` are kept as a still-working alternative, so changes
to dependencies should stay reflected in both.

```bash
launchctl list | grep expense-ai                                  # PID + last exit status
launchctl unload ~/Library/LaunchAgents/com.expense-ai.bot.plist   # stop
launchctl load   ~/Library/LaunchAgents/com.expense-ai.bot.plist   # start
tail -f logs/bot.log                                              # app log
```

Restarting after a code change is `unload` + `load` (there's no
auto-reload). The venv must be Python 3.12 — 3.14 is the machine's
default `python3`, and the OCR wheels (`onnxruntime`, `opencv`) are only
verified on 3.12, which is also what the Dockerfile pins.

## Conventions

- Settings are centralized in `config.py` (`pydantic-settings`, loaded
  from `.env`) — never hardcode secrets/paths or read `os.environ`
  directly elsewhere; import `expense_ai.config.settings`.
- Multi-currency amounts are **additive, not converted** — there's no
  exchange-rate source, so balances/summaries report each currency
  separately. Don't introduce implicit currency conversion.
- Anything edible/drinkable (meals, snacks, coffee, any drink) is
  categorized `"Food"` — there is deliberately no separate
  "Coffee"/"drinks" category; specifics belong in the description instead
  (e.g. "Cold drink"). This was an explicit product decision, not an
  oversight — don't reintroduce a food-adjacent category without asking.

## Product preferences (from prior sessions)

- Single-user (the owner).
- No LLM or remote AI calls (see the top of this file).
- Financial writes err on the side of doing nothing: an unreadable message
  or screenshot is refused with a reason, never guessed.
