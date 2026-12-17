"""Tests for the message parser (expense_ai.local_parser)."""

from __future__ import annotations

import pytest

from expense_ai import local_parser
from expense_ai.database import repository, session_scope


def _seed_history():
    # Each keyword appears at least twice -- a single occurrence isn't
    # treated as real evidence (_MIN_VOTES), matching the empirically
    # observed failure mode where a once-seen word guessed wrong.
    with session_scope() as s:
        repository.add_expense(s, amount=1, currency="UZS", category="Transport", description="Taxi ride")
        repository.add_expense(s, amount=1, currency="UZS", category="Transport", description="Taxi")
        repository.add_expense(s, amount=1, currency="UZS", category="Food", description="Groceries")
        repository.add_expense(s, amount=1, currency="UZS", category="Food", description="Groceries run")
        repository.add_expense(s, amount=1, currency="UZS", category="Food", description="Dinner")
        repository.add_expense(s, amount=1, currency="UZS", category="Food", description="Cold drink")
        repository.add_expense(s, amount=1, currency="UZS", category="Entertainment", description="Football")
        repository.add_expense(s, amount=1, currency="UZS", category="Entertainment", description="Football match")


# --- expense ----------------------------------------------------------


def test_plain_expense_resolves_amount_and_category():
    _seed_history()
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "45000 taxi")
    assert intent is not None
    assert intent.type == "expense"
    assert intent.amount == 45000
    assert intent.category == "Transport"
    assert intent.description == "Taxi"


def test_k_suffix_magnitude():
    _seed_history()
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "45k taxi")
    assert intent.amount == 45000


def test_m_suffix_magnitude():
    _seed_history()
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "1.5m football sponsorship")
    assert intent.amount == 1_500_000


def test_comma_grouped_amount():
    _seed_history()
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "Spent 85,000 on groceries")
    assert intent.amount == 85000
    assert intent.category == "Food"


def test_explicit_currency_detected():
    _seed_history()
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "50 usd taxi")
    assert intent.currency == "USD"


def test_default_currency_used_when_unspecified():
    _seed_history()
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "45000 taxi")
    assert intent.currency == local_parser.settings.default_currency


@pytest.mark.parametrize(
    "text",
    [
        "I have 2000000 on my cards",
        "My balance is 3000000",
        "Transfer 200000 from balance to savings",
        "I owe Vali 50000",
        "Loan payment due 100000",
        "Saving 1000000 for a laptop",
        "Change the 45000 expense to groceries",
        "How much did I spend this month?",
        "Delete the 200 usd from savings",
        "Export something confusing about a category",
    ],
)
def test_abstains_on_non_expense_signals(text):
    _seed_history()
    with session_scope() as s:
        assert local_parser.try_parse_locally(s, text) is None


def test_abstains_with_no_amount():
    _seed_history()
    with session_scope() as s:
        assert local_parser.try_parse_locally(s, "Groceries") is None


def test_abstains_with_multiple_amounts():
    _seed_history()
    with session_scope() as s:
        assert local_parser.try_parse_locally(s, "45000 and 5000 for taxi") is None


def test_unresolvable_category_logs_as_other_unconfirmed():
    """An unresolvable category doesn't block logging -- log it now
    as "Other" and let dispatch.py attach a one-tap recategorize prompt
    instead of abstaining."""
    _seed_history()
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "82000 zzqxnotarealword")
    assert intent is not None
    assert intent.type == "expense"
    assert intent.category == "Other"
    assert intent.category_confirmed is False


def test_tied_category_vote_logs_as_other_unconfirmed():
    with session_scope() as s:
        repository.add_expense(s, amount=1, currency="UZS", category="Food", description="snack")
        repository.add_expense(s, amount=1, currency="UZS", category="Shopping", description="snack")
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "12000 snack")
    assert intent is not None
    assert intent.category == "Other"
    assert intent.category_confirmed is False


