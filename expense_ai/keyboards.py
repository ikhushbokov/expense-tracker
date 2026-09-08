"""Shared ◀/▶ inline-keyboard builders for paging month- or week-scoped views
(e.g. /month, /week, /income). ``callback_prefix`` becomes the callback_data
prefix -- e.g. "income" -> "income:2026-06" -- parsed back by the matching
callback handler in handlers/. Mirrors expense_ai/history.py's day_keyboard,
generalized to month/week granularity and reused across features instead of
duplicated per feature.
"""

from __future__ import annotations

import calendar
import datetime as dt

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from expense_ai.periods import shift_month, week_start


def month_nav_keyboard(callback_prefix: str, year: int, month: int) -> InlineKeyboardMarkup:
    """Never pages past the current month."""
    prev_year, prev_month = shift_month(year, month, -1)
    buttons = [
        InlineKeyboardButton(
            f"◀ {calendar.month_abbr[prev_month]} {prev_year}",
            callback_data=f"{callback_prefix}:{prev_year:04d}-{prev_month:02d}",
        )
    ]
    today = dt.date.today()
    if (year, month) < (today.year, today.month):
        next_year, next_month = shift_month(year, month, 1)
        buttons.append(
            InlineKeyboardButton(
                f"{calendar.month_abbr[next_month]} {next_year} ▶",
                callback_data=f"{callback_prefix}:{next_year:04d}-{next_month:02d}",
            )
        )
    return InlineKeyboardMarkup([buttons])


def week_nav_keyboard(callback_prefix: str, monday: dt.date) -> InlineKeyboardMarkup:
    """Never pages past the current week. ``monday`` is that week's Monday."""
    prev_monday = monday - dt.timedelta(days=7)
    buttons = [
        InlineKeyboardButton(
            f"◀ Week of {prev_monday.strftime('%b %d')}",
            callback_data=f"{callback_prefix}:{prev_monday.isoformat()}",
        )
    ]
    if monday < week_start(dt.date.today()):
        next_monday = monday + dt.timedelta(days=7)
        buttons.append(
            InlineKeyboardButton(
                f"Week of {next_monday.strftime('%b %d')} ▶",
                callback_data=f"{callback_prefix}:{next_monday.isoformat()}",
            )
        )
    return InlineKeyboardMarkup([buttons])


def category_drill_keyboard(
    nav_markup: InlineKeyboardMarkup, *, period_type: str, period_value: str, categories: list[str]
) -> InlineKeyboardMarkup:
    """A /month or /week summary's nav row(s) (prev/next, see
    month_nav_keyboard/week_nav_keyboard above) plus one button per
    category -- tapping one drills into that category's individual
    expenses for the same period (handlers/summary.py's
    handle_category_drill_callback). ``period_type`` is "month" or "week";
    ``period_value`` is "YYYY-MM" or the week's Monday in ISO format --
    same encoding month_nav_keyboard/week_nav_keyboard already use for
    "summary_month:"/"summary_week:", reused here so the drill callback
    can jump straight back into the right period.

    Deduplicates by category name (a category can appear more than once in
    category_totals if it has expenses in more than one currency) since
    the drill-down itself lists every currency together -- one button per
    category, not per currency.
    """
    rows = list(nav_markup.inline_keyboard)
    seen: set[str] = set()
    row: list[InlineKeyboardButton] = []
    for category in categories:
        if category in seen:
            continue
        seen.add(category)
        row.append(
            InlineKeyboardButton(category, callback_data=f"catdrill:{period_type}:{period_value}:{category}")
        )
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def category_back_keyboard(*, period_type: str, period_value: str) -> InlineKeyboardMarkup:
    """Single "back to the summary" button shown on a category drill-down
    view -- see category_drill_keyboard above for the callback encoding."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("◀ Back to summary", callback_data=f"catback:{period_type}:{period_value}")]]
    )
