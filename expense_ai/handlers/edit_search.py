"""Handlers for undoing the last entry and for exporting."""

from __future__ import annotations

import csv
import datetime as dt
import json
from pathlib import Path

from expense_ai.config import settings
from expense_ai.database import repository, session_scope
from expense_ai.finance import describe_transfer, format_amount
from expense_ai.models.schemas import DeleteIntent, ExportIntent
from expense_ai.periods import resolve_period


def handle_delete(intent: DeleteIntent) -> str:
    with session_scope() as session:
        if intent.target == "last_income":
            income = repository.last_income(session)
            if income is None:
                return "You don't have any income entries yet."
            summary = format_amount(income.amount, income.currency)
            repository.delete_income(session, income.id)
            return f"\U0001F5D1 Deleted income entry: {summary}"

        if intent.target == "last_transfer":
            transfer = repository.last_transfer(session)
            if transfer is None:
                return "You don't have any balance/savings adjustments or transfers yet."
            summary = describe_transfer(transfer)
            repository.delete_transfer(session, transfer.id)
            return f"\U0001F5D1 Deleted adjustment/transfer: {summary}"

        expense = repository.last_expense(session)
        if expense is None:
            return "You don't have any expenses yet."
        summary = f"{format_amount(expense.amount, expense.currency)} ({expense.category})"
        repository.delete_expense(session, expense.id)
        return f"\U0001F5D1 Deleted expense: {summary}"


def handle_export(intent: ExportIntent) -> tuple[str, Path | None]:
    with session_scope() as session:
        start, end = resolve_period(intent.period)
        expenses = repository.list_expenses(session, start=start, end=end)
        incomes = repository.list_income(session, start=start, end=end)

        if not expenses and not incomes:
            return "Nothing to export for that period.", None

        timestamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        export_dir = settings.export_dir_full_path

        if intent.format == "csv":
            path = export_dir / f"expenses_{timestamp}.csv"
            with path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["date", "amount", "currency", "category", "description", "source", "notes"])
                for e in expenses:
                    writer.writerow([e.datetime.isoformat(), e.amount, e.currency, e.category, e.description, e.source, e.notes])

        elif intent.format == "json":
            path = export_dir / f"expenses_{timestamp}.json"
            data = {
                "expenses": [
                    {
                        "date": e.datetime.isoformat(),
                        "amount": e.amount,
                        "currency": e.currency,
                        "category": e.category,
                        "description": e.description,
                    }
                    for e in expenses
                ],
                "income": [
                    {"date": i.datetime.isoformat(), "amount": i.amount, "currency": i.currency, "description": i.description}
                    for i in incomes
                ],
            }
            path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

        elif intent.format == "xlsx":
            from openpyxl import Workbook

            path = export_dir / f"expenses_{timestamp}.xlsx"
            wb = Workbook()
            ws_expenses = wb.active
            ws_expenses.title = "Expenses"
            ws_expenses.append(["Date", "Amount", "Currency", "Category", "Description", "Source", "Notes"])
            for e in expenses:
                ws_expenses.append([e.datetime.isoformat(), e.amount, e.currency, e.category, e.description, e.source, e.notes])

            ws_income = wb.create_sheet("Income")
            ws_income.append(["Date", "Amount", "Currency", "Description"])
            for i in incomes:
                ws_income.append([i.datetime.isoformat(), i.amount, i.currency, i.description])
            wb.save(path)

        else:  # pdf
            from reportlab.lib.pagesizes import A4
            from reportlab.pdfgen import canvas

            path = export_dir / f"expenses_{timestamp}.pdf"
            c = canvas.Canvas(str(path), pagesize=A4)
            width, height = A4
            y = height - 50
            c.setFont("Helvetica-Bold", 14)
            c.drawString(50, y, f"Expense Report — {intent.period.replace('_', ' ').title()}")
            y -= 30
            c.setFont("Helvetica", 10)
            for e in expenses:
                if y < 50:
                    c.showPage()
                    y = height - 50
                c.drawString(50, y, f"{e.datetime.strftime('%Y-%m-%d')}  {format_amount(e.amount, e.currency):>15}  {e.category:<15}  {e.description}")
                y -= 15
            c.save()

    return f"\U0001F4E4 Exported {len(expenses)} expense(s) as {intent.format.upper()}", path
