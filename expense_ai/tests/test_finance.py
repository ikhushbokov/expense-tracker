"""Tests for balance/summary/category-breakdown calculations."""

from __future__ import annotations

import datetime as dt

from expense_ai.database import repository, session_scope
from expense_ai.finance import (
    biggest_expenses,
    category_breakdown,
    coerce_category,
    get_balances,
    known_categories,
    render_category_detail,
    total_expenses_by_currency,
    total_income_by_currency,
)
from expense_ai.models.schemas import CATEGORIES


def test_known_categories_is_fixed_list_when_no_custom_ones():
    with session_scope() as s:
        assert known_categories(s) == CATEGORIES


def test_known_categories_includes_custom_ones_before_other():
    with session_scope() as s:
        repository.add_custom_category(s, "University Contract")
    with session_scope() as s:
        categories = known_categories(s)
    assert "University Contract" in categories
    assert categories[-1] == "Other"
    assert categories.index("University Contract") < categories.index("Other")


def test_coerce_category_keeps_known_category():
    with session_scope() as s:
        assert coerce_category(s, "Food") == "Food"


def test_coerce_category_keeps_custom_category():
    with session_scope() as s:
        repository.add_custom_category(s, "University Contract")
    with session_scope() as s:
        assert coerce_category(s, "University Contract") == "University Contract"


def test_coerce_category_falls_back_to_other():
    with session_scope() as s:
        assert coerce_category(s, "NotARealCategory") == "Other"


def _seed():
    with session_scope() as s:
        repository.add_income(s, amount=6_500_000, currency="UZS", description="Salary")
        repository.add_expense(s, amount=85_000, currency="UZS", category="Food", description="Groceries")
        repository.add_expense(s, amount=420_000, currency="UZS", category="Supplements", description="Protein")
        repository.add_expense(s, amount=35_000, currency="UZS", category="Transport", description="Taxi")


def test_balance_is_income_minus_expenses():
    _seed()
    with session_scope() as s:
        balances = get_balances(s)
    assert balances["UZS"] == 6_500_000 - 85_000 - 420_000 - 35_000


def test_total_expenses_by_currency():
    _seed()
    with session_scope() as s:
        totals = total_expenses_by_currency(s)
    assert totals["UZS"] == 85_000 + 420_000 + 35_000


def test_total_income_by_currency():
    _seed()
    with session_scope() as s:
        totals = total_income_by_currency(s)
    assert totals["UZS"] == 6_500_000


def test_category_breakdown_percentages_sum_to_100():
    _seed()
    with session_scope() as s:
        breakdown = category_breakdown(s)
    total_pct = sum(c.percentage for c in breakdown)
    assert abs(total_pct - 100.0) < 0.01
    assert breakdown[0].category == "Supplements"  # largest first


def test_biggest_expenses_sorted_desc():
    _seed()
    with session_scope() as s:
        top = biggest_expenses(s, limit=2)
    assert [e.amount for e in top] == [420_000, 85_000]


def test_empty_database_has_no_balance():
    with session_scope() as s:
        assert get_balances(s) == {}


def test_render_category_detail_lists_each_expense_with_date_amount_description():
    with session_scope() as s:
        repository.add_expense(
            s, amount=85_000, currency="UZS", category="Food", description="Groceries",
            when=dt.datetime(2026, 8, 5, 12, 0),
        )
        repository.add_expense(
            s, amount=15_000, currency="UZS", category="Food", description="Coffee",
            when=dt.datetime(2026, 8, 20, 9, 30),
        )
        repository.add_expense(
            s, amount=999, currency="UZS", category="Transport", description="Taxi",
            when=dt.datetime(2026, 8, 10, 8, 0),
        )

    with session_scope() as s:
        start, end = dt.datetime(2026, 8, 1), dt.datetime(2026, 9, 1)
        text = render_category_detail(s, category="Food", start=start, end=end, period_label="August 2026")

    assert "Food" in text
    assert "Groceries" in text and "85,000 UZS" in text
    assert "Coffee" in text and "15,000 UZS" in text
    assert "Taxi" not in text  # different category, must not leak in
    assert "Total: 100,000 UZS" in text
    # chronological order: earlier expense (Aug 5) listed before the later one (Aug 20)
    assert text.index("Groceries") < text.index("Coffee")


def test_render_category_detail_with_no_expenses():
    with session_scope() as s:
        start, end = dt.datetime(2026, 8, 1), dt.datetime(2026, 9, 1)
        text = render_category_detail(s, category="Food", start=start, end=end, period_label="August 2026")
    assert "No expenses in this category." in text


def test_render_category_detail_excludes_expenses_outside_the_period():
    with session_scope() as s:
        repository.add_expense(
            s, amount=50_000, currency="UZS", category="Food", description="July grocery run",
            when=dt.datetime(2026, 7, 31, 23, 0),
        )
    with session_scope() as s:
        start, end = dt.datetime(2026, 8, 1), dt.datetime(2026, 9, 1)
        text = render_category_detail(s, category="Food", start=start, end=end, period_label="August 2026")
    assert "July grocery run" not in text
    assert "No expenses in this category." in text
