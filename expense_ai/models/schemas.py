"""The typed actions a message can parse into (see local_parser.py), plus
the starting category list. Validating through these keeps a parser bug
from writing nonsense such as a non-positive amount.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

CATEGORIES: list[str] = [
    "Food",
    "Transport",
    "Gym",
    "Supplements",
    "Health",
    "Entertainment",
    "Shopping",
    "Education",
    "Bills",
    "Rent",
    "Restaurants",
    "Electronics",
    "Subscriptions",
    "Travel",
    "Family",
    "Gifts",
    "Charity",
    "Other",
]

class ExpenseIntent(BaseModel):
    """``category`` is intentionally NOT validated against a fixed list
    here: categories are dynamic (fixed CATEGORIES plus whatever's been
    added via /category), which a stateless Pydantic validator can't know
    about. Every caller that stores an expense is expected to run the
    category through finance.coerce_category, which has DB access, first.

    ``category_confirmed`` is False only when local_parser.py logged this
    as "Other" because it couldn't confidently resolve a real category (not
    because the user said "Other") -- callers use that to attach a one-tap
    recategorize prompt."""

    type: Literal["expense"] = "expense"
    amount: float = Field(gt=0)
    currency: str = "UZS"
    category: str = "Other"
    description: str = ""
    category_confirmed: bool = True

    @field_validator("currency")
    @classmethod
    def _upper_currency(cls, v: str) -> str:
        return v.upper().strip() if v else "UZS"


class IncomeIntent(BaseModel):
    type: Literal["income"] = "income"
    amount: float = Field(gt=0)
    currency: str = "UZS"
    description: str = ""

    @field_validator("currency")
    @classmethod
    def _upper_currency(cls, v: str) -> str:
        return v.upper().strip() if v else "UZS"


class DeleteIntent(BaseModel):
    """Undo the most recent entry of one kind."""

    type: Literal["delete"] = "delete"
    target: Literal["last_expense", "last_income", "last_transfer"] = "last_expense"


class ExportIntent(BaseModel):
    type: Literal["export"] = "export"
    format: Literal["csv", "xlsx", "json", "pdf"] = "csv"
    period: Literal["this_week", "this_month", "last_month", "all_time"] = "all_time"


class ChartIntent(BaseModel):
    type: Literal["chart"] = "chart"
    chart_type: Literal[
        "category_pie", "monthly_spending", "weekly_spending", "balance_over_time"
    ] = "category_pie"
    period: Literal["this_week", "this_month", "last_month", "all_time"] = "this_month"


AnyIntent = ExpenseIntent | IncomeIntent | DeleteIntent | ExportIntent | ChartIntent
