"""Application entrypoint: builds the Telegram bot and starts polling."""

from __future__ import annotations

import datetime as dt
import logging
import os
import time
from zoneinfo import ZoneInfo

from telegram import ReplyParameters, Update
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, TypeHandler, filters

from expense_ai.config import settings
from expense_ai.database import init_db, records_changed, start_tracking_changes
from expense_ai.handlers.backup import send_db_backup
from expense_ai.handlers.commands import (
    BOT_COMMANDS,
    handle_biggest_command,
    handle_budget_command,
    handle_category_command,
    handle_chart_command,
    handle_dashboard_command,
    handle_export_command,
    handle_help,
    handle_history_command,
    handle_income_command,
    handle_month_command,
    handle_savings_command,
    handle_start,
    handle_today_command,
    handle_total_command,
    handle_week_command,
)
from expense_ai.handlers.balance_sync import handle_sync_callback, handle_sync_command
from expense_ai.handlers.dispatch import handle_recategorize_callback
from expense_ai.handlers.history import handle_history_callback
from expense_ai.handlers.income import handle_income_callback
from expense_ai.handlers.photo import handle_photo
from expense_ai.handlers.scheduled import send_daily_summary, send_month_end_summary, send_monthly_reconciliation_prompt
from expense_ai.handlers.summary import (
    handle_category_back_callback,
    handle_category_drill_callback,
    handle_month_summary_callback,
    handle_week_summary_callback,
)
from expense_ai.handlers.sync_widget import handle_sync_widget_command, handle_widget_query
from expense_ai.handlers.text import handle_text
from expense_ai.logging_setup import setup_logging
from expense_ai.telegram_request import RetryingRequest

logger = logging.getLogger(__name__)

# The library predates widgets (Bot API 10.4), so its list of update types
# lacks "widget_query"; without it Telegram never delivers widget taps.
ALLOWED_UPDATES = [*Update.ALL_TYPES, "widget_query"]


SAVED_NOTICE = (
    "✅ Saved, but I couldn't send you the details. Don't send it again, or it will count twice."
)
NOT_SAVED_NOTICE = "⚠️ Something went wrong before I could answer. Nothing was saved, so please send it again."
UNSURE_NOTICE = "⚠️ Something went wrong. Check /today before sending it again, in case it was saved."

# How long to wait before one last try at a notice that couldn't be sent.
LATE_NOTICE_DELAY_SECONDS = 60


async def begin_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs first for every update, so handle_error can tell whether this
    one changed any records. Works because the library runs an update's
    handlers and its error handler in the same asyncio task."""
    start_tracking_changes()


def _failure_notice() -> str:
    changed = records_changed()
    if changed is None:
        return UNSURE_NOTICE
    return SAVED_NOTICE if changed else NOT_SAVED_NOTICE


async def _send_late_notice(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await context.bot.send_message(**context.job.data)
    except TelegramError as exc:
        logger.warning("Gave up on a failure notice: %s", exc)


async def handle_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tell the user whether the message that failed was saved. The usual
    cause is a dropped connection after the record was written, where
    "please try again" would make them record it twice."""
    logger.error("Unhandled exception while processing update %s", update, exc_info=context.error)
    if not isinstance(update, Update) or update.effective_message is None:
        return
    message = update.effective_message
    # Quotes the message (for a button tap, the bot's own one it sits under),
    # so a notice that arrives late still says which one it's about.
    notice = {
        "chat_id": message.chat_id,
        "text": _failure_notice(),
        "reply_parameters": ReplyParameters(message.message_id, allow_sending_without_reply=True),
    }
    try:
        await context.bot.send_message(**notice)
    except TelegramError as exc:
        logger.warning("Couldn't send the failure notice, trying once more later: %s", exc)
        context.job_queue.run_once(
            _send_late_notice,
            when=LATE_NOTICE_DELAY_SECONDS,
            data=notice,
            name="late_failure_notice",
        )


async def _post_init(application: Application) -> None:
    """Register the quick-command menu with Telegram (replaces any prior list)."""
    await application.bot.set_my_commands(BOT_COMMANDS)
    logger.info("Registered %d bot commands", len(BOT_COMMANDS))


