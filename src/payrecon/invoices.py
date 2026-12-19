from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from .importers import normalize_tax_code
from .matching.invoice_numbers import norm
from .matching.names import normalize_name
from .models import Client, Invoice
from .money import parse_amount

REQUIRED = ("number", "issued_at", "due_at", "amount", "client_name")
EMAIL = re.compile(r"[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[^@\s,;<>\"']+")


@dataclass(frozen=True)
class InvoiceRow:
    number: str
    issued_at: date
    due_at: date
    amount_cents: int
    currency: str
    client_name: str
    client_tax_code: str | None
    client_emails: tuple[str, ...]


@dataclass(frozen=True)
class InvoiceImport:
    clients_new: int
    invoices_new: int
    invoices_existing: int


def parse_invoices_csv(data: bytes, *, encoding: str = "utf-8") -> list[InvoiceRow]:
    reader = csv.DictReader(io.StringIO(data.decode(encoding).lstrip("\ufeff")))
    missing = [c for c in REQUIRED if c not in (reader.fieldnames or [])]
    if missing:
        raise ValueError(f"missing columns: {', '.join(missing)}")
    rows: list[InvoiceRow] = []
    for line_no, raw in enumerate(reader, start=2):
        try:
            amount = parse_amount(raw["amount"])
            if amount <= 0:
                raise ValueError("amount must be positive")
            if not raw["number"].strip() or not raw["client_name"].strip():
                raise ValueError("number and client_name are required")
            emails = tuple(
                e.strip() for e in (raw.get("client_email") or "").split(";") if e.strip()
            )
            bad = [e for e in emails if not EMAIL.fullmatch(e)]
            if bad:
                raise ValueError(f"invalid e-mail address: {bad[0]!r}")
            rows.append(
                InvoiceRow(
                    number=raw["number"].strip(),
                    issued_at=date.fromisoformat(raw["issued_at"].strip()),
                    due_at=date.fromisoformat(raw["due_at"].strip()),
                    amount_cents=amount,
                    currency=(raw.get("currency") or "UAH").strip().upper(),
                    client_name=raw["client_name"].strip(),
                    client_tax_code=normalize_tax_code(raw.get("client_tax_code")),
                    client_emails=emails,
                )
            )
        except ValueError as exc:
            raise ValueError(f"line {line_no}: {exc}") from exc
    return rows


def upsert_invoices(session: Session, rows: list[InvoiceRow]) -> InvoiceImport:
    by_tax = {
        c.tax_code: c for c in session.scalars(select(Client).where(Client.tax_code.is_not(None)))
    }
    by_name = {
        c.name_norm: c for c in session.scalars(select(Client).where(Client.tax_code.is_(None)))
    }
    existing = set(session.scalars(select(Invoice.number_norm)))
    clients_new = invoices_new = invoices_existing = 0
    for row in rows:
        name_norm = normalize_name(row.client_name)
        client = by_tax.get(row.client_tax_code) if row.client_tax_code else by_name.get(name_norm)
        if client is None:
            client = Client(
                name=row.client_name,
                name_norm=name_norm,
                tax_code=row.client_tax_code,
                emails=list(row.client_emails),
            )
            session.add(client)
            session.flush()
            clients_new += 1
            if row.client_tax_code:
                by_tax[row.client_tax_code] = client
            else:
                by_name[name_norm] = client
        elif row.client_emails and not client.emails:
            client.emails = list(row.client_emails)
        number_norm = norm(row.number)
        if number_norm in existing:
            invoices_existing += 1
            continue
        session.add(
            Invoice(
                client_id=client.id,
                number=row.number,
                number_norm=number_norm,
                issued_at=row.issued_at,
                due_at=row.due_at,
                amount_cents=row.amount_cents,
                currency=row.currency,
            )
        )
        existing.add(number_norm)
        invoices_new += 1
    session.flush()
    return InvoiceImport(clients_new, invoices_new, invoices_existing)
