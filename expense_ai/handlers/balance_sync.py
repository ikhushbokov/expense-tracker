"""Reconciles the tracked balance against a cards/accounts screenshot.

Triggered by a photo captioned "sync" (see is_sync_photo(), and
handlers/photo.py:handle_photo which routes to handle_sync_photo() when it
matches). The screenshot is read in two stages: card_ocr.py's local,
no-LLM OCR is tried first, and only if it abstains does the image go to
the LLM as vision input (base64 data URL, see _extract_card_amounts).

Local OCR is deliberately NOT Tesseract, which measurably mis-read this
exact bot's own incident screenshot (a digit: "29,768.32" -> "29,768.52";
a bank name: "Aloqabank" -> "Alogabar", which is where the infamous
"Alogabar" phantom expense came from) and kept doing so in every
configuration tried later. card_ocr.py uses RapidOCR's PP-OCRv4 models
instead, which read all 12 amounts and all 4 card numbers exactly across
three real screenshots -- see that module's docstring for the measurements
and for why it runs in a short-lived subprocess. It only ever returns a
read that passes its own strict guards, so a screenshot it isn't sure
about still reaches the LLM rather than being guessed at.

Either way the extraction step only ever LISTS the individual balances --
explicitly never sums them (see _extract_card_amounts's prompt); Python
does the addition. Summing several numbers is exactly the kind of
arithmetic an LLM has gotten wrong on this bot twice in production, and
listing is a strictly easier, more mechanical task than adding. For the
same reason this is its own narrow extraction call rather than going
through parser.py's general set_balance intent, which asks the LLM for one
pre-summed total_amount.

The mismatch message itemizes every balance that was read (per card where
known, see _render_breakdown) rather than only showing the total: a single
misread digit is invisible in a summed figure, and this is the step where
the user can still catch it before anything is applied.

Cards can be left out of the total: each card is a button under the
message, and tapping it re-renders the whole message (breakdown, total,
difference, and the apply/log buttons) with that card not counted. The
read is stored (SyncRead) so the buttons only carry an id and an index --
four amounts won't fit in callback_data's 64 bytes -- and every render,
first or after a tap, goes through _render_sync_view so the buttons on
screen always match the total shown. Exclusion is applied *after* the read
is verified, so card_ocr's every-card-found guard still sees the whole
screenshot. It only ever changes which amounts are summed for this one
sync; the "sync anyway" correction records which cards were left out in its
note, so the gap between your cards and the tracked balance stays
explainable later.

A mismatch isn't applied blindly: it's usually either (a) something
genuinely unaccounted for (a bank fee, cashback, a correction with no
real transaction behind it) or (b) a transaction the user forgot to log
(cashed out and spent it, forgot to log income). Those need different
treatment -- (a) as a Transfer correction that never shows up as income
or spending, (b) as a real dated Expense/Income so it shows up in
category totals and monthly summaries. So handle_sync_photo asks via two
buttons instead of guessing; the callback data carries the amount/currency
directly, so nothing is written to the DB until the user actually taps
one. Tapping "log missed expense/income" still doesn't write immediately
either -- it arms a PendingMissedTransaction marker and asks what it was
for; handlers/text.py:handle_text checks for that marker before its
normal flow and, if present, treats the reply as the description (see
handle_missed_transaction_description below) rather than re-parsing it
as a brand new message.

If the LLM is unreachable when the screenshot is first processed, the
image gets queued as a data URL (kind="balance_sync", see repository.py)
same as any other message -- but handlers/retry.py must NOT replay it
through the generic build_response() path, since that would run
set_balance through dispatch.py's unconditional reconcile_balance() and
apply whatever the LLM says with no chance to confirm (this happened once
in production with a wrong LLM-computed total). build_sync_mismatch_response()
below is the shared "image -> extract -> compute mismatch -> (text,
markup)" step both handle_sync_photo and retry.py call, so the confirm
buttons show up either way -- only *how* the result gets sent differs
(message.reply_text vs. bot.send_message on a delay).
"""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass

from pydantic import BaseModel
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from expense_ai.card_ocr import extract_card_read
from expense_ai.config import settings
from expense_ai.database import repository, session_scope
from expense_ai.finance import coerce_category, format_amount, get_balances, reconcile_balance
from expense_ai.handlers.common import restrict_to_owner
from expense_ai.handlers.text import UNREACHABLE_MESSAGE
from expense_ai.llm import LLMError, llm_client
from expense_ai.local_parser import categorize_description
from expense_ai.parser import parse_message

logger = logging.getLogger(__name__)

