"""Trial: the latest /sync read shown as a Telegram HTML widget (Bot API 10.4).

/syncwidget sends the most recent screenshot read as a widget with one
button per card. A tap sends a widget request ("t:{read_id}:{index}"); the
bot flips that card in the read, recomputes the totals and pushes the new
state with editMessageWidgetData, then answers the request. The widget's
script only displays the preformatted strings it is given -- all arithmetic
stays in Python, as everywhere else in /sync.

It is read-only on money: there is no apply or log-missed button, and it
works on its own copy of the read, so toggling here can never change the
note of a real "Sync anyway" correction made from the normal /sync message.

python-telegram-bot 21.10 predates widgets (it speaks Bot API 8.2), so the
methods are called with Bot.do_api_request, and the "widget_query" update
arrives unparsed in Update.api_kwargs. bot.py has to ask for that update type
in allowed_updates, or Telegram never sends the taps.
"""

from __future__ import annotations

import json
import logging

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from expense_ai.config import settings
from expense_ai.database import repository, session_scope
from expense_ai.finance import format_amount, get_balances
from expense_ai.handlers.balance_sync import NOTHING_LEFT_TO_COUNT_MESSAGE, _card_name, _toggle
from expense_ai.handlers.common import restrict_to_owner

logger = logging.getLogger(__name__)

# Telegram's limits for a widget's state and for a request's data.
MAX_STATE_BYTES = 1024
MAX_REQUEST_BYTES = 64

EXPIRED_MESSAGE = "This widget is too old. Send /syncwidget again."
NOT_YOURS_MESSAGE = "This bot is private."

WIDGET_CAPTION = (
    "\U0001F9EA Trial: tap a card to count it or leave it out. "
    "Nothing here changes your balance; use /sync for that."
)

# The widget page. The HTML itself can never change after sending; it redraws
# from TelegramWidget.chatData (a JSON string the bot writes) whenever the bot
# changes it. Built with textContent only, so no state text is parsed as HTML.
WIDGET_HTML = """<style>
:root{--fg:#111;--mut:#6b6b6b;--card:#f1f2f4;--on:#1f9d55;--off:#b0b0b0}
@media (prefers-color-scheme: dark){:root{--fg:#ececec;--mut:#9a9a9a;--card:#26282c;--off:#5c5c5c}}
.w{padding:10px 12px;color:var(--fg);font:14px -apple-system,system-ui,sans-serif}
h3{margin:0;font-size:15px}
.sub{color:var(--mut);font-size:12px;margin:2px 0 10px}
.cards{display:grid;grid-template-columns:1fr 1fr;gap:6px}
.card{background:var(--card);color:var(--fg);border:2px solid var(--on);border-radius:10px;padding:8px;text-align:left;font:inherit}
.card.off{border-color:var(--off);opacity:.55}
.card.off .amt{text-decoration:line-through}
.nm{font-weight:600}
.amt{font-size:13px;margin-top:2px}
.tot{margin-top:10px;line-height:1.5}
.row{display:flex;justify-content:space-between;gap:8px}
.row b{font-weight:600}
.note{margin-top:8px;color:var(--mut);font-size:12px}
</style>
<div class="w" id="w"></div>
<script>
const W = window.TelegramWidget;
let busy = false;
let note = '';

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

function row(label, value) {
  const r = el('div', 'row');
  r.appendChild(el('span', null, label));
  r.appendChild(el('b', null, value));
  return r;
}

function render() {
  const root = document.getElementById('w');
  try {
    root.innerHTML = '';
    if (!W) { root.appendChild(el('p', null, 'Open this in Telegram.')); return; }
    let s = null;
    try { s = JSON.parse(W.chatData); } catch (e) {}
    if (!s) { root.appendChild(el('p', null, 'No data yet.')); return; }
    root.appendChild(el('h3', null, 'Sync check (trial)'));
    root.appendChild(el('div', 'sub', 'Screenshot read ' + s.at));
    const grid = el('div', 'cards');
    s.cards.forEach(function (c, i) {
      const b = el('button', c[2] ? 'card' : 'card off');
      b.appendChild(el('div', 'nm', (c[2] ? '\\u2705 ' : '\\u{1F6AB} ') + c[0]));
      b.appendChild(el('div', 'amt', c[1]));
      b.addEventListener('click', function () { tap(s.r, i); });
      grid.appendChild(b);
    });
    root.appendChild(grid);
    const t = el('div', 'tot');
    t.appendChild(row('Cards (' + s.n + ')', s.total));
    t.appendChild(row('Tracked', s.tracked));
    t.appendChild(row('Difference', s.diff));
    root.appendChild(t);
    if (note) root.appendChild(el('div', 'note', note));
  } catch (e) {
    root.textContent = 'Widget error: ' + e;
  }
}

function tap(readId, index) {
  if (busy) return;
  busy = true;
  note = 'Updating\\u2026';
  render();
  W.request('t:' + readId + ':' + index).then(
    function (answer) { busy = false; note = answer && answer.result ? answer.result : ''; render(); },
    function (error) { busy = false; note = 'Request failed: ' + (error && (error.code || error.name) || error); render(); }
  );
}

if (W) W.onEvent('chatDataChanged', render);
render();
</script>
"""