def test_token_seen_once_logs_as_other_unconfirmed():
    """A word seen exactly once historically isn't real evidence -- found
    empirically: "paid" appeared once under "Other" and once under
    "Subscriptions" in real data, and single-occurrence votes guessed
    wrong both times. See _MIN_VOTES in local_parser.py."""
    with session_scope() as s:
        repository.add_expense(s, amount=1, currency="UZS", category="Other", description="paid off my debt")
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "40000 SSTP paid app")
    assert intent is not None
    assert intent.category == "Other"
    assert intent.category_confirmed is False


def test_accepts_when_token_seen_at_least_twice():
    """The other side of the _MIN_VOTES boundary. Uses "app" rather than
    "paid" as the repeated token: "paid" is a stopword now precisely
    because it describes the transaction, not its category (see
    _STOPWORDS), so it can no longer carry a vote either way."""
    with session_scope() as s:
        repository.add_expense(s, amount=1, currency="UZS", category="Subscriptions", description="app renewal")
        repository.add_expense(s, amount=1, currency="UZS", category="Subscriptions", description="app fee")
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "40000 SSTP paid app")
    assert intent is not None
    assert intent.category == "Subscriptions"


def _seed_phone_bills(*categories):
    with session_scope() as s:
        for category in categories:
            repository.add_expense(s, amount=1, currency="UZS", category=category, description="Phone bill")


def test_history_of_other_never_confirms_itself():
    """Real case: two phone bills left in "Other" made every later one a
    confident "Other", so the recategorize buttons stopped appearing."""
    _seed_phone_bills("Other", "Other", "Other")
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "85k for the phone bill")
        assert local_parser.categorize_description(s, "phone bill") is None
    assert intent.category == "Other"
    assert intent.category_confirmed is False


def test_recategorized_history_places_the_next_one():
    _seed_phone_bills("Bills", "Bills", "Bills", "Other")
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "85k for the phone bill")
    assert intent.category == "Bills"
    assert intent.category_confirmed is True


def test_typing_other_explicitly_is_still_confirmed():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "85k phone bill other")
    assert intent.category == "Other"
    assert intent.category_confirmed is True


def test_abstains_on_long_message():
    _seed_history()
    text = "45000 " + " ".join(["taxi"] * 15)
    with session_scope() as s:
        assert local_parser.try_parse_locally(s, text) is None


def test_no_history_at_all_logs_as_other_unconfirmed():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "45000 taxi")
    assert intent is not None
    assert intent.category == "Other"
    assert intent.category_confirmed is False


def test_explicit_trailing_category_works_with_zero_history():
    """The whole point of an explicit category word: no need for
    _MIN_VOTES worth of prior history, unlike inferred categorization."""
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "45000 lunch food")
    assert intent is not None
    assert intent.category == "Food"
    assert intent.description == "Lunch"


def test_explicit_category_is_case_insensitive():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "45000 lunch FOOD")
    assert intent.category == "Food"


def test_explicit_category_with_multi_word_description():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "1000000 university contract education")
    assert intent is not None
    assert intent.category == "Education"
    assert intent.description == "University contract"


def test_explicit_category_with_no_description_words_falls_back_to_category_name():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "45000 other")
    assert intent is not None
    assert intent.category == "Other"
    assert intent.description == "Other"


def test_stopwords_do_not_outvote_meaningful_words():
    """Regression: "2,000,000 for university contract" was logged as Food.
    "for" appeared in 7 unrelated descriptions (Food:4, Transport:2,
    Family:1) and outvoted "university"/"contract", which both pointed at
    Education. Frequency must never beat meaning."""
    with session_scope() as s:
        for description in ("Lunch for two", "Snack for later", "Food for guests", "Coffee for me"):
            repository.add_expense(s, amount=1, currency="UZS", category="Food", description=description)
        repository.add_expense(s, amount=1, currency="UZS", category="Transport", description="Taxi for airport")
        repository.add_expense(s, amount=1, currency="UZS", category="Education", description="University fee")
        repository.add_expense(s, amount=1, currency="UZS", category="Education", description="Contract payment")

    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "2,000,000 for university contract")
    assert intent is not None
    assert intent.category == "Education"


