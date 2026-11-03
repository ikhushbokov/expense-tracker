"""Tests for leaving a card out of a /sync total (handlers/balance_sync.py).

Card numbers are placeholders; the amounts are from a real screenshot, so
sums here are checked against hand-added totals rather than the code's own
arithmetic: 29,176.32 + 5,642.13 + 1,947,705.58 + 5,966,884.06 = 7,949,408.09,
and without the third card (1,947,705.58) that's 6,001,702.51.
"""

from __future__ import annotations

import asyncio
import datetime as dt

import pytest
from telegram.error import BadRequest

from expense_ai.card_ocr import CardRead
from expense_ai.database import repository, session_scope
from expense_ai.finance import get_balances, reconcile_balance
from expense_ai.handlers import balance_sync

AMOUNTS = [29176.32, 5642.13, 1947705.58, 5966884.06]
LABELS = ["1111", "2222", "3333", "4444"]
ALL = 7_949_408.09
WITHOUT_THIRD = 6_001_702.51


def _callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _texts(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def _render(excluded=(), current=0.0, read_id=7, labels=LABELS):
    return balance_sync._render_sync_view(
        read_id=read_id,
        amounts=AMOUNTS,
        labels=labels,
        excluded=frozenset(excluded),
        currency="UZS",
        current=current,
    )


# --- pure rendering --------------------------------------------------------


def test_nothing_excluded_totals_every_card_and_leaves_the_apply_callback_unchanged():
    text, markup = _render(current=7_000_000)
    assert "7,949,408.09 UZS" in text
    assert "🚫" not in text
    assert "(not counted)" not in text
    assert "sync:apply:7949408.09:UZS" in _callbacks(markup)  # no read id when nothing is left out


def test_excluding_a_card_drops_it_from_the_total_and_marks_it():
    text, markup = _render(excluded={2}, current=7_000_000)
    assert "6,001,702.51 UZS (3 of 4 cards)" in text
    assert "🚫 3333: 1,947,705.58 UZS (not counted)" in text
    assert "• 1111: 29,176.32 UZS" in text  # others still listed as counted
    # difference is against the *included* total: 7,000,000 - 6,001,702.51
    assert "Difference: 998,297.49 UZS (extra)" not in text  # tracked is higher, so it's "missing"
    assert "Difference: 998,297.49 UZS (missing)" in text


def test_apply_button_carries_the_included_total_and_the_read_id_when_cards_are_left_out():
    _, markup = _render(excluded={2}, current=7_000_000, read_id=42)
    assert "sync:apply:6001702.51:UZS:42" in _callbacks(markup)


def test_log_missed_button_uses_the_difference_of_the_included_total():
    _, markup = _render(excluded={2}, current=7_000_000)
    assert "sync:expense:998297.49:UZS" in _callbacks(markup)


def test_excluding_the_card_that_explains_the_gap_reports_in_sync():
    """The motivating case: tracked balance never included card 3333, so
    leaving it out makes the sync match."""
    text, markup = _render(excluded={2}, current=WITHOUT_THIRD)
    assert text.startswith("✅ Already in sync")
    assert "6,001,702.51 UZS (3 of 4 cards)" in text
    callbacks = _callbacks(markup)
    assert not any(c.startswith(("sync:apply", "sync:expense", "sync:income")) for c in callbacks)
    assert [c for c in callbacks if c.startswith("sync:tog:")]  # still tappable, to put the card back


def test_every_card_gets_a_toggle_button_marked_by_state():
    _, markup = _render(excluded={2})
    toggles = [b for row in markup.inline_keyboard for b in row if b.callback_data.startswith("sync:tog:")]
    assert [b.callback_data for b in toggles] == ["sync:tog:7:0", "sync:tog:7:1", "sync:tog:7:2", "sync:tog:7:3"]
    assert [b.text for b in toggles] == ["✅ 1111", "✅ 2222", "🚫 3333", "✅ 4444"]


def test_toggle_buttons_are_two_to_a_row():
    _, markup = _render()
    toggle_rows = [row for row in markup.inline_keyboard if row[0].callback_data.startswith("sync:tog:")]
    assert [len(row) for row in toggle_rows] == [2, 2]


def test_cards_without_a_known_number_are_named_by_their_amount():
    """The LLM path doesn't report card numbers; an amount still identifies
    the card next to the breakdown."""
    _, markup = _render(labels=["", "", "", ""])
    assert _texts(markup)[-4:][0] == "✅ 29,176.32 UZS"


def test_a_single_card_has_nothing_to_toggle():
    text, markup = balance_sync._render_sync_view(
        read_id=1, amounts=[100.0], labels=["1111"], excluded=frozenset(), currency="UZS", current=100.0
    )
    assert "Tap a card" not in text
    assert markup is None  # in sync, no actions, no toggles


# --- toggle rule -----------------------------------------------------------


def test_toggle_excludes_then_restores():
    excluded = balance_sync._toggle(frozenset(), 2, 4)
    assert excluded == {2}
    assert balance_sync._toggle(excluded, 2, 4) == frozenset()


def test_toggle_refuses_to_leave_every_card_out():
    assert balance_sync._toggle(frozenset({0, 1, 2}), 3, 4) is None
    # ...but restoring one from a nearly-empty set is always fine
    assert balance_sync._toggle(frozenset({0, 1, 2}), 1, 4) == {0, 2}


def test_toggle_allows_excluding_several_cards():
    assert balance_sync._toggle(frozenset({0}), 1, 4) == {0, 1}


# --- stored read -----------------------------------------------------------


def test_sync_read_round_trips_and_tracks_exclusions():
    with session_scope() as s:
        read = repository.create_sync_read(s, currency="UZS", amounts=AMOUNTS, labels=LABELS)
        read_id = read.id
    with session_scope() as s:
        repository.set_sync_read_excluded(s, read_id, [2, 0, 2])
    with session_scope() as s:
        read = repository.get_sync_read(s, read_id)
        assert read.amounts == AMOUNTS
        assert read.labels == LABELS
        assert read.excluded == [0, 2]  # de-duplicated and sorted


def test_sync_read_for_an_unknown_id_is_none():
    with session_scope() as s:
        assert repository.get_sync_read(s, 999) is None
        assert repository.set_sync_read_excluded(s, 999, [0]) is None


def test_old_sync_reads_are_pruned_when_a_new_one_is_stored():
    with session_scope() as s:
        old = repository.create_sync_read(s, currency="UZS", amounts=[1.0], labels=[""])
        old.created_at = dt.datetime.now() - dt.timedelta(days=repository.SYNC_READ_RETENTION_DAYS + 1)
        old_id = old.id
    with session_scope() as s:
        repository.create_sync_read(s, currency="UZS", amounts=[2.0], labels=[""])
    with session_scope() as s:
        assert repository.get_sync_read(s, old_id) is None


# --- end to end: reply -> tap -> apply -------------------------------------


_IMAGE = balance_sync._to_data_url(b"fake screenshot bytes")


def _fake_local_read(monkeypatch):
    read = CardRead(items=list(zip(LABELS, AMOUNTS)), cards=frozenset(LABELS))

    async def fake_extract(_image_bytes, _expected):
        return read

    monkeypatch.setattr(balance_sync, "extract_card_read", fake_extract)


def _read_id_from(markup) -> int:
    return int(next(c for c in _callbacks(markup) if c.startswith("sync:tog:")).split(":")[2])


def test_first_reply_offers_a_toggle_per_card(monkeypatch):
    _fake_local_read(monkeypatch)
    with session_scope() as s:
        reconcile_balance(s, total_amount=7_000_000, currency="UZS", account="balance")

    text, markup = asyncio.run(balance_sync.build_sync_mismatch_response(_IMAGE))
    assert "7,949,408.09 UZS" in text
    assert [c.split(":")[3] for c in _callbacks(markup) if c.startswith("sync:tog:")] == ["0", "1", "2", "3"]


def test_tapping_a_card_recomputes_and_persists(monkeypatch):
    _fake_local_read(monkeypatch)
    with session_scope() as s:
        reconcile_balance(s, total_amount=WITHOUT_THIRD, currency="UZS", account="balance")
    _, markup = asyncio.run(balance_sync.build_sync_mismatch_response(_IMAGE))
    read_id = _read_id_from(markup)

    result = balance_sync.toggle_sync_card(read_id, 2)
    assert result.alert is None
    assert result.text.startswith("✅ Already in sync")  # tracked balance never included that card
    with session_scope() as s:
        assert repository.get_sync_read(s, read_id).excluded == [2]

    back = balance_sync.toggle_sync_card(read_id, 2)  # tap again -> counted again
    assert "7,949,408.09 UZS" in back.text
    with session_scope() as s:
        assert repository.get_sync_read(s, read_id).excluded == []


def test_tapping_uses_the_tracked_balance_as_it_is_now(monkeypatch):
    _fake_local_read(monkeypatch)
    _, markup = asyncio.run(balance_sync.build_sync_mismatch_response(_IMAGE))
    read_id = _read_id_from(markup)
    with session_scope() as s:  # balance changes after the screenshot was read
        reconcile_balance(s, total_amount=WITHOUT_THIRD, currency="UZS", account="balance")
    assert balance_sync.toggle_sync_card(read_id, 2).text.startswith("✅ Already in sync")


def test_cannot_leave_every_card_out(monkeypatch):
    _fake_local_read(monkeypatch)
    _, markup = asyncio.run(balance_sync.build_sync_mismatch_response(_IMAGE))
    read_id = _read_id_from(markup)
    for index in (0, 1, 2):
        assert balance_sync.toggle_sync_card(read_id, index).alert is None
    blocked = balance_sync.toggle_sync_card(read_id, 3)
    assert blocked.alert == balance_sync.NOTHING_LEFT_TO_COUNT_MESSAGE
    assert blocked.text is None
    with session_scope() as s:  # the refused tap changed nothing
        assert repository.get_sync_read(s, read_id).excluded == [0, 1, 2]


def test_tapping_an_expired_or_bogus_read_alerts_instead_of_crashing():
    assert balance_sync.toggle_sync_card(12345, 0).alert == balance_sync.SYNC_READ_EXPIRED_MESSAGE
    with session_scope() as s:
        read_id = repository.create_sync_read(s, currency="UZS", amounts=[1.0, 2.0], labels=["", ""]).id
    assert balance_sync.toggle_sync_card(read_id, 9).alert == balance_sync.SYNC_READ_EXPIRED_MESSAGE


def test_llm_read_has_toggles_named_by_amount(monkeypatch):
    class _LLM:
        async def complete_json(self, **_kwargs):
            return {"amounts": AMOUNTS, "currency": "UZS"}

    monkeypatch.setattr(balance_sync, "llm_client", _LLM())
    _, markup = asyncio.run(balance_sync.build_sync_mismatch_response(_IMAGE))
    names = _texts(markup)[-4:]
    assert names[2] == "✅ 1,947,705.58 UZS"


class _FakeQuery:
    def __init__(self, data):
        self.data = data
        self.answers: list[tuple] = []
        self.edits: list[str] = []
        self.message = None
        self.edit_error: Exception | None = None

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text, reply_markup=None):
        if self.edit_error is not None:
            raise self.edit_error
        self.edits.append(text)


