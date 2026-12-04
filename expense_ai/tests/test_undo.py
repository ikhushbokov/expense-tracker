"""Tests for undoing the last entry (handlers/edit_search.handle_delete)."""

from __future__ import annotations

import datetime as dt

from expense_ai.database import repository, session_scope
from expense_ai.finance import get_balances, reconcile_balance, transfer_funds
from expense_ai.handlers.edit_search import handle_delete
from expense_ai.models.schemas import DeleteIntent


def test_delete_last_expense_removes_only_the_newest():
    with session_scope() as s:
        repository.add_expense(s, amount=1, currency="UZS", category="Food", description="old",
                               when=dt.datetime(2026, 1, 1))
        repository.add_expense(s, amount=2, currency="UZS", category="Food", description="new",
                               when=dt.datetime(2026, 1, 2))
    assert "Deleted expense" in handle_delete(DeleteIntent(target="last_expense"))
    with session_scope() as s:
        assert [e.description for e in repository.list_expenses(s)] == ["old"]


def test_delete_last_income():
    with session_scope() as s:
        repository.add_income(s, amount=5, currency="UZS", description="pay")
    assert "Deleted income" in handle_delete(DeleteIntent(target="last_income"))
    with session_scope() as s:
        assert repository.list_income(s) == []


def test_delete_last_transfer_removes_a_mistaken_savings_correction():
    with session_scope() as s:
        reconcile_balance(s, total_amount=200, currency="USD", account="savings")

    with session_scope() as s:
        assert get_balances(s, account="savings") == {"USD": 200.0}

    assert "Deleted" in handle_delete(DeleteIntent(target="last_transfer"))

    with session_scope() as s:
        assert get_balances(s, account="savings") == {}
        assert repository.list_transfers(s) == []


def test_delete_last_transfer_after_real_transfer():
    with session_scope() as s:
        reconcile_balance(s, total_amount=1_000_000, currency="UZS", account="balance")

    with session_scope() as s:
        transfer_funds(s, from_account="balance", to_account="savings", amount=200_000, currency="UZS")

    assert "Deleted" in handle_delete(DeleteIntent(target="last_transfer"))

    with session_scope() as s:
        # The real transfer is undone; only the original balance correction remains.
        assert get_balances(s, account="balance") == {"UZS": 1_000_000.0}
        assert get_balances(s, account="savings") == {}


def test_delete_when_there_is_nothing_to_delete():
    for target in ("last_expense", "last_income", "last_transfer"):
        assert "don't have any" in handle_delete(DeleteIntent(target=target)).lower()
