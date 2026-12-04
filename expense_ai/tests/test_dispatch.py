"""Tests for handlers/dispatch.build_response: the bot always answers, and
writes nothing it didn't understand."""

from __future__ import annotations

import pytest

from expense_ai.database import repository, session_scope
from expense_ai.handlers.dispatch import UNKNOWN_MESSAGE, build_response


def _counts():
    with session_scope() as s:
        return len(repository.list_expenses(s)), len(repository.list_income(s)), len(repository.list_transfers(s))


@pytest.mark.parametrize(
    "text",
    [
        "change the grocery expense to 95000",  # editing a past entry
        "delete today's taxi",
        "show everything over 500000",
        "change grocery expense to 95000",
        "edit last expense 95000",
        "set my savings to 2000000",
        "find taxi 45000",
        "how much did I spend today?",
        "10k taxi and 20k lunch",  # two amounts
        "I have 2,000,000 on my cards",  # a stated balance
        "transfer 200000 from balance to savings",
        "Vali paid back 300000",  # direction unclear
        "15l taxi",  # typo in the amount
        "show me my history",
        "hello",
    ],
)
def test_what_it_cannot_read_gets_guidance_and_writes_nothing(text):
    with session_scope() as s:  # something an accidental delete could remove
        repository.add_expense(s, amount=1, currency="UZS", category="Food", description="keep")
    before = _counts()
    response = build_response(text)
    assert response.text == UNKNOWN_MESSAGE
    assert _counts() == before


@pytest.mark.parametrize(
    "text, expected",
    [
        ("45k taxi", "Expense recorded"),
        ("45k lunch food", "Expense recorded"),
        ("salary 6,000,000", "Income recorded"),
        ("Vali paid me back 300k", "Income recorded"),
        ("paid off my debt 300k", "Expense recorded"),
        ("delete the last expense", "don't have any"),
        ("export this month csv", "Nothing to export"),
    ],
)
def test_every_example_in_the_guidance_actually_works(text, expected):
    assert expected in build_response(text).text


def test_chart_example_is_understood():
    assert build_response("pie chart").text == "Not enough data yet to draw that chart."


def test_a_command_verb_does_not_block_charts():
    assert build_response("show me a pie chart").text == "Not enough data yet to draw that chart."


def test_unplaceable_category_offers_one_tap_fix():
    response = build_response("5000 zzzqqq")
    assert "tap to fix" in response.text
    assert response.reply_markup is not None