def widget_state(
    *,
    read_id: int,
    amounts: list[float],
    labels: list[str],
    excluded: frozenset[int],
    currency: str,
    current: float,
    read_at: str,
) -> str:
    """The JSON the widget draws from, with every figure preformatted, so
    the widget never does arithmetic. Same total and difference rules as
    balance_sync._render_sync_view."""
    total = round(sum(a for i, a in enumerate(amounts) if i not in excluded), 2)
    delta = round(total - current, 2)
    if delta == 0:
        diff = "in sync"
    else:
        diff = f"{format_amount(abs(delta), currency)} {'missing' if delta < 0 else 'extra'}"
    state = {
        "r": read_id,
        "at": read_at,
        "cards": [
            [_card_name(i, amounts, labels, currency), format_amount(a, currency), 0 if i in excluded else 1]
            for i, a in enumerate(amounts)
        ],
        "n": f"{len(amounts) - len(excluded)} of {len(amounts)}",
        "total": format_amount(total, currency),
        "tracked": format_amount(current, currency),
        "diff": diff,
    }
    text = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    if len(text.encode()) > MAX_STATE_BYTES:
        raise ValueError(f"widget state is {len(text.encode())} bytes, over Telegram's {MAX_STATE_BYTES}")
    return text


def _state_for(read) -> str:
    with session_scope() as session:
        current = get_balances(session, account="balance").get(read.currency, 0.0)
    return widget_state(
        read_id=read.id,
        amounts=list(read.amounts),
        labels=list(read.labels),
        excluded=frozenset(read.excluded),
        currency=read.currency,
        current=current,
        read_at=read.created_at.strftime("%b %d, %H:%M"),
    )


def toggle_widget_card(read_id: int, index: int) -> tuple[str | None, str | None]:
    """(new widget state, None), or (None, message for the widget) when the
    tap can't apply. Writes only the read's exclusion list."""
    with session_scope() as session:
        read = repository.get_sync_read(session, read_id)
        if read is None or not 0 <= index < len(read.amounts):
            return None, EXPIRED_MESSAGE
        updated = _toggle(frozenset(read.excluded), index, len(read.amounts))
        if updated is None:
            return None, NOTHING_LEFT_TO_COUNT_MESSAGE
        read = repository.set_sync_read_excluded(session, read_id, sorted(updated))
        session.flush()
        session.expunge(read)
    return _state_for(read), None


def _parse_request(data: str) -> tuple[int, int] | None:
    parts = (data or "").split(":")
    if len(parts) != 3 or parts[0] != "t" or not parts[1].isdigit() or not parts[2].isdigit():
        return None
    return int(parts[1]), int(parts[2])


@restrict_to_owner
async def handle_sync_widget_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    with session_scope() as session:
        latest = repository.latest_sync_read(session)
        if latest is None:
            await message.reply_text("No screenshot read to show yet. Send /sync and a screenshot first.")
            return
        # Its own copy, so taps here never touch the read a real /sync message uses.
        read = repository.create_sync_read(
            session, currency=latest.currency, amounts=list(latest.amounts), labels=list(latest.labels)
        )
        read.created_at = latest.created_at
        session.flush()
        session.expunge(read)

    try:
        await context.bot.do_api_request(
            "sendWidget",
            api_kwargs={
                "chat_id": message.chat_id,
                "html": WIDGET_HTML,
                "chat_data": _state_for(read),
                "allow_queries": True,
                "caption": WIDGET_CAPTION,
            },
        )
    except TelegramError as exc:
        logger.warning("sendWidget failed: %s", exc)
        await message.reply_text(f"Telegram refused the widget: {exc}")


async def _answer(context: ContextTypes.DEFAULT_TYPE, query_id: str, text: str | None) -> None:
    kwargs = {"widget_query_id": query_id}
    if text:
        kwargs["data"] = text.encode()[:MAX_STATE_BYTES].decode(errors="ignore")
    await context.bot.do_api_request("answerWidgetQuery", api_kwargs=kwargs)


async def handle_widget_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs for every update (TypeHandler in its own group), so it returns
    at once unless the update is a widget tap. Always answers a tap, with
    an error text the widget shows if the tap couldn't apply."""
    query = (update.api_kwargs or {}).get("widget_query")
    if not isinstance(query, dict):
        return
    logger.info("Widget query: %s", query)
    query_id = str(query.get("id", ""))
    sender = (query.get("from") or {}).get("id")
    try:
        if settings.telegram_allowed_user_id is not None and sender != settings.telegram_allowed_user_id:
            logger.warning("Rejected widget query from unauthorized user %s", sender)
            await _answer(context, query_id, NOT_YOURS_MESSAGE)
            return

        parsed = _parse_request(query.get("data", ""))
        if parsed is None:
            await _answer(context, query_id, "Unrecognized request.")
            return

        state, problem = toggle_widget_card(*parsed)
        if state is None:
            await _answer(context, query_id, problem)
            return

        chat_id = (query.get("chat") or {}).get("id", sender)
        await context.bot.do_api_request(
            "editMessageWidgetData",
            api_kwargs={"chat_id": chat_id, "message_id": query["message_id"], "chat_data": state},
        )
        await _answer(context, query_id, None)
    except Exception as exc:  # noqa: BLE001 -- the widget must get an answer, or it waits 15s for TIMEOUT
        logger.exception("Widget query failed")
        try:
            await _answer(context, query_id, f"Bot error: {exc}")
        except Exception:  # noqa: BLE001
            logger.exception("Could not answer widget query")
