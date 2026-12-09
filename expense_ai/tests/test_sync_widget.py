"""Tests for the /syncwidget trial (handlers/sync_widget.py)."""

from __future__ import annotations

import asyncio
import json
import zlib

import pytest
from telegram import Update

from expense_ai import bot as bot_module
from expense_ai.database import repository, session_scope
from expense_ai.finance import reconcile_balance
from expense_ai.handlers import sync_widget

OWNER = 645
AMOUNTS = [29176.32, 5642.13, 1947705.58, 5966884.06]
LABELS = ["1111", "2222", "3333", "4444"]


@pytest.fixture(autouse=True)
def _owner(monkeypatch):
    monkeypatch.setattr(sync_widget.settings, "telegram_allowed_user_id", OWNER)


class _FakeBot:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def do_api_request(self, endpoint, api_kwargs=None, **_):
        self.calls.append((endpoint, api_kwargs))
        return True


class _Ctx:
    def __init__(self):
        self.bot = _FakeBot()


def _read(excluded=()):
    with session_scope() as s:
        read = repository.create_sync_read(s, currency="UZS", amounts=AMOUNTS, labels=LABELS)
        if excluded:
            repository.set_sync_read_excluded(s, read.id, list(excluded))
        return read.id


def _tap(data, sender=OWNER, message_id=9):
    payload = {
        "update_id": 1,
        "widget_query": {
            "id": "q1",
            "from": {"id": sender, "is_bot": False, "first_name": "A"},
            "chat": {"id": sender, "type": "private"},
            "message_id": message_id,
            "type": {"type": "data"},
            "data": data,
        },
    }
    ctx = _Ctx()
    asyncio.run(sync_widget.handle_widget_query(Update.de_json(payload, None), ctx))
    return ctx.bot.calls


def _counts():
    with session_scope() as s:
        return len(repository.list_expenses(s)), len(repository.list_income(s)), len(repository.list_transfers(s))


# --- size limits -------------------------------------------------------------


def test_widget_html_fits_telegrams_limits():
    raw = sync_widget.WIDGET_HTML.encode()
    assert len(raw) <= 32768
    assert len(zlib.compress(raw, 9)) <= 4096
    assert "\x00" not in sync_widget.WIDGET_HTML


def test_state_with_large_amounts_fits_1024_bytes():
    state = sync_widget.widget_state(
        read_id=999999999, amounts=[999_999_999.99] * 4, labels=LABELS, excluded=frozenset(),
        currency="UZS", current=9_999_999_999.99, read_at="Dec 31, 23:59",
    )
    assert len(state.encode()) <= sync_widget.MAX_STATE_BYTES


def test_request_data_fits_64_bytes():
    assert len(b"t:999999999:3") <= sync_widget.MAX_REQUEST_BYTES


# --- state -------------------------------------------------------------------


def test_state_totals_and_marks_excluded_cards():
    """Without card 3333: 29,176.32 + 5,642.13 + 5,966,884.06 = 6,001,702.51."""
    s = json.loads(sync_widget.widget_state(
        read_id=7, amounts=AMOUNTS, labels=LABELS, excluded=frozenset({2}),
        currency="UZS", current=7_000_000, read_at="Dec 09, 11:24",
    ))
    assert s["total"] == "6,001,702.51 UZS"
    assert s["n"] == "3 of 4"
    assert s["diff"] == "998,297.49 UZS missing"
    assert [c[2] for c in s["cards"]] == [1, 1, 0, 1]
    assert s["cards"][2][:2] == ["3333", "1,947,705.58 UZS"]


def test_state_reports_in_sync():
    s = json.loads(sync_widget.widget_state(
        read_id=7, amounts=[10.0, 5.0], labels=["", ""], excluded=frozenset(), currency="UZS",
        current=15.0, read_at="x",
    ))
    assert s["diff"] == "in sync"


# --- taps --------------------------------------------------------------------


def test_tap_toggles_the_card_edits_the_widget_then_answers():
    read_id = _read()
    calls = _tap(f"t:{read_id}:2")
    assert [c[0] for c in calls] == ["editMessageWidgetData", "answerWidgetQuery"]
    edit = calls[0][1]
    assert (edit["chat_id"], edit["message_id"]) == (OWNER, 9)
    assert json.loads(edit["chat_data"])["n"] == "3 of 4"
    assert calls[1][1] == {"widget_query_id": "q1"}  # no error text
    with session_scope() as s:
        assert repository.get_sync_read(s, read_id).excluded == [2]


def test_second_tap_counts_the_card_again():
    read_id = _read(excluded=[2])
    _tap(f"t:{read_id}:2")
    with session_scope() as s:
        assert repository.get_sync_read(s, read_id).excluded == []


