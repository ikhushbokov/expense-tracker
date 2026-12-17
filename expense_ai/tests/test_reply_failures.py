"""What happens when Telegram can't be reached: telegram_request's retries,
bot.handle_error's notices, and late category taps.

Most tests push a real update through the real Application with only the
network call faked, because the saved/not-saved tracking depends on how the
library runs handlers (one asyncio task per update)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from telegram import Update
from telegram.error import NetworkError, TimedOut
from telegram.request import HTTPXRequest

from expense_ai import bot as bot_module
from expense_ai import telegram_request
from expense_ai.database import repository, session_scope

OWNER = 645
USER = {"id": OWNER, "is_bot": False, "first_name": "A"}
CHAT = {"id": OWNER, "type": "private"}


def _connect_error():
    exc = NetworkError("httpx.ConnectError: ")
    exc.__cause__ = httpx.ConnectError("")
    return exc


def _connect_timeout():
    exc = TimedOut()
    exc.__cause__ = httpx.ConnectTimeout("")
    return exc


def _read_timeout():
    exc = TimedOut()
    exc.__cause__ = httpx.ReadTimeout("")
    return exc


TOO_OLD = (400, {"ok": False, "error_code": 400, "description": "Bad Request: query is too old and response timeout expired or query ID is invalid"})


class _Telegram:
    """Stands in for the network. ``fail[method]`` is a list of outcomes
    used up one per request: an exception, a (status, body) pair, or None
    for success. An outcome of "always" at the end repeats the one before."""

    def __init__(self):
        self.fail: dict[str, list] = {}
        self.sent: list[tuple[str, dict]] = []
        self.attempts: list[str] = []

    async def do_request(self, _self, url, method, request_data=None, **_):
        name = url.rsplit("/", 1)[-1]
        self.attempts.append(name)
        queue = self.fail.get(name, [])
        outcome = None
        if queue:
            outcome = queue[0] if queue[1:] == ["always"] else queue.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            return outcome[0], json.dumps(outcome[1]).encode()
        params = request_data.parameters if request_data else {}
        self.sent.append((name, params))
        if name == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "B", "username": "b"}
        elif name in ("sendMessage", "editMessageText"):
            result = {"message_id": 50, "date": 0, "chat": CHAT, "text": params["text"]}
        else:
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def texts(self):
        return [p["text"] for n, p in self.sent if n in ("sendMessage", "editMessageText")]


@pytest.fixture
def telegram(monkeypatch):
    fake = _Telegram()

    async def do_request(self, *args, **kwargs):
        return await fake.do_request(self, *args, **kwargs)

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(HTTPXRequest, "do_request", do_request)
    monkeypatch.setattr(telegram_request.asyncio, "sleep", no_wait)
    monkeypatch.setattr("expense_ai.handlers.common.settings.telegram_allowed_user_id", OWNER)
    monkeypatch.setattr(bot_module.settings, "telegram_bot_token", "1:test")
    return fake


def _run(*payloads):
    """Process updates in order, as polling does. Returns the late-notice jobs."""

    async def go():
        app = bot_module.build_application()
        await app.initialize()
        for i, payload in enumerate(payloads):
            await app.process_update(Update.de_json({"update_id": i, **payload}, app.bot))
        jobs = [j.data for j in app.job_queue.get_jobs_by_name("late_failure_notice")]
        await app.shutdown()
        return jobs

    return asyncio.run(go())


def _text(text, message_id=7):
    message = {"message_id": message_id, "date": 0, "chat": CHAT, "from": USER, "text": text}
    if text.startswith("/"):
        message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    return {"message": message}


def _tap(data):
    return {
        "callback_query": {
            "id": "q", "from": USER, "chat_instance": "c", "data": data,
            "message": {"message_id": 8, "date": 1, "chat": CHAT, "text": "x"},
        }
    }


def _expenses():
    with session_scope() as s:
        return [(e.amount, e.category) for e in repository.list_expenses(s)]


def _add_expense(category="Other"):
    with session_scope() as s:
        return repository.add_expense(s, amount=5000, currency="UZS", category=category, description="x").id


# --- retries -----------------------------------------------------------------


@pytest.mark.parametrize("error", [_connect_error, _connect_timeout])
def test_short_drop_is_invisible(telegram, error):
    telegram.fail["sendMessage"] = [error(), error()]
    _run(_text("500k lent"))
    assert len(telegram.texts()) == 1
    assert telegram.texts()[0].startswith("✅ Expense recorded")
    assert _expenses() == [(500000, "Other")]


def test_a_reply_that_may_have_arrived_is_not_repeated(telegram):
    telegram.fail["sendMessage"] = [_read_timeout()]
    _run(_text("500k lent"))
    assert telegram.attempts.count("sendMessage") == 2  # the reply once, then the notice
    assert telegram.texts() == [bot_module.SAVED_NOTICE]


def test_exhausted_retries_raise_the_librarys_own_error(telegram):
    telegram.fail["getMe"] = [_connect_error(), "always"]

    async def go():
        async with telegram_request.RetryingRequest() as request:
            await request.do_request("https://x/getMe", "POST")

    with pytest.raises(NetworkError):
        asyncio.run(go())
    assert telegram.attempts == ["getMe"] * (len(telegram_request.RETRY_DELAYS) + 1)


def test_bot_replies_use_the_retrying_connection_but_polling_does_not(telegram):
    app = bot_module.build_application()
    polling, replies = app.bot._request
    assert isinstance(replies, telegram_request.RetryingRequest)
    assert not isinstance(polling, telegram_request.RetryingRequest)


# --- notices -----------------------------------------------------------------

DEAD = 4  # attempts one reply gets


def test_saved_expense_whose_reply_failed_says_saved(telegram):
    telegram.fail["sendMessage"] = [_connect_error() for _ in range(DEAD)]
    _run(_text("500k lent"))
    assert telegram.texts() == [bot_module.SAVED_NOTICE]
    assert _expenses() == [(500000, "Other")]


def test_undo_whose_reply_failed_says_saved(telegram):
    _add_expense()
    telegram.fail["sendMessage"] = [_connect_error() for _ in range(DEAD)]
    _run(_text("undo last expense"))
    assert telegram.texts() == [bot_module.SAVED_NOTICE]
    assert _expenses() == []


@pytest.mark.parametrize("text", ["/today", "/sync", "hello there"])
def test_nothing_saved_says_so(telegram, text):
    telegram.fail["sendMessage"] = [_connect_error() for _ in range(DEAD)]
    _run(_text(text))
    assert telegram.texts() == [bot_module.NOT_SAVED_NOTICE]


def test_tracking_starts_over_for_each_update(telegram):
    """A saved expense must not make the next message's failure say "saved"."""
    telegram.fail["sendMessage"] = [None] + [_connect_error() for _ in range(DEAD)]
    _run(_text("500k lent"), _text("/today"))
    assert telegram.texts()[-1] == bot_module.NOT_SAVED_NOTICE