_AMOUNT_EXTRACTION_SYSTEM_PROMPT = """\
You extract account balances from a screenshot of a banking app's list of
cards/accounts. List EVERY individual account/card balance shown, each as
its own number -- do NOT add them together, a later step handles the sum.
Amounts are in Uzbek so'm/UZS unless another currency is clearly stated.
Respond with JSON only: {"amounts": [<number>, <number>, ...], "currency": "<ISO code>"}.
If you can't find any balances, return {"amounts": [], "currency": "UZS"}.
"""


class _CardAmounts(BaseModel):
    amounts: list[float] = []
    currency: str = "UZS"
    # Per-amount card last-4 when known (local OCR reads them; the LLM path
    # isn't asked for them). Presentation only -- used to make the itemized
    # breakdown checkable, never for any financial decision. Empty string
    # means "no label for this amount".
    labels: list[str] = []
    # "local" (card_ocr.py) or "llm" -- surfaced in the reply so it's
    # obvious which path ran.
    source: str = "llm"


# Strict JSON Schema for _CardAmounts, used as this call's response_schema
# (see llm.py's complete_json). Worth building for this one narrow,
# single-shape extraction -- unlike parser.py's general 16-intent
# classifier, where the same effort across every intent shape isn't
# justified by anything actually seen failing in production.
_CARD_AMOUNTS_SCHEMA = {
    "type": "object",
    "properties": {
        "amounts": {"type": "array", "items": {"type": "number"}},
        "currency": {"type": "string"},
    },
    "required": ["amounts", "currency"],
    "additionalProperties": False,
}


def _to_data_url(image_bytes: bytes, mime_type: str = "image/jpeg") -> str:
    return f"data:{mime_type};base64,{base64.b64encode(image_bytes).decode()}"


def _from_data_url(image_data_url: str) -> bytes | None:
    """Raw bytes back out of a data URL, or None if it isn't one. Needed
    because build_sync_mismatch_response takes a data URL (that's what the
    LLM call wants, and what the retry queue stores) while local OCR needs
    the actual image."""
    _, _, encoded = image_data_url.partition("base64,")
    if not encoded:
        return None
    try:
        return base64.b64decode(encoded, validate=True)
    except Exception:  # noqa: BLE001 -- caller just falls back to the LLM
        return None


async def _extract_card_amounts(image_data_url: str) -> _CardAmounts:
    """List each balance shown in the screenshot -- deliberately does not
    ask the LLM to sum them; build_sync_mismatch_response does the
    addition in Python."""
    raw = await llm_client.complete_json(
        system_prompt=_AMOUNT_EXTRACTION_SYSTEM_PROMPT,
        user_prompt="Extract the account balances from this screenshot.",
        image_data_url=image_data_url,
        response_schema=_CARD_AMOUNTS_SCHEMA,
    )
    return _CardAmounts.model_validate(raw)


async def _read_balances(image_data_url: str) -> _CardAmounts:
    """Local OCR if it's confident, the vision LLM otherwise.

    Only the LLM path can raise LLMError -- a successful local read means
    /sync keeps working through a provider outage, and costs nothing.
    """
    image_bytes = _from_data_url(image_data_url)
    if image_bytes is not None:
        read = await extract_card_read(image_bytes, settings.sync_card_last4_set)
        if read is not None:
            logger.info("Read %d card balances locally, no LLM call", len(read.items))
            return _CardAmounts(
                amounts=read.amounts,
                currency="UZS",  # implied by the "sum" suffix the OCR anchors on
                labels=[label or "" for label, _amount in read.items],
                source="local",
            )
    return await _extract_card_amounts(image_data_url)

# How long a pending marker (the next photo after /sync, or the next text
# reply describing a missed expense/income) stays valid before being
# treated as stale -- see handlers/photo.py and handlers/text.py, which
# consume the marker either way once that message arrives.
SYNC_PENDING_WINDOW_SECONDS = 600


def is_sync_photo(caption: str | None) -> bool:
    """True if a photo's caption asks for a balance sync rather than a receipt scan."""
    return (caption or "").strip().lstrip("/").lower().startswith("sync")


@restrict_to_owner
async def handle_sync_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    with session_scope() as session:
        balances = get_balances(session, account="balance")
        repository.mark_pending_sync(session, chat_id=message.chat_id)
    tracked = ", ".join(format_amount(v, c) for c, v in balances.items()) if balances else "nothing recorded yet"
    await message.reply_text(
        "\U0001F4B3 Tracked balance: " + tracked + "\n\n"
        "Send a screenshot of your cards/accounts total in the next 10 minutes and I'll compare it "
        "to the tracked balance (summed across all cards) -- no caption needed. You can also caption "
        "any photo \"sync\" to trigger this without the command.\n\n"
        "Don't want a card counted? Tap it in the result to leave it out of the total."
    )


