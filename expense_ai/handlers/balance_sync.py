"""Reconciles the tracked balance against a cards/accounts screenshot.

Triggered by /sync followed by a photo, or by a photo captioned "sync" (see
is_sync_photo(), and handlers/photo.py:handle_photo which routes here). The
screenshot is read on this machine by card_ocr.py -- see that module for
the engine choice, the subprocess design and the guards a read must pass.
There is no fallback reader: a screenshot that can't be verified gets a
reply saying why, and nothing is written.

The reader only ever LISTS the individual balances; Python does the
addition. The reply itemizes every balance that was read (per card, see
_render_breakdown) rather than only showing the total: a single misread
digit is invisible in a summed figure, and this is the step where the user
can still catch it before anything is applied.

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
category totals and monthly summaries. So the reply asks via two buttons
instead of guessing; the callback data carries the amount/currency
directly, so nothing is written to the DB until the user actually taps
one. Tapping "log missed expense/income" still doesn't write immediately
either -- it arms a PendingMissedTransaction marker and asks what it was
for; handlers/text.py:handle_text checks for that marker before its
normal flow and, if present, treats the reply as the description (see
handle_missed_transaction_description below).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from expense_ai.card_ocr import UnreadableScreenshot, extract_card_read
from expense_ai.config import settings
from expense_ai.database import repository, session_scope
from expense_ai.finance import coerce_category, format_amount, get_balances, known_categories, reconcile_balance
from expense_ai.handlers.common import restrict_to_owner
from expense_ai.handlers.dispatch import category_keyboard
from expense_ai.local_parser import categorize_description

logger = logging.getLogger(__name__)

# Every balance in the screenshot carries the "sum" suffix the reader
# anchors on, i.e. Uzbek so'm.
SYNC_CURRENCY = "UZS"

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
    read could pair one with the amount, else the amount itself, which is
    still unambiguous next to the breakdown."""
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


UNREADABLE_SCREENSHOT_MESSAGE = (
    "⚠️ I couldn't read that screenshot reliably, so nothing was changed.\n\n"
    "{reason}\n\n"
    "Send /sync and a fresh, uncropped screenshot of your card list to try again."
)


async def build_sync_mismatch_response(image_bytes: bytes) -> tuple[str, InlineKeyboardMarkup | None]:
    """Cards screenshot -> the reply: the "already in sync" text or the
    mismatch text with the "sync anyway" / "log missed expense or income"
    buttons, plus a button per card to leave it out of the total (see
    _render_sync_view). A screenshot that can't be verified yields the
    reason and no buttons, and nothing is stored."""
    try:
        read = await extract_card_read(image_bytes, settings.sync_card_last4_set)
    except UnreadableScreenshot as exc:
        return UNREADABLE_SCREENSHOT_MESSAGE.format(reason=exc), None

    amounts = read.amounts
    labels = [label or "" for label, _amount in read.items]
    with session_scope() as session:
        stored = repository.create_sync_read(session, currency=SYNC_CURRENCY, amounts=amounts, labels=labels)
        read_id = stored.id
        current = get_balances(session, account="balance").get(SYNC_CURRENCY, 0.0)

    return _render_sync_view(
        read_id=read_id,
        amounts=amounts,
        labels=labels,
        excluded=frozenset(),
        currency=SYNC_CURRENCY,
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

    placeholder = await message.reply_text("⏳ Reading your screenshot...")

    photo = message.photo[-1]  # highest resolution
    file = await photo.get_file()
    image_bytes = bytes(await file.download_as_bytearray())

    text, markup = await build_sync_mismatch_response(image_bytes)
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
        # Ask first, mark second: if the question can't be sent, the next
        # message must not be taken as the answer to it.
        await query.edit_message_text(
            f"\U0001F4DD What was this {format_amount(amount, currency)} for? Reply with a short description."
        )
        with session_scope() as session:
            repository.mark_pending_missed_transaction(session, chat_id=chat_id, kind=action, amount=amount, currency=currency)
        return
    else:
        return

    await query.edit_message_text(text)


async def handle_missed_transaction_description(message: Message, kind: str, amount: float, currency: str, description: str) -> None:
    """Consumes the user's reply to "What was this ... for?" (see the
    "expense"/"income" branch of handle_sync_callback above) and logs the
    amount decided at sync time -- never re-derived from this reply -- with
    the reply as its description. An expense gets the category the local
    parser can place it in, else "Other" with the one-tap category buttons."""
    category, confirmed = "Other", True
    with session_scope() as session:
        if kind == "expense":
            placed = categorize_description(session, description)
            confirmed = placed is not None
            category = coerce_category(session, placed or "Other")
            expense_id = repository.add_expense(
                session, amount=amount, currency=currency, category=category, description=description
            ).id
        else:
            repository.add_income(session, amount=amount, currency=currency, description=description)
        session.flush()
        balance = get_balances(session, account="balance").get(currency, 0.0)
        categories = known_categories(session) if not confirmed else []

    markup = None
    if kind == "expense":
        text = (
            f"\U0001F4DD Logged missed expense: {format_amount(amount, currency)} ({category}) — {description}\n\n"
            f"Current balance: {format_amount(balance, currency)}"
        )
        if not confirmed:
            text += "\n\nNot sure about the category — tap to fix it:"
            markup = category_keyboard(expense_id, categories)
    else:
        text = (
            f"\U0001F4B0 Logged missed income: {format_amount(amount, currency)} — {description}\n\n"
            f"Current balance: {format_amount(balance, currency)}"
        )
    await message.reply_text(text, reply_markup=markup)
