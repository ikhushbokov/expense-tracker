"""Tests for the caption check that routes a photo to balance-sync, the
sync reply built from a card read, and the "what was this for?" follow-up."""

from __future__ import annotations

import asyncio

from expense_ai.card_ocr import CardRead, UnreadableScreenshot
from expense_ai.database import repository, session_scope
from expense_ai.finance import get_balances, reconcile_balance
from expense_ai.handlers import balance_sync
from expense_ai.handlers.balance_sync import is_sync_photo


def test_matches_plain_sync_caption():
    assert is_sync_photo("sync")


def test_matches_slash_command_style_caption():
    assert is_sync_photo("/sync")


def test_matches_case_insensitively_with_trailing_words():
    assert is_sync_photo("Sync my cards please")


def test_no_caption_is_not_a_sync():
    assert not is_sync_photo(None)
    assert not is_sync_photo("")


def test_unrelated_caption_is_not_a_sync():
    assert not is_sync_photo("lunch with team")


def _fake_read(monkeypatch, amounts):
    read = CardRead(items=[(None, a) for a in amounts], cards=frozenset())

    async def fake_extract(_image_bytes, _expected):
        return read

    monkeypatch.setattr(balance_sync, "extract_card_read", fake_extract)


def _unreadable(monkeypatch, reason):
    async def fake_extract(_image_bytes, _expected):
        raise UnreadableScreenshot(reason)

    monkeypatch.setattr(balance_sync, "extract_card_read", fake_extract)


def test_sums_the_card_balances_in_python(monkeypatch):
    """968.32 + 15,181.58 + 1,484,109.58 + 1,054,826.06 = 2,555,085.54."""
    _fake_read(monkeypatch, [968.32, 15181.58, 1484109.58, 1054826.06])
    with session_scope() as s:
        reconcile_balance(s, total_amount=1669486.20, currency="UZS", account="balance")

    text, markup = asyncio.run(balance_sync.build_sync_mismatch_response(b"img"))
    assert "2,555,085.54" in text
    assert markup is not None


def test_unreadable_screenshot_explains_why_and_changes_nothing(monkeypatch):
    """There is no fallback reader: the reply carries the reason, offers no
    buttons, and neither the balance nor a stored read is created."""
    _unreadable(monkeypatch, "I couldn't find card 3333 in it.")
    with session_scope() as s:
        reconcile_balance(s, total_amount=500, currency="UZS", account="balance")

    text, markup = asyncio.run(balance_sync.build_sync_mismatch_response(b"img"))

    assert markup is None
    assert "nothing was changed" in text
    assert "I couldn't find card 3333 in it." in text
    with session_scope() as s:
        assert get_balances(s, account="balance") == {"UZS": 500.0}
        assert len(repository.list_transfers(s)) == 1  # only the seed
        assert repository.get_sync_read(s, 1) is None


# --- "What was this for?" reply after "Log missed expense" -----------------


class _FakeMessage:
    def __init__(self):
        self.replies: list[str] = []
        self.markups: list = []

    async def reply_text(self, text, reply_markup=None):
        self.replies.append(text)
        self.markups.append(reply_markup)


def _seed_history():
    """Two groceries + two taxi rows: enough votes (>= _MIN_VOTES) for the
    parser to place those words from history alone."""
    with session_scope() as s:
        for description in ("Groceries", "Groceries run"):
            repository.add_expense(s, amount=1, currency="UZS", category="Food", description=description)
        for description in ("Taxi", "Taxi ride"):
            repository.add_expense(s, amount=1, currency="UZS", category="Transport", description=description)


def _last_expense():
    with session_scope() as s:
        e = repository.last_expense(s)
        return e.category, e.description, e.amount


def _reply(kind, amount, description):
    message = _FakeMessage()
    asyncio.run(balance_sync.handle_missed_transaction_description(message, kind, amount, "UZS", description))
    return message


def test_missed_expense_is_categorized_from_history():
    _seed_history()
    message = _reply("expense", 179562.0, "Groceries")
    assert _last_expense() == ("Food", "Groceries", 179562.0)
    assert "(Food)" in message.replies[0]
    assert message.markups[0] is None  # placed confidently, nothing to fix


def test_missed_expense_keeps_the_users_own_wording_as_the_description():
    _seed_history()
    _reply("expense", 26924.0, "transportation expenses, taxi")
    category, description, _ = _last_expense()
    assert category == "Transport"
    assert description == "transportation expenses, taxi"  # not the parser's capitalized token list


def test_explicit_trailing_category_word_is_honoured():
    """No history needed -- "... education" names the category outright."""
    _reply("expense", 1600000.0, "driver license fee education")
    assert _last_expense()[0] == "Education"


def test_unplaceable_missed_expense_is_other_with_one_tap_category_buttons():
    message = _reply("expense", 5000.0, "something odd")
    assert _last_expense() == ("Other", "something odd", 5000.0)
    buttons = [b.callback_data for row in message.markups[0].inline_keyboard for b in row]
    with session_scope() as s:
        expense_id = repository.last_expense(s).id
    assert f"recat:{expense_id}:Food" in buttons


def test_missed_income_is_logged_with_the_reply_as_description():
    message = _reply("income", 9000.0, "cashback")
    with session_scope() as s:
        income = repository.last_income(s)
        assert (income.description, income.amount) == ("cashback", 9000.0)
    assert message.markups[0] is None