def _card_name(index: int, amounts: list[float], labels: list[str], currency: str) -> str:
    """How a card is referred to in buttons and notes: its last-4 when the
    read knew it, else its amount (the LLM path doesn't report card
    numbers, and an amount is still unambiguous next to the breakdown)."""
    label = labels[index] if index < len(labels) else ""
    return label or format_amount(amounts[index], currency)


def _render_breakdown(amounts: list[float], labels: list[str], excluded: frozenset[int], currency: str) -> str:
    """Every balance that was read, one per line, labelled with its card
    where known, with left-out cards marked. Shown in the reply so a
    misread digit is catchable before anything is applied -- the summed
    total alone hides exactly that."""
    lines = []
    for index, amount in enumerate(amounts):
        label = labels[index] if index < len(labels) else ""
        formatted = format_amount(amount, currency)
        entry = f"{label}: {formatted}" if label else formatted
        lines.append(f"  🚫 {entry} (not counted)" if index in excluded else f"  • {entry}")
    return "\n".join(lines)


def _toggle(excluded: frozenset[int], index: int, count: int) -> frozenset[int] | None:
    """The exclusion set after tapping card ``index``, or None if that tap
    isn't allowed -- leaving every card out would "sync" the balance to
    zero, which is never what a tap means."""
    if index in excluded:
        return excluded - {index}
    if len(excluded) + 1 >= count:
        return None
    return excluded | {index}


def _render_sync_view(
    *,
    read_id: int,
    amounts: list[float],
    labels: list[str],
    excluded: frozenset[int],
    currency: str,
    current: float,
) -> tuple[str, InlineKeyboardMarkup | None]:
    """The sync message for one read under one exclusion choice: itemized
    breakdown, comparison against the tracked balance, the action buttons,
    and a toggle button per card. Called for the first reply and again on
    every card tap, so the message can never drift from what a tap changed.
    The apply/log buttons carry their amount in callback_data as always --
    regenerated here on each render, so whichever buttons are on screen
    match the total shown above them."""
    total = round(sum(a for i, a in enumerate(amounts) if i not in excluded), 2)
    delta = round(total - current, 2)
    counted = f" ({len(amounts) - len(excluded)} of {len(amounts)} cards)" if excluded else ""
    breakdown = _render_breakdown(amounts, labels, excluded, currency)
    can_toggle = len(amounts) > 1

    rows: list[list[InlineKeyboardButton]] = []
    if delta == 0:
        text = (
            "✅ Already in sync — tracked balance matches your cards: "
            f"{format_amount(total, currency)}{counted}.\n\n"
            f"Read from the screenshot:\n{breakdown}"
        )
    else:
        missing = delta < 0  # tracked balance is higher than reality -> likely an unlogged expense
        kind = "expense" if missing else "income"
        text = (
            "⚠️ Balance mismatch\n\n"
            f"Read from the screenshot:\n{breakdown}\n\n"
            f"Tracked: {format_amount(current, currency)}\n"
            f"From your cards: {format_amount(total, currency)}{counted}\n"
            f"Difference: {format_amount(abs(delta), currency)} ({'missing' if missing else 'extra'})\n\n"
            f"Sync anyway (an unexplained correction, not counted as income/spending), or log the "
            f"difference as a missed {kind} instead?"
        )
        # Only when something is left out does the apply button carry the
        # read id -- that's what lets the correction's note say which cards
        # weren't counted. Without exclusions the callback is unchanged.
        apply_data = f"sync:apply:{total:.2f}:{currency}" + (f":{read_id}" if excluded else "")
        rows.append([InlineKeyboardButton(f"✅ Sync anyway ({format_amount(total, currency)})", callback_data=apply_data)])
        rows.append(
            [
                InlineKeyboardButton(
                    f"\U0001F4DD Log missed {kind} ({format_amount(abs(delta), currency)})",
                    callback_data=f"sync:{kind}:{abs(delta):.2f}:{currency}",
                )
            ]
        )

    if can_toggle:
        text += "\n\nTap a card below to leave it out of the total (tap again to count it)."
        toggles = [
            InlineKeyboardButton(
                f"{'🚫' if index in excluded else '✅'} {_card_name(index, amounts, labels, currency)}",
                callback_data=f"sync:tog:{read_id}:{index}",
            )
            for index in range(len(amounts))
        ]
        rows.extend(toggles[i : i + 2] for i in range(0, len(toggles), 2))
    return text, InlineKeyboardMarkup(rows) if rows else None