def test_tap_from_someone_else_is_refused_and_changes_nothing():
    read_id = _read()
    calls = _tap(f"t:{read_id}:2", sender=123)
    assert calls == [("answerWidgetQuery", {"widget_query_id": "q1", "data": sync_widget.NOT_YOURS_MESSAGE})]
    with session_scope() as s:
        assert repository.get_sync_read(s, read_id).excluded == []


def test_leaving_out_the_last_card_is_refused():
    read_id = _read(excluded=[0, 1, 2])
    calls = _tap(f"t:{read_id}:3")
    assert calls == [("answerWidgetQuery", {"widget_query_id": "q1", "data": "At least one card has to be counted."})]


@pytest.mark.parametrize("data", ["t:99999:0", "t:{rid}:9"])
def test_unknown_read_or_card_says_expired(data):
    read_id = _read()
    calls = _tap(data.format(rid=read_id))
    assert calls[-1][1]["data"] == sync_widget.EXPIRED_MESSAGE


@pytest.mark.parametrize("data", ["", "x", "t:1", "t:a:b", "t:1:2:3"])
def test_malformed_request_is_answered(data):
    calls = _tap(data)
    assert calls == [("answerWidgetQuery", {"widget_query_id": "q1", "data": "Unrecognized request."})]


def test_a_failing_edit_still_answers_with_the_error(monkeypatch):
    read_id = _read()

    class _Broken(_FakeBot):
        async def do_api_request(self, endpoint, api_kwargs=None, **_):
            if endpoint == "editMessageWidgetData":
                raise RuntimeError("boom")
            return await super().do_api_request(endpoint, api_kwargs)

    ctx = _Ctx()
    ctx.bot = _Broken()
    payload = {"update_id": 1, "widget_query": {"id": "q1", "from": {"id": OWNER}, "message_id": 9,
                                                "type": {"type": "data"}, "data": f"t:{read_id}:0"}}
    asyncio.run(sync_widget.handle_widget_query(Update.de_json(payload, None), ctx))
    assert ctx.bot.calls == [("answerWidgetQuery", {"widget_query_id": "q1", "data": "Bot error: boom"})]


def test_ordinary_updates_are_ignored():
    ctx = _Ctx()
    payload = {"update_id": 1, "message": {"message_id": 1, "date": 0, "chat": {"id": 1, "type": "private"}, "text": "45k taxi"}}
    asyncio.run(sync_widget.handle_widget_query(Update.de_json(payload, None), ctx))
    assert ctx.bot.calls == []


def test_taps_never_touch_the_ledger():
    with session_scope() as s:
        reconcile_balance(s, total_amount=100, currency="UZS", account="balance")
    before = _counts()
    read_id = _read()
    for i in (0, 1, 0, 2):
        _tap(f"t:{read_id}:{i}")
    assert _counts() == before


# --- command and wiring ------------------------------------------------------


class _Message:
    chat_id = OWNER

    def __init__(self):
        self.replies = []

    async def reply_text(self, text, **_):
        self.replies.append(text)


class _CmdUpdate:
    def __init__(self):
        self.effective_message = _Message()
        self.effective_user = type("U", (), {"id": OWNER})()
        self.effective_chat = None


def _command():
    update, ctx = _CmdUpdate(), _Ctx()
    asyncio.run(sync_widget.handle_sync_widget_command(update, ctx))
    return update, ctx


def test_command_without_any_read_asks_for_a_sync_first(monkeypatch):
    monkeypatch.setattr("expense_ai.handlers.common.settings.telegram_allowed_user_id", OWNER)
    update, ctx = _command()
    assert "Send /sync" in update.effective_message.replies[0]
    assert ctx.bot.calls == []


def test_command_sends_a_copy_of_the_latest_read(monkeypatch):
    monkeypatch.setattr("expense_ai.handlers.common.settings.telegram_allowed_user_id", OWNER)
    original = _read(excluded=[1])
    _, ctx = _command()
    endpoint, kwargs = ctx.bot.calls[0]
    assert endpoint == "sendWidget"
    assert kwargs["allow_queries"] is True
    assert kwargs["html"] == sync_widget.WIDGET_HTML
    state = json.loads(kwargs["chat_data"])
    assert state["r"] != original  # its own copy
    assert state["n"] == "4 of 4"  # the copy starts with every card counted
    _tap(f"t:{state['r']}:0")
    with session_scope() as s:
        assert repository.get_sync_read(s, original).excluded == [1]  # real /sync read untouched


def test_bot_asks_telegram_for_widget_taps():
    assert "widget_query" in bot_module.ALLOWED_UPDATES
    assert set(Update.ALL_TYPES) <= set(bot_module.ALLOWED_UPDATES)