class _FakeUpdate:
    def __init__(self, query):
        self.callback_query = query
        self.effective_user = None
        self.effective_chat = None
        self.effective_message = None


def _tap(data, edit_error=None):
    query = _FakeQuery(data)
    query.edit_error = edit_error
    asyncio.run(balance_sync.handle_sync_callback(_FakeUpdate(query), None))
    return query


@pytest.fixture(autouse=True)
def _no_owner_restriction(monkeypatch):
    from expense_ai.handlers import common

    monkeypatch.setattr(common.settings, "telegram_allowed_user_id", None)


def test_card_tap_edits_the_message_and_acknowledges(monkeypatch):
    with session_scope() as s:
        read_id = repository.create_sync_read(s, currency="UZS", amounts=AMOUNTS, labels=LABELS).id
    query = _tap(f"sync:tog:{read_id}:2")
    assert query.answers == [(None, False)]
    assert "(3 of 4 cards)" in query.edits[0]


def test_card_tap_that_is_refused_shows_an_alert_and_leaves_the_message(monkeypatch):
    with session_scope() as s:
        read_id = repository.create_sync_read(s, currency="UZS", amounts=[1.0, 2.0], labels=["", ""]).id
        repository.set_sync_read_excluded(s, read_id, [0])
    query = _tap(f"sync:tog:{read_id}:1")
    assert query.answers == [(balance_sync.NOTHING_LEFT_TO_COUNT_MESSAGE, True)]
    assert query.edits == []