def build_application() -> Application:
    application = (
        Application.builder()
        .token(settings.telegram_bot_token)
        .request(RetryingRequest())
        .post_init(_post_init)
        .build()
    )

    application.add_handler(TypeHandler(Update, begin_update), group=-2)

    application.add_handler(CommandHandler("start", handle_start))
    application.add_handler(CommandHandler("help", handle_help))
    application.add_handler(CommandHandler("today", handle_today_command))
    application.add_handler(CommandHandler("week", handle_week_command))
    application.add_handler(CommandHandler("month", handle_month_command))
    application.add_handler(CommandHandler("budget", handle_budget_command))
    application.add_handler(CommandHandler("savings", handle_savings_command))
    application.add_handler(CommandHandler("total", handle_total_command))
    application.add_handler(CommandHandler("biggest", handle_biggest_command))
    application.add_handler(CommandHandler("chart", handle_chart_command))
    application.add_handler(CommandHandler("dashboard", handle_dashboard_command))
    application.add_handler(CommandHandler("history", handle_history_command))
    application.add_handler(CommandHandler("income", handle_income_command))
    application.add_handler(CommandHandler("sync", handle_sync_command))
    application.add_handler(CommandHandler("export", handle_export_command))
    application.add_handler(CommandHandler("category", handle_category_command))
    application.add_handler(CommandHandler("syncwidget", handle_sync_widget_command))
    application.add_handler(CallbackQueryHandler(handle_history_callback, pattern=r"^hist:"))
    application.add_handler(CallbackQueryHandler(handle_income_callback, pattern=r"^income:"))
    application.add_handler(CallbackQueryHandler(handle_month_summary_callback, pattern=r"^summary_month:"))
    application.add_handler(CallbackQueryHandler(handle_week_summary_callback, pattern=r"^summary_week:"))
    application.add_handler(CallbackQueryHandler(handle_category_drill_callback, pattern=r"^catdrill:"))
    application.add_handler(CallbackQueryHandler(handle_category_back_callback, pattern=r"^catback:"))
    application.add_handler(CallbackQueryHandler(handle_sync_callback, pattern=r"^sync:"))
    application.add_handler(CallbackQueryHandler(handle_recategorize_callback, pattern=r"^recat:"))
    application.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    # Own group: it runs for every update and returns at once unless the
    # update is a widget tap, so it never stops the handlers above.
    application.add_handler(TypeHandler(Update, handle_widget_query), group=-1)
    application.add_error_handler(handle_error)

    tzinfo = ZoneInfo(settings.timezone)
    application.job_queue.run_daily(
        send_daily_summary,
        time=dt.time(hour=settings.daily_summary_hour, tzinfo=tzinfo),
        name="daily_summary",
    )
    application.job_queue.run_monthly(
        send_month_end_summary,
        when=dt.time(hour=settings.daily_summary_hour, tzinfo=tzinfo),
        day=-1,
        name="month_end_summary",
    )
    application.job_queue.run_monthly(
        send_monthly_reconciliation_prompt,
        when=dt.time(hour=settings.reconciliation_hour, tzinfo=tzinfo),
        day=1,
        name="monthly_reconciliation",
    )
    application.job_queue.run_repeating(
        send_db_backup,
        interval=settings.backup_interval_hours * 3600,
        first=300,
        name="db_backup",
    )

    return application


def _apply_timezone() -> None:
    """Make every ``dt.datetime.now()`` call across the app (storage,
    /today-/week boundaries, history log dates, chart labels...) reflect
    ``settings.timezone`` instead of the process's default system clock --
    which, in Docker, is UTC regardless of the host machine's timezone."""
    os.environ["TZ"] = settings.timezone
    if hasattr(time, "tzset"):  # not available on Windows
        time.tzset()
    logger.info("Using timezone %s", settings.timezone)


def main() -> None:
    setup_logging()
    _apply_timezone()
    logger.info("Initializing database at %s", settings.database_full_path)
    init_db()

    application = build_application()
    logger.info("Starting bot polling...")
    application.run_polling(allowed_updates=ALLOWED_UPDATES)


if __name__ == "__main__":
    main()
