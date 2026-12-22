from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from payrecon.invoices import parse_invoices_csv, upsert_invoices
from payrecon.models import Client, Invoice

CSV = (
    "number,issued_at,due_at,amount,currency,client_name,client_tax_code,client_email\n"
    'INV-1043,2026-11-01,2026-11-11,1200.50,uah,"ТОВ ""Ромашка""",1234-5678,'
    "buh@romashka.ua; ceo@romashka.ua\n"
    'INV-1044,2026-11-15,2026-11-25,800,UAH,"ТОВ ""Ромашка""",12345678,\n'
    "77,2026-11-20,2026-11-30,500,UAH,ФОП Петренко,,petrenko@example.com\n"
).encode()


def test_parse() -> None:
    rows = parse_invoices_csv(CSV)
    first = rows[0]
    assert (first.number, first.amount_cents, first.currency) == ("INV-1043", 120050, "UAH")
    assert first.client_tax_code == "12345678"
    assert first.client_emails == ("buh@romashka.ua", "ceo@romashka.ua")
    assert first.due_at == date(2026, 11, 11)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"number,amount\n1,10\n", "missing columns"),
        (CSV.replace(b"1200.50", b"-5"), "line 2: amount must be positive"),
        (CSV.replace(b"2026-11-11", b"11.11.2026"), "line 2"),
        (CSV.replace(b"petrenko@example.com", b'"a@b.ua, evil@x.io"'), "invalid e-mail"),
        (CSV.replace(b"petrenko@example.com", b"Boss <boss@x.io>"), "invalid e-mail"),
    ],
)
def test_parse_errors(data: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_invoices_csv(data)


def test_upsert_is_idempotent(session: Session) -> None:
    rows = parse_invoices_csv(CSV)

    first = upsert_invoices(session, rows)
    again = upsert_invoices(session, rows)

    assert (first.clients_new, first.invoices_new, first.invoices_existing) == (2, 3, 0)
    assert (again.clients_new, again.invoices_new, again.invoices_existing) == (0, 0, 3)
    romashka = session.scalars(select(Client).where(Client.tax_code == "12345678")).one()
    assert romashka.emails == ["buh@romashka.ua", "ceo@romashka.ua"]
    numbers = {i.number_norm: i.client_id for i in session.scalars(select(Invoice))}
    assert numbers["1043"] == numbers["1044"] == romashka.id
    assert set(numbers) == {"1043", "1044", "77"}
