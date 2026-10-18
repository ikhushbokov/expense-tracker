"""Tests for the caption check that routes a photo to balance-sync vs receipt OCR,
and for build_sync_mismatch_response's Python-side summation (given a
cards-screenshot data URL -- the LLM only ever lists individual balances)."""

from __future__ import annotations

import asyncio

from expense_ai.database import session_scope
from expense_ai.finance import reconcile_balance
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


def test_receipt_style_caption_is_not_a_sync():
    assert not is_sync_photo("lunch with team")


class _FakeLLMClient:
    """Stands in for expense_ai.llm.llm_client: returns a fixed
    {"amounts": [...], "currency": ...} instead of calling out. Accepts
    (and ignores) image_data_url/response_schema so it matches
    complete_json's real signature."""

    def __init__(self, amounts, currency="UZS"):
        self._amounts = amounts
        self._currency = currency

    async def complete_json(self, system_prompt, user_prompt, temperature=0.1, image_data_url=None, response_schema=None):
        return {"amounts": self._amounts, "currency": self._currency}


_DUMMY_IMAGE_DATA_URL = "data:image/jpeg;base64,dGVzdA=="


def test_sums_extracted_amounts_in_python_not_via_llm(monkeypatch):
    """The exact real-incident regression check: the LLM lists each card
    balance (never asked to add them), and Python computes the total --
    this is the fix for a wrong LLM-computed total that hit production
    twice. 968.32 + 15,181.58 + 1,484,109.58 + 1,054,826.06 = 2,555,085.54."""
    amounts = [968.32, 15181.58, 1484109.58, 1054826.06]
    monkeypatch.setattr(balance_sync, "llm_client", _FakeLLMClient(amounts))

    with session_scope() as s:
        reconcile_balance(s, total_amount=1669486.20, currency="UZS", account="balance")

    text, markup = asyncio.run(balance_sync.build_sync_mismatch_response(_DUMMY_IMAGE_DATA_URL))
    assert "2,555,085.54" in text
    assert markup is not None


def test_no_amounts_found_abstains_gracefully(monkeypatch):
    monkeypatch.setattr(balance_sync, "llm_client", _FakeLLMClient([]))

    text, markup = asyncio.run(balance_sync.build_sync_mismatch_response(_DUMMY_IMAGE_DATA_URL))
    assert "couldn't confidently total" in text
    assert markup is None


# --- "What was this for?" reply after "Log missed expense" -----------------


class _FakeMessage:
    def __init__(self):
        self.replies: list[str] = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)


def _seed_history_for_local_parser():
    """Two groceries + two taxi rows: enough votes (>= _MIN_VOTES) for the
    local parser to place those words from history alone."""
    from expense_ai.database import repository

    with session_scope() as s:
        for description in ("Groceries", "Groceries run"):
            repository.add_expense(s, amount=1, currency="UZS", category="Food", description=description)
        for description in ("Taxi", "Taxi ride"):
            repository.add_expense(s, amount=1, currency="UZS", category="Transport", description=description)


def _enable_local_parser(monkeypatch):
    from expense_ai import local_parser

    monkeypatch.setattr(local_parser.settings, "local_parser_enabled", True)


def _last_expense():
    from expense_ai.database import repository

    with session_scope() as s:
        e = repository.last_expense(s)
        return e.category, e.description, e.amount


def test_missed_expense_is_categorized_locally_when_the_llm_is_down(monkeypatch):
    """Regression: with the provider returning 404 every missed expense was
    logged as "Other" -- "Groceries" included, a word local_parser resolves
    from history. The LLM must not even be consulted when local resolves."""
    _enable_local_parser(monkeypatch)
    _seed_history_for_local_parser()

    async def llm_must_not_run(_text):
        raise AssertionError("parse_message was called although the local parser could place it")

    monkeypatch.setattr(balance_sync, "parse_message", llm_must_not_run)
    message = _FakeMessage()
    asyncio.run(balance_sync.handle_missed_transaction_description(message, "expense", 179562.0, "UZS", "Groceries"))

    assert _last_expense() == ("Food", "Groceries", 179562.0)
    assert "(Food)" in message.replies[0]


def test_missed_expense_keeps_the_users_own_wording_as_the_description(monkeypatch):
    _enable_local_parser(monkeypatch)
    _seed_history_for_local_parser()
    monkeypatch.setattr(balance_sync, "parse_message", lambda _t: (_ for _ in ()).throw(AssertionError("LLM called")))

    asyncio.run(
        balance_sync.handle_missed_transaction_description(_FakeMessage(), "expense", 26924.0, "UZS", "transportation expenses, taxi")
    )
    category, description, _ = _last_expense()
    assert category == "Transport"
    assert description == "transportation expenses, taxi"  # not the parser's capitalized token list


def test_explicit_trailing_category_word_is_honoured(monkeypatch):
    """No history needed -- "... education" names the category outright."""
    _enable_local_parser(monkeypatch)
    monkeypatch.setattr(balance_sync, "parse_message", lambda _t: (_ for _ in ()).throw(AssertionError("LLM called")))

    asyncio.run(balance_sync.handle_missed_transaction_description(_FakeMessage(), "expense", 1600000.0, "UZS", "driver license fee education"))
    assert _last_expense()[0] == "Education"


def test_falls_back_to_the_llm_when_local_is_unsure(monkeypatch):
    from expense_ai.models.schemas import ExpenseIntent

    _enable_local_parser(monkeypatch)  # empty history -> local abstains

    async def fake_llm(_text):
        return ExpenseIntent(amount=5000, category="Bills", description="Transaction commission")

    monkeypatch.setattr(balance_sync, "parse_message", fake_llm)
    asyncio.run(balance_sync.handle_missed_transaction_description(_FakeMessage(), "expense", 5000.0, "UZS", "bank thing"))
    assert _last_expense() == ("Bills", "Transaction commission", 5000.0)


def test_falls_back_to_other_when_local_is_unsure_and_the_llm_is_down(monkeypatch):
    from expense_ai.llm import LLMError

    _enable_local_parser(monkeypatch)

    async def llm_down(_text):
        raise LLMError("404 model not found")

    monkeypatch.setattr(balance_sync, "parse_message", llm_down)
    asyncio.run(balance_sync.handle_missed_transaction_description(_FakeMessage(), "expense", 5000.0, "UZS", "something odd"))
    assert _last_expense() == ("Other", "something odd", 5000.0)


def test_local_parser_off_leaves_the_old_llm_only_behaviour(monkeypatch):
    """LOCAL_PARSER_ENABLED=false must still mean "don't use the local
    parser" here too, not a silent exception for this one flow."""
    from expense_ai import local_parser
    from expense_ai.models.schemas import ExpenseIntent

    monkeypatch.setattr(local_parser.settings, "local_parser_enabled", False)
    _seed_history_for_local_parser()
    calls = []

    async def fake_llm(text):
        calls.append(text)
        return ExpenseIntent(amount=1, category="Shopping", description="Groceries")

    monkeypatch.setattr(balance_sync, "parse_message", fake_llm)
    asyncio.run(balance_sync.handle_missed_transaction_description(_FakeMessage(), "expense", 1.0, "UZS", "Groceries"))
    assert len(calls) == 1
    assert _last_expense()[0] == "Shopping"