def test_stopwords_are_never_recorded_as_history_keywords():
    with session_scope() as s:
        repository.add_expense(s, amount=1, currency="UZS", category="Food", description="Lunch for the office")
    with session_scope() as s:
        keywords = local_parser._build_category_keyword_map(s)
    assert "lunch" in keywords
    for stopword in ("for", "the"):
        assert stopword not in keywords


def test_multi_word_custom_category_is_matched_as_explicit():
    """A two-word category was unmatchable while only the final word was
    checked, which made `/category add University Contract` pointless."""
    with session_scope() as s:
        repository.add_custom_category(s, "University Contract")
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "2000000 university contract")
    assert intent is not None
    assert intent.category == "University Contract"
    assert intent.category_confirmed is True


def test_multi_word_category_drops_a_stopword_only_description():
    """"for" alone is not a description worth keeping -- fall back to the
    category name rather than logging a bare preposition."""
    with session_scope() as s:
        repository.add_custom_category(s, "University Contract")
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "2000000 for university contract")
    assert intent.category == "University Contract"
    assert intent.description == "University Contract"


def test_multi_word_category_keeps_a_real_description():
    with session_scope() as s:
        repository.add_custom_category(s, "University Contract")
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "2000000 second semester university contract")
    assert intent.category == "University Contract"
    assert intent.description == "Second semester"


def test_longest_matching_category_suffix_wins():
    """With both "Contract" and "University Contract" defined, the more
    specific one must win instead of the shorter suffix matching first."""
    with session_scope() as s:
        repository.add_custom_category(s, "Contract")
        repository.add_custom_category(s, "University Contract")
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "2000000 university contract")
    assert intent.category == "University Contract"


def test_trailing_word_that_is_not_a_category_falls_through_to_inference():
    """"drink" isn't one of CATEGORIES, so "cold drink" stays a single
    description phrase resolved via history, same as before this feature."""
    _seed_history()
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "20000 cold drink")
    assert intent is not None
    assert intent.category == "Food"
    assert intent.description == "Cold Drink"


# --- income -------------------------------------------------------------


def test_income_salary_trigger():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "Salary came today: 6500000")
    assert intent is not None
    assert intent.type == "income"
    assert intent.amount == 6500000
    assert intent.description == "Salary came today"


def test_income_bonus_trigger():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "Got a bonus of 500000")
    assert intent is not None
    assert intent.type == "income"
    assert intent.amount == 500000


def test_income_defaults_description_when_nothing_left():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "Income 200000")
    assert intent is not None
    assert intent.type == "income"
    assert intent.description == "Income"


def test_income_abstains_without_amount():
    with session_scope() as s:
        assert local_parser.try_parse_locally(s, "Got paid today") is None


def test_paid_me_back_triggers_income():
    """Repayment is just income now (no separate settle_debt ledger) --
    "paid me back" unambiguously means money landing in your hands."""
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "Aziz paid me back 300000")
    assert intent is not None
    assert intent.type == "income"
    assert intent.amount == 300000


def test_borrowed_triggers_income():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "Borrowed 200000 from Vali")
    assert intent is not None
    assert intent.type == "income"
    assert intent.amount == 200000


# --- loan repayment direction ---------------------------------------------
# "borrowed" is the income trigger for *receiving* a loan, but paying one
# off is money out. These pin the cases that went wrong in real use.


@pytest.mark.parametrize(
    "text, amount",
    [
        ("505k payed of borrowed money", 505_000),  # the real message that was booked as income
        ("paid off my debt 300k", 300_000),
        ("paid back the borrowed money 505k", 505_000),
        ("I repaid my loan 200000", 200_000),
        ("returned the borrowed money 300000", 300_000),
    ],
)
def test_repaying_your_own_loan_is_an_expense_not_income(text, amount):
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, text)
    assert intent is not None
    assert intent.type == "expense"
    assert intent.amount == amount
    assert intent.category == "Other"
    assert intent.category_confirmed is True  # no recategorize prompt for a repayment