def test_a_write_that_rolled_back_is_not_reported_as_saved(telegram, monkeypatch):
    def add_then_crash(session, **kwargs):
        repository.add_income(session, amount=1, currency="UZS", description="x")
        raise RuntimeError("boom")

    monkeypatch.setattr("expense_ai.handlers.dispatch.repository.add_expense", add_then_crash)
    _run(_text("500k lent"))
    assert telegram.texts() == [bot_module.NOT_SAVED_NOTICE]


def test_unknown_outcome_gets_the_cautious_wording():
    assert bot_module._failure_notice() == bot_module.UNSURE_NOTICE


def test_notice_that_cannot_be_sent_is_scheduled_for_later(telegram):
    telegram.fail["sendMessage"] = [_connect_error(), "always"]
    jobs = _run(_text("500k lent", message_id=7))
    assert [(j["chat_id"], j["text"], j["reply_parameters"].message_id) for j in jobs] == [(OWNER, bot_module.SAVED_NOTICE, 7)]


# --- buttons -----------------------------------------------------------------


@pytest.mark.parametrize("failure", [[TOO_OLD], [_connect_error() for _ in range(DEAD)]])
def test_late_category_tap_still_applies(telegram, failure):
    expense_id = _add_expense()
    telegram.fail["answerCallbackQuery"] = list(failure)
    _run(_tap(f"recat:{expense_id}:Gym"))
    assert _expenses() == [(5000, "Gym")]
    assert "Category: Gym" in telegram.texts()[0]


def test_expired_sync_correction_is_still_refused(telegram):
    """Money, unlike a category: an hours-old screenshot must not rewrite the balance."""
    telegram.fail["answerCallbackQuery"] = [TOO_OLD]
    _run(_tap("sync:apply:100.00:UZS"))
    with session_scope() as s:
        assert repository.list_transfers(s) == []
    assert telegram.texts() == [bot_module.NOT_SAVED_NOTICE]


def test_unsent_question_does_not_swallow_the_next_message(telegram):
    telegram.fail["editMessageText"] = [_connect_error() for _ in range(DEAD)]
    _run(_tap("sync:expense:294992.99:UZS"), _text("45k lunch food"))
    assert _expenses() == [(45000, "Food")]


def test_answered_question_still_logs_the_missed_amount(telegram):
    _run(_tap("sync:expense:20300.00:UZS"), _text("lunch food"))
    assert _expenses() == [(20300, "Food")]
