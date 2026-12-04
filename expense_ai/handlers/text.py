"""Routes incoming text messages: either the description the bot just asked
for (after /sync's "log missed" button), or a normal message to parse."""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from expense_ai.database import repository, session_scope
from expense_ai.handlers.balance_sync import SYNC_PENDING_WINDOW_SECONDS, handle_missed_transaction_description
from expense_ai.handlers.common import restrict_to_owner
from expense_ai.handlers.dispatch import build_response, send_response_via_message


@restrict_to_owner
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None or not message.text:
        return

    text = message.text.strip()
    if not text:
        return

    with session_scope() as session:
        pending_missed = repository.pop_pending_missed_transaction(
            session, chat_id=message.chat_id, max_age_seconds=SYNC_PENDING_WINDOW_SECONDS
        )
    if pending_missed is not None:
        await handle_missed_transaction_description(
            message, pending_missed.kind, pending_missed.amount, pending_missed.currency, text
        )
        return

    await send_response_via_message(message, build_response(text))