async def build_sync_mismatch_response(image_data_url: str) -> tuple[str, InlineKeyboardMarkup | None]:
    """Cards-screenshot data URL -> the reply: either the "already in
    sync" text or the mismatch text with the "sync anyway" / "log missed
    expense or income" buttons, plus a button per card to leave it out of
    the total (see _render_sync_view). Shared by the live path
    (handle_sync_photo) and the retry-queue path (handlers/retry.py) so a
    delayed reply still asks instead of auto-applying. Raises LLMError only
    when it had to fall back to the LLM and that was unreachable -- a
    confident local read never gets that far (see _read_balances)."""
    extracted = await _read_balances(image_data_url)

    if not extracted.amounts:
        return "I read the screenshot but couldn't confidently total a balance from it.", None

    currency = extracted.currency.upper().strip() or settings.default_currency
    labels = [extracted.labels[i] if i < len(extracted.labels) else "" for i in range(len(extracted.amounts))]

    with session_scope() as session:
        read = repository.create_sync_read(session, currency=currency, amounts=extracted.amounts, labels=labels)
        read_id = read.id
        current = get_balances(session, account="balance").get(currency, 0.0)

    return _render_sync_view(
        read_id=read_id,
        amounts=extracted.amounts,
        labels=labels,
        excluded=frozenset(),
        currency=currency,
        current=current,
    )


SYNC_READ_EXPIRED_MESSAGE = "This sync is too old to change -- send /sync and a fresh screenshot."
NOTHING_LEFT_TO_COUNT_MESSAGE = "At least one card has to be counted."


@dataclass
class SyncToggle:
    """Outcome of tapping a card button: new ``text``/``markup`` to show,
    or an ``alert`` to pop up instead (and leave the message alone)."""

    text: str | None = None
    markup: InlineKeyboardMarkup | None = None
    alert: str | None = None


def toggle_sync_card(read_id: int, index: int) -> SyncToggle:
    """Flip whether card ``index`` of stored read ``read_id`` counts, and
    re-render. The tracked balance is read fresh, so the comparison is
    against what it is now rather than when the screenshot was sent."""
    with session_scope() as session:
        read = repository.get_sync_read(session, read_id)
        if read is None or not 0 <= index < len(read.amounts):
            return SyncToggle(alert=SYNC_READ_EXPIRED_MESSAGE)
        updated = _toggle(frozenset(read.excluded), index, len(read.amounts))
        if updated is None:
            return SyncToggle(alert=NOTHING_LEFT_TO_COUNT_MESSAGE)
        repository.set_sync_read_excluded(session, read_id, sorted(updated))
        amounts, labels, currency = list(read.amounts), list(read.labels), read.currency
        current = get_balances(session, account="balance").get(currency, 0.0)

    text, markup = _render_sync_view(
        read_id=read_id, amounts=amounts, labels=labels, excluded=updated, currency=currency, current=current
    )
    return SyncToggle(text=text, markup=markup)


def _excluded_cards_description(read_id: int) -> str:
    """"0760" / "0760, 9710" -- which cards a stored read left out, for the
    correction's note and the confirmation. "" if none, or if the read has
    since been pruned."""
    with session_scope() as session:
        read = repository.get_sync_read(session, read_id)
        if read is None:
            return ""
        amounts, labels, currency, excluded = list(read.amounts), list(read.labels), read.currency, list(read.excluded)
    return ", ".join(_card_name(i, amounts, labels, currency) for i in excluded if i < len(amounts))


@restrict_to_owner
async def handle_sync_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None or not message.photo:
        return

    await context.bot.send_chat_action(chat_id=message.chat_id, action="typing")

    photo = message.photo[-1]  # highest resolution
    file = await photo.get_file()
    image_data_url = _to_data_url(bytes(await file.download_as_bytearray()))

    # See handlers/text.py for why this is a persistent placeholder rather
    # than just the "typing..." action: this call can take up to ~90s
    # during a provider outage, well past when "typing..." disappears.
    placeholder = await message.reply_text("⏳ Reading your screenshot...")

    try:
        text, markup = await build_sync_mismatch_response(image_data_url)
    except LLMError as exc:
        logger.warning("LLM unreachable, queuing balance-sync image: %s", exc)
        with session_scope() as session:
            repository.enqueue_pending_message(session, chat_id=message.chat_id, text=image_data_url, kind="balance_sync")
        await placeholder.edit_text(UNREACHABLE_MESSAGE)
        return

    await placeholder.edit_text(text, reply_markup=markup)


