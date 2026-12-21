from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy.orm import Session

from payrecon.matching.invoice_numbers import norm
from payrecon.matching.names import normalize_name
from payrecon.models import (
    BankTransaction,
    Client,
    ClientAlias,
    Invoice,
    StatementImport,
    TxStatus,
)

NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)


def add_client(
    session: Session,
    name: str,
    *,
    tax_code: str | None = None,
    iban: str | None = None,
    emails: tuple[str, ...] = ("billing@client.example",),
) -> Client:
    client = Client(
        name=name, name_norm=normalize_name(name), tax_code=tax_code, emails=list(emails)
    )
    session.add(client)
    session.flush()
    if iban:
        session.add(ClientAlias(client_id=client.id, kind="iban", value=iban, source="rule"))
        session.flush()
    return client


def add_invoice(
    session: Session,
    client: Client,
    number: str,
    amount_cents: int,
    *,
    due_at: date = date(2026, 11, 20),
) -> Invoice:
    invoice = Invoice(
        client_id=client.id,
        number=number,
        number_norm=norm(number),
        issued_at=due_at - timedelta(days=10),
        due_at=due_at,
        amount_cents=amount_cents,
        currency="UAH",
    )
    session.add(invoice)
    session.flush()
    return invoice


def add_payment(
    session: Session,
    amount_cents: int,
    purpose: str,
    *,
    payer_name: str | None = None,
    tax_code: str | None = None,
    iban: str | None = None,
    booked_at: date = date(2026, 12, 1),
) -> BankTransaction:
    tx = BankTransaction(
        idem_key=uuid.uuid4().hex,
        booked_at=booked_at,
        amount_cents=amount_cents,
        currency="UAH",
        payer_name=payer_name,
        payer_tax_code=tax_code,
        payer_iban=iban,
        purpose=purpose,
        status=TxStatus.NEW,
    )
    session.add(tx)
    session.flush()
    return tx


def add_statement(session: Session, imported_at: datetime) -> None:
    session.add(
        StatementImport(
            source="test",
            file_name="statement.csv",
            file_sha256="0" * 64,
            rows_total=0,
            rows_new=0,
            imported_at=imported_at,
        )
    )
    session.flush()


def fresh(session: Session) -> Session:
    """End the test's transaction and drop cached objects to see writes from other sessions
    (API, worker). This also releases SQLite's read lock."""
    session.rollback()
    session.expire_all()
    return session
