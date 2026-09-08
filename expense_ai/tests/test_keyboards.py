"""Tests for the shared month/week pagination keyboards (expense_ai/keyboards.py)."""

from __future__ import annotations

import datetime as dt

from expense_ai.keyboards import category_back_keyboard, category_drill_keyboard, month_nav_keyboard, week_nav_keyboard
from expense_ai.periods import week_start

TODAY = dt.date.today()


def test_month_nav_keyboard_hides_next_for_current_month():
    markup = month_nav_keyboard("income", TODAY.year, TODAY.month)
    assert len(markup.inline_keyboard[0]) == 1  # only "prev"
    assert markup.inline_keyboard[0][0].callback_data.startswith("income:")


def test_month_nav_keyboard_shows_next_for_past_month():
    year, month = (TODAY.year - 1, 12) if TODAY.month == 1 else (TODAY.year, TODAY.month - 1)
    markup = month_nav_keyboard("summary_month", year, month)
    assert len(markup.inline_keyboard[0]) == 2
    callback_data = [b.callback_data for b in markup.inline_keyboard[0]]
    assert callback_data[1] == f"summary_month:{TODAY.year:04d}-{TODAY.month:02d}"


def test_week_nav_keyboard_hides_next_for_current_week():
    monday = week_start(TODAY)
    markup = week_nav_keyboard("summary_week", monday)
    assert len(markup.inline_keyboard[0]) == 1


def test_week_nav_keyboard_shows_next_for_past_week():
    monday = week_start(TODAY) - dt.timedelta(days=7)
    markup = week_nav_keyboard("summary_week", monday)
    assert len(markup.inline_keyboard[0]) == 2
    callback_data = [b.callback_data for b in markup.inline_keyboard[0]]
    assert callback_data == [
        f"summary_week:{(monday - dt.timedelta(days=7)).isoformat()}",
        f"summary_week:{week_start(TODAY).isoformat()}",
    ]


def test_category_drill_keyboard_keeps_nav_row_and_adds_category_buttons():
    nav = month_nav_keyboard("summary_month", TODAY.year, TODAY.month)
    markup = category_drill_keyboard(
        nav, period_type="month", period_value="2026-08", categories=["Food", "Transport"]
    )
    assert markup.inline_keyboard[0] == nav.inline_keyboard[0]  # nav row preserved first
    category_row = markup.inline_keyboard[1]
    assert [b.text for b in category_row] == ["Food", "Transport"]
    assert [b.callback_data for b in category_row] == ["catdrill:month:2026-08:Food", "catdrill:month:2026-08:Transport"]


def test_category_drill_keyboard_wraps_at_three_per_row():
    nav = month_nav_keyboard("summary_month", TODAY.year, TODAY.month)
    categories = ["Food", "Transport", "Gym", "Bills"]
    markup = category_drill_keyboard(nav, period_type="month", period_value="2026-08", categories=categories)
    assert len(markup.inline_keyboard[1]) == 3
    assert len(markup.inline_keyboard[2]) == 1


def test_category_drill_keyboard_deduplicates_category_shown_in_multiple_currencies():
    """A category can appear twice in category_totals if it has expenses in
    more than one currency -- only one button should be shown for it, since
    the drill-down lists every currency together."""
    nav = month_nav_keyboard("summary_month", TODAY.year, TODAY.month)
    markup = category_drill_keyboard(
        nav, period_type="month", period_value="2026-08", categories=["Food", "Food", "Transport"]
    )
    category_row = markup.inline_keyboard[1]
    assert [b.text for b in category_row] == ["Food", "Transport"]


def test_category_drill_keyboard_with_no_categories_only_has_nav_row():
    nav = month_nav_keyboard("summary_month", TODAY.year, TODAY.month)
    markup = category_drill_keyboard(nav, period_type="month", period_value="2026-08", categories=[])
    assert len(markup.inline_keyboard) == 1


def test_category_back_keyboard_encodes_period():
    markup = category_back_keyboard(period_type="week", period_value="2026-08-03")
    assert len(markup.inline_keyboard) == 1
    assert len(markup.inline_keyboard[0]) == 1
    assert markup.inline_keyboard[0][0].callback_data == "catback:week:2026-08-03"