@restrict_to_owner
async def handle_sync_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.data is None:
        return

    # "sync:tog:{read_id}:{card_index}" -- a card button, not an action on
    # an amount. Handled first: its last two fields aren't amount/currency.
    parts = query.data.split(":")
    if len(parts) == 4 and parts[1] == "tog":
        result = toggle_sync_card(int(parts[2]), int(parts[3]))
        if result.alert is not None:
            await query.answer(result.alert, show_alert=True)
            return
        await query.answer()
        try:
            await query.edit_message_text(result.text, reply_markup=result.markup)
        except BadRequest as exc:
            # Two taps racing can render the identical message twice.
            if "not modified" not in str(exc).lower():
                raise
        return

    await query.answer()

    # "sync:{action}:{amount}:{currency}", with a trailing ":{read_id}" on
    # "apply" when cards were left out (see _render_sync_view).
    action, amount_str, currency = parts[1], parts[2], parts[3]
    read_id = int(parts[4]) if len(parts) > 4 else None
    amount = float(amount_str)

    if action == "apply":
        left_out = _excluded_cards_description(read_id) if read_id is not None else ""
        note = "Synced from cards screenshot" + (f" (not counting {left_out})" if left_out else "")
        with session_scope() as session:
            delta = reconcile_balance(session, total_amount=amount, currency=currency, account="balance", note=note)
        excluded_line = f"\n(Not counting: {left_out})" if left_out else ""
        if delta == 0:
            text = f"✅ Already in sync — tracked balance matches your cards: {format_amount(amount, currency)}.{excluded_line}"
        else:
            verb = "Added" if delta > 0 else "Subtracted"
            text = (
                f"\U0001F504 Synced with actual balance from your cards: {format_amount(amount, currency)}"
                f"{excluded_line}\n"
                f"({verb} an adjustment of {format_amount(abs(delta), currency)})\n"
                "(This is a correction, not counted as income or spending.)"
            )
    elif action in ("expense", "income"):
        chat_id = query.message.chat_id if query.message is not None else update.effective_chat.id
        with session_scope() as session:
            repository.mark_pending_missed_transaction(session, chat_id=chat_id, kind=action, amount=amount, currency=currency)
        text = f"\U0001F4DD What was this {format_amount(amount, currency)} for? Reply with a short description."
    else:
        return

    await query.edit_message_text(text)


async def handle_missed_transaction_description(message: Message, kind: str, amount: float, currency: str, description: str) -> None:
    """Consumes the user's reply to "What was this ... for?" (see the
    "expense"/"income" branch of handle_sync_callback above) and logs the
    amount decided at sync time -- never re-derived from this reply --
    with a category best-effort guessed from the description: local_parser
    first (free, and still works when the LLM provider is down), then the
    same LLM path as a normal typed expense, then "Other" if both fail.
    When the local parser places it, the user's own wording is kept as the
    description and the LLM isn't called at all."""
    category = "Other"
    final_description = description
    local_category = None
    if kind == "expense":
        with session_scope() as session:
            local_category = categorize_description(session, description)

    if local_category is not None:
        category = local_category
    else:
        try:
            intent = await parse_message(f"Log a {kind} of exactly {amount} {currency} for: {description}")
            if kind == "expense" and intent.type == "expense":
                category = intent.category
                final_description = intent.description or description
            elif kind == "income" and intent.type == "income":
                final_description = intent.description or description
        except LLMError as exc:
            logger.warning("LLM unreachable while categorizing missed %s, falling back to 'Other': %s", kind, exc)

    with session_scope() as session:
        if kind == "expense":
            category = coerce_category(session, category)
            repository.add_expense(
                session, amount=amount, currency=currency, category=category, description=final_description
            )
        else:
            repository.add_income(session, amount=amount, currency=currency, description=final_description)
        session.flush()
        balance = get_balances(session, account="balance").get(currency, 0.0)

    if kind == "expense":
        text = (
            f"\U0001F4DD Logged missed expense: {format_amount(amount, currency)} ({category}) — {final_description}\n\n"
            f"Current balance: {format_amount(balance, currency)}"
        )
    else:
        text = (
            f"\U0001F4B0 Logged missed income: {format_amount(amount, currency)} — {final_description}\n\n"
            f"Current balance: {format_amount(balance, currency)}"
        )
    await message.reply_text(text)