def test_loan_repayment_keeps_the_users_wording_as_the_description():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "505k payed of borrowed money")
    assert intent.description == "Payed of borrowed money"


@pytest.mark.parametrize(
    "text",
    [
        "Vali paid back 300000",  # someone else paying -> would be income, not an expense
        "Vali paid back the money he borrowed 300000",
        "Vali's debt paid off 300000",
        "Aziz returned 300000",
        "returned 300000 to Aziz",  # could be either direction without more context
        "500k borrowed to pay off debt",  # borrowing is the event: money came IN
        "debt 500000",
    ],
)
def test_repayment_with_unclear_direction_abstains(text):
    """A wrong guess flips the sign of a balance change, so anything where
    the words don't settle who is paying whom records nothing instead."""
    with session_scope() as s:
        assert local_parser.try_parse_locally(s, text) is None


def test_someone_paying_you_back_the_loan_is_still_income():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "Aziz paid me back the loan 300000")
    assert intent is not None
    assert intent.type == "income"


def test_return_in_an_ordinary_expense_is_not_mistaken_for_a_repayment():
    """"return"/"paid" only matter next to a loan word -- they appear in
    plain expenses all the time."""
    with session_scope() as s:
        taxi = local_parser.try_parse_locally(s, "30000 return taxi")
        app = local_parser.try_parse_locally(s, "40000 SSTP paid app")
    assert taxi is not None and taxi.type == "expense"
    assert app is not None and app.type == "expense"


# --- undo/delete last X --------------------------------------------------


def test_undo_last_expense_default_target():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "Delete the last expense")
    assert intent is not None
    assert intent.type == "delete"
    assert intent.target == "last_expense"


def test_undo_last_income_target():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "undo the last income")
    assert intent.target == "last_income"


def test_undo_last_transfer_target():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "remove the last balance adjustment")
    assert intent.target == "last_transfer"


def test_undo_abstains_on_loan_mention():
    """No dedicated ledger for lending anymore, so there's no reliable way
    to tell "the last loan" apart from any other expense -- abstain
    rather than guess "last_expense" and maybe delete the wrong thing."""
    with session_scope() as s:
        assert local_parser.try_parse_locally(s, "delete the last loan") is None


def test_undo_abstains_without_last_or_previous():
    with session_scope() as s:
        assert local_parser.try_parse_locally(s, "delete that") is None


def test_undo_abstains_when_amount_mentioned():
    """A specific amount could mean disambiguating among several matching
    entries -- abstain rather than blindly take "the last one". (Must
    include "last" too, or this abstains via the blocklist for an
    unrelated reason and wouldn't actually exercise the digit guard.)"""
    with session_scope() as s:
        assert local_parser.try_parse_locally(s, "delete the last 200 usd transfer") is None


# --- export ---------------------------------------------------------------


def test_export_csv_default_period():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "Export my data as csv")
    assert intent is not None
    assert intent.type == "export"
    assert intent.format == "csv"
    assert intent.period == "all_time"


def test_export_pdf_this_month():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "export this month as pdf")
    assert intent.format == "pdf"
    assert intent.period == "this_month"


def test_export_excel_word_maps_to_xlsx():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "export as excel")
    assert intent.format == "xlsx"


def test_export_abstains_without_explicit_format():
    with session_scope() as s:
        assert local_parser.try_parse_locally(s, "export my expenses") is None


# --- chart ------------------------------------------------------------


def test_chart_default_type_and_period():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "Show me a chart of my spending")
    assert intent is not None
    assert intent.type == "chart"
    assert intent.chart_type == "category_pie"
    assert intent.period == "this_month"


def test_chart_weekly_type():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "weekly spending chart")
    assert intent.chart_type == "weekly_spending"


def test_chart_balance_over_time_type():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "chart my balance trend")
    assert intent.chart_type == "balance_over_time"


def test_chart_last_month_period():
    with session_scope() as s:
        intent = local_parser.try_parse_locally(s, "pie chart for last month")
    assert intent.period == "last_month"
