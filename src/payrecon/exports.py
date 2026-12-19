from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Allocation, BankTransaction, Client, Decision, Invoice, as_utc

ExportFormat = Literal["excel", "csv"]

COLUMNS = (
    "Дата платежу",
    "Документ банку",
    "Платник",
    "Код платника",
    "IBAN платника",
    "Сума платежу",
    "Валюта",
    "Рахунок №",
    "Клієнт",
    "Код клієнта",
    "Рознесено",
    "Вид",
    "Призначення платежу",
    "Крок",
    "Хто провів",
    "Коли",
)
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(value: str) -> str:
    """A cell that starts like a formula runs as one in Excel (CSV injection): payer names
    and purposes come from the bank statement, so anyone who pays can write them."""
    return f"'{value}" if value.startswith(_FORMULA_START) else value


@dataclass(frozen=True)
class ExportRow:
    booked_at: date
    bank_ref: str
    payer_name: str
    payer_tax_code: str
    payer_iban: str
    payment_cents: int
    currency: str
    invoice_number: str
    client_name: str
    client_tax_code: str
    allocated_cents: int
    kind: str
    purpose: str
    step: str
    actor: str
    posted_at: str


def allocation_rows(
    session: Session,
    date_from: date | None = None,
    date_to: date | None = None,
    *,
    timezone: str = "UTC",
) -> list[ExportRow]:
    query = (
        select(Allocation, BankTransaction, Decision, Invoice, Client)
        .join(BankTransaction, Allocation.transaction_id == BankTransaction.id)
        .join(Decision, Allocation.decision_id == Decision.id)
        .outerjoin(Invoice, Allocation.invoice_id == Invoice.id)
        .outerjoin(Client, Allocation.client_id == Client.id)
        .where(Allocation.reverted_at.is_(None))
        .order_by(BankTransaction.booked_at, BankTransaction.id, Allocation.id)
    )
    if date_from is not None:
        query = query.where(BankTransaction.booked_at >= date_from)
    if date_to is not None:
        query = query.where(BankTransaction.booked_at <= date_to)
    zone = ZoneInfo(timezone)
    rows = []
    for allocation, tx, decision, invoice, client in session.execute(query):
        rows.append(
            ExportRow(
                booked_at=tx.booked_at,
                bank_ref=tx.bank_ref or "",
                payer_name=tx.payer_name or "",
                payer_tax_code=tx.payer_tax_code or "",
                payer_iban=tx.payer_iban or "",
                payment_cents=tx.amount_cents,
                currency=tx.currency,
                invoice_number=invoice.number if invoice is not None else "",
                client_name=client.name if client is not None else "",
                client_tax_code=(client.tax_code or "") if client is not None else "",
                allocated_cents=allocation.amount_cents,
                kind="рахунок" if allocation.kind == "invoice" else "аванс",
                purpose=tx.purpose,
                step=decision.step,
                actor=decision.actor,
                posted_at=as_utc(allocation.created_at).astimezone(zone).strftime("%Y-%m-%d %H:%M"),
            )
        )
    return rows


def _money(cents: int, decimal_sep: str) -> str:
    whole, frac = divmod(cents, 100)
    return f"{whole}{decimal_sep}{frac:02d}"


def render_csv(rows: list[ExportRow], fmt: ExportFormat = "excel") -> bytes:
    """``excel``: UTF-8 with BOM, ";" and decimal comma, which Excel opens as is in Ukrainian
    locale. ``csv``: plain UTF-8, "," and a decimal point, for scripts."""
    excel = fmt == "excel"
    sep = "," if excel else "."
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";" if excel else ",", lineterminator="\r\n")
    writer.writerow(COLUMNS)
    for row in rows:
        writer.writerow(
            [
                row.booked_at.strftime("%d.%m.%Y") if excel else row.booked_at.isoformat(),
                safe_cell(row.bank_ref),
                safe_cell(row.payer_name),
                safe_cell(row.payer_tax_code),
                safe_cell(row.payer_iban),
                _money(row.payment_cents, sep),
                row.currency,
                safe_cell(row.invoice_number),
                safe_cell(row.client_name),
                safe_cell(row.client_tax_code),
                _money(row.allocated_cents, sep),
                row.kind,
                safe_cell(row.purpose),
                row.step,
                safe_cell(row.actor),
                row.posted_at,
            ]
        )
    text = buffer.getvalue()
    return ("\ufeff" + text).encode("utf-8") if excel else text.encode("utf-8")
