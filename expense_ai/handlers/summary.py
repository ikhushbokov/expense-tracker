"""Pagination for the /month and /week spending-summary cards, plus the
per-category drill-down: tapping a category button on the summary swaps
the card for that category's individual expenses over the same period
(date, amount, description), with a "back" button that restores the
summary exactly as it was -- including the month/week nav row and the
full category button grid.

month_summary_view/week_summary_view build the (text, markup) pair for
a period; handle_month_command/handle_week_command in commands.py call
these too, so the very first /month or /week message already has the
category buttons rather than only gaining them after a page/drill round
trip.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy.orm import Session
from telegram import InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from expense_ai.database import session_scope
from expense_ai.finance import build_summary_for_range, month_over_month_insights, render_category_detail, render_summary
from expense_ai.handlers.common import restrict_to_owner
from expense_ai.keyboards import category_back_keyboard, category_drill_keyboard, month_nav_keyboard, week_nav_keyboard
from expense_ai.periods import month_range, week_range


def month_summary_view(session: Session, year: int, month: int) -> tuple[str, InlineKeyboardMarkup]:
    start, end = month_range(year, month)
    label = start.strftime("%B %Y")
    summary = build_summary_for_range(session, start=start, end=end, label=label)
    insights = month_over_month_insights(session, year=year, month=month)

    text = render_summary(summary)
    if insights:
        text += "\n\nCompared to last month\n" + "\n".join(insights)

    nav = month_nav_keyboard("summary_month", year, month)
    categories = [c.category for c in summary.category_totals]
    markup = category_drill_keyboard(nav, period_type="month", period_value=f"{year:04d}-{month:02d}", categories=categories)
    return text, markup


def week_summary_view(session: Session, monday: dt.date) -> tuple[str, InlineKeyboardMarkup]:
    start, end = week_range(monday)
    label = f"Week of {monday.strftime('%b %d, %Y')}"
    summary = build_summary_for_range(session, start=start, end=end, label=label)

    nav = week_nav_keyboard("summary_week", monday)
    categories = [c.category for c in summary.category_totals]
    markup = category_drill_keyboard(nav, period_type="week", period_value=monday.isoformat(), categories=categories)
    return render_summary(summary), markup


@restrict_to_owner
async def handle_month_summary_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.data is None:
        return
    await query.answer()

    year_str, month_str = query.data.removeprefix("summary_month:").split("-")
    year, month = int(year_str), int(month_str)
    with session_scope() as session:
        text, markup = month_summary_view(session, year, month)
    await query.edit_message_text(text, reply_markup=markup)


@restrict_to_owner
async def handle_week_summary_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.data is None:
        return
    await query.answer()

    monday = dt.date.fromisoformat(query.data.removeprefix("summary_week:"))
    with session_scope() as session:
        text, markup = week_summary_view(session, monday)
    await query.edit_message_text(text, reply_markup=markup)


@restrict_to_owner
async def handle_category_drill_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """"catdrill:{month|week}:{period_value}:{category}" -- see
    keyboards.category_drill_keyboard for how period_value is encoded.
    /category add doesn't restrict characters, so a category name could in
    principle contain ":" -- split with maxsplit=3 so it still lands
    intact as the last field either way, rather than being cut short."""
    query = update.callback_query
    if query is None or query.data is None:
        return
    await query.answer()

    _, period_type, period_value, category = query.data.split(":", 3)
    with session_scope() as session:
        if period_type == "month":
            year, month = map(int, period_value.split("-"))
            start, end = month_range(year, month)
            period_label = start.strftime("%B %Y")
        else:
            monday = dt.date.fromisoformat(period_value)
            start, end = week_range(monday)
            period_label = f"Week of {monday.strftime('%b %d, %Y')}"
        text = render_category_detail(session, category=category, start=start, end=end, period_label=period_label)

    markup = category_back_keyboard(period_type=period_type, period_value=period_value)
    await query.edit_message_text(text, reply_markup=markup)


@restrict_to_owner
async def handle_category_back_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """"catback:{month|week}:{period_value}" -- returns from a category
    drill-down to the summary it came from, exactly as handle_month_
    summary_callback/handle_week_summary_callback would render it."""
    query = update.callback_query
    if query is None or query.data is None:
        return
    await query.answer()

    _, period_type, period_value = query.data.split(":", 2)
    with session_scope() as session:
        if period_type == "month":
            year, month = map(int, period_value.split("-"))
            text, markup = month_summary_view(session, year, month)
        else:
            monday = dt.date.fromisoformat(period_value)
            text, markup = week_summary_view(session, monday)
    await query.edit_message_text(text, reply_markup=markup)
