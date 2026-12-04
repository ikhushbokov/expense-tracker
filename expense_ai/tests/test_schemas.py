"""Tests for the parsed-action schemas."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from expense_ai.models.schemas import ExpenseIntent, IncomeIntent


def test_expense_requires_positive_amount():
    with pytest.raises(ValidationError):
        ExpenseIntent(amount=-5, currency="UZS", category="Food")


def test_income_requires_positive_amount():
    with pytest.raises(ValidationError):
        IncomeIntent(amount=0)


def test_expense_category_passes_through_uncoerced():
    """Categories are dynamic (fixed CATEGORIES + anything added via
    /category), which a stateless Pydantic validator can't know about --
    coercing an unknown category to "Other" is finance.coerce_category's
    job, run downstream once a DB session is available."""
    intent = ExpenseIntent(amount=1000, currency="uzs", category="NotARealCategory")
    assert intent.category == "NotARealCategory"
    assert intent.currency == "UZS"