def test_message_not_modified_from_racing_taps_is_swallowed():
    with session_scope() as s:
        read_id = repository.create_sync_read(s, currency="UZS", amounts=AMOUNTS, labels=LABELS).id
    _tap(f"sync:tog:{read_id}:0", edit_error=BadRequest("Message is not modified"))  # must not raise


def test_other_telegram_errors_are_not_swallowed():
    with session_scope() as s:
        read_id = repository.create_sync_read(s, currency="UZS", amounts=AMOUNTS, labels=LABELS).id
    with pytest.raises(BadRequest):
        _tap(f"sync:tog:{read_id}:0", edit_error=BadRequest("Message to edit not found"))


def test_apply_after_excluding_a_card_records_which_card_in_the_note(monkeypatch):
    _fake_local_read(monkeypatch)
    with session_scope() as s:
        reconcile_balance(s, total_amount=7_000_000, currency="UZS", account="balance")
    _, markup = asyncio.run(balance_sync.build_sync_mismatch_response(_IMAGE))
    read_id = _read_id_from(markup)
    shown = balance_sync.toggle_sync_card(read_id, 2)
    apply_data = next(c for c in _callbacks(shown.markup) if c.startswith("sync:apply:"))
    assert apply_data == f"sync:apply:6001702.51:UZS:{read_id}"

    query = _tap(apply_data)

    assert "Not counting: 3333" in query.edits[0]
    with session_scope() as s:
        assert get_balances(s, account="balance")["UZS"] == pytest.approx(WITHOUT_THIRD)
        notes = [t.note for t in repository.list_transfers(s)]
    assert "Synced from cards screenshot (not counting 3333)" in notes


def test_apply_without_exclusions_keeps_the_plain_note_and_old_callback_format():
    """Messages sent before this feature carry 4-field apply callbacks."""
    query = _tap("sync:apply:1000.00:UZS")
    assert "Not counting" not in query.edits[0]
    with session_scope() as s:
        assert [t.note for t in repository.list_transfers(s)] == ["Synced from cards screenshot"]


def test_apply_still_works_if_the_stored_read_has_been_pruned():
    query = _tap("sync:apply:500.00:UZS:99999")
    assert "Synced with actual balance" in query.edits[0]
    with session_scope() as s:
        assert [t.note for t in repository.list_transfers(s)] == ["Synced from cards screenshot"]
