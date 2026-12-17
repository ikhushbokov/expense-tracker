"""Turns a typed message into a bot reply.

``build_response`` parses the text with local_parser (the only parser --
there is no model or network call), performs the DB action it implies and
returns a ``BotResponse``. It always returns a reply: anything the parser
isn't sure about writes nothing and answers with UNKNOWN_MESSAGE.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from expense_ai.database import repository, session_scope
from expense_ai.finance import coerce_category, format_amount, get_balances, known_categories
from expense_ai.handlers.common import restrict_to_owner
from expense_ai.handlers.edit_search import handle_delete, handle_export
from expense_ai.local_parser import try_parse_locally
from expense_ai.models.schemas import ChartIntent, DeleteIntent, ExportIntent
from expense_ai.reports import CHART_GENERATORS

logger = logging.getLogger(__name__)

UNKNOWN_MESSAGE = (
    "I didn't record anything — I couldn't read that safely.\n\n"
    "What I understand (one amount per message, 10 words at most):\n"
    "• Expense: 45k taxi\n"
    "• Expense with a category: 45k lunch food\n"
    "• Income: salary 6,000,000\n"
    "• Loans: \"Vali paid me back 300k\" (income), \"paid off my debt 300k\" (expense)\n"
    "• Undo: delete the last expense (or income, or transfer)\n"
    "• Export or chart: export this month csv, pie chart\n\n"
    "Balances and summaries are commands: /budget, /today, /month. "
    "To correct your balance use /sync."
)


@dataclass
class BotResponse:
    text: str | None = None
    photo_path: Path | None = None
    document_path: Path | None = None
    document_caption: str | None = None
    reply_markup: InlineKeyboardMarkup | None = None


def category_keyboard(expense_id: int, categories: list[str]) -> InlineKeyboardMarkup:
    rows, row = [], []
    for category in categories:
        row.append(InlineKeyboardButton(category, callback_data=f"recat:{expense_id}:{category}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


@restrict_to_owner
async def handle_recategorize_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles the one-tap category fix attached to an expense whose
    category the parser couldn't resolve (logged as "Other" -- see
    build_response and balance_sync's missed-expense flow).

    Answering the tap only stops the button's spinner, and Telegram refuses
    it once the tap is old (the bot was offline, the link was down). That
    used to abort here and lose the choice, so the answer is best-effort.
    Only this callback does that: a category is safe to apply late, while a
    /sync correction from an old screenshot is not."""
    query = update.callback_query
    if query is None or query.data is None:
        return
    try:
        await query.answer()
    except TelegramError as exc:
        logger.warning("Couldn't answer a category tap, applying it anyway: %s", exc)

    _, expense_id_str, category = query.data.split(":", 2)
    with session_scope() as session:
        expense = repository.update_expense(session, int(expense_id_str), category=category)
        if expense is None:
            await query.edit_message_text("That expense no longer exists.")
            return
        balance = get_balances(session).get(expense.currency, 0.0)

    await query.edit_message_text(
        "✅ Expense recorded\n\n"
        f"Amount: {format_amount(expense.amount, expense.currency)}\n"
        f"Category: {expense.category}\n"
        f"Description: {expense.description or '-'}\n\n"
        f"Current balance: {format_amount(balance, expense.currency)}"
    )


def build_response(text: str) -> BotResponse:
    """Parse ``text``, perform whatever DB action it implies, and return
    the reply. Nothing is written when the parser isn't sure."""
    with session_scope() as session:
        intent = try_parse_locally(session, text)
    if intent is None:
        logger.info("Not understood, nothing recorded: %r", text)
        return BotResponse(text=UNKNOWN_MESSAGE)
    logger.info("Parsed %r -> %r", text, intent)

    if intent.type == "expense":
        with session_scope() as session:
            category = coerce_category(session, intent.category)
            expense = repository.add_expense(
                session,
                amount=intent.amount,
                currency=intent.currency,
                category=category,
                description=intent.description,
                source="text",
            )
            session.flush()
            balance = get_balances(session).get(intent.currency, 0.0)
            categories = known_categories(session) if not intent.category_confirmed else []
        text_reply = (
            "✅ Expense recorded\n\n"
            f"Amount: {format_amount(expense.amount, expense.currency)}\n"
            f"Category: {expense.category}\n"
            f"Description: {expense.description or '-'}\n\n"
            f"Current balance: {format_amount(balance, intent.currency)}"
        )
        markup = None
        if not intent.category_confirmed:
            # local_parser.py couldn't confidently resolve a category (new
            # vocabulary) -- logged as "Other"; one tap fixes it.
            text_reply += "\n\nNot sure about the category — tap to fix it:"
            markup = category_keyboard(expense.id, categories)
        return BotResponse(text=text_reply, reply_markup=markup)

    if intent.type == "income":
        with session_scope() as session:
            income = repository.add_income(
                session, amount=intent.amount, currency=intent.currency, description=intent.description
            )
            session.flush()
            balance = get_balances(session).get(intent.currency, 0.0)
        return BotResponse(
            text=(
                "\U0001F4B0 Income recorded\n\n"
                f"Amount: {format_amount(income.amount, income.currency)}\n"
                f"Description: {income.description or '-'}\n\n"
                f"Current balance: {format_amount(balance, intent.currency)}"
            )
        )

    if intent.type == "delete":
        assert isinstance(intent, DeleteIntent)
        return BotResponse(text=handle_delete(intent))

    if intent.type == "export":
        assert isinstance(intent, ExportIntent)
        caption, file_path = handle_export(intent)
        if file_path is None:
            return BotResponse(text=caption)
        return BotResponse(document_path=file_path, document_caption=caption)

    if intent.type == "chart":
        assert isinstance(intent, ChartIntent)
        with session_scope() as session:
            generator = CHART_GENERATORS[intent.chart_type]
            chart_path = generator(session, period=intent.period)
        if chart_path is None:
            return BotResponse(text="Not enough data yet to draw that chart.")
        return BotResponse(photo_path=chart_path)

    return BotResponse(text=UNKNOWN_MESSAGE)


async def send_response_via_message(message: Message, response: BotResponse, *, prefix: str = "") -> None:
    if response.photo_path is not None:
        with response.photo_path.open("rb") as f:
            await message.reply_photo(photo=f, caption=prefix or None)
    elif response.document_path is not None:
        with response.document_path.open("rb") as f:
            await message.reply_document(
                document=f, filename=response.document_path.name, caption=prefix + (response.document_caption or "")
            )
    else:
        await message.reply_text(prefix + (response.text or ""), reply_markup=response.reply_markup)
