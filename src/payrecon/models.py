"""ORM models.

Money is in integer cents (BIGINT). Every decision, by the system or a person, is a row in
``decisions``; allocations are never deleted, a revert only marks them.
"""

from __future__ import annotations

import enum
from datetime import UTC, date, datetime
from typing import Any, ClassVar

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    """SQLite returns naive datetimes and PostgreSQL aware ones; both are UTC here."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[Any, Any]] = {dict[str, Any]: JSON, list[Any]: JSON}


def _enum(cls: type[enum.Enum]) -> Enum:
    return Enum(cls, native_enum=False, length=20, values_callable=lambda e: [m.value for m in e])


class InvoiceStatus(enum.StrEnum):
    OPEN = "open"
    PARTIALLY_PAID = "partially_paid"
    PAID = "paid"
    CANCELLED = "cancelled"


class TxStatus(enum.StrEnum):
    """proposed: a shadow-mode proposal waits for a person; queued: no unambiguous answer;
    ignored: not an invoice payment (refund, mistaken transfer)."""

    NEW = "new"
    PROPOSED = "proposed"
    QUEUED = "queued"
    POSTED = "posted"
    IGNORED = "ignored"


class DecisionMode(enum.StrEnum):
    SHADOW = "shadow"
    AUTO = "auto"
    HUMAN = "human"


class DecisionOutcome(enum.StrEnum):
    POSTED = "posted"
    PROPOSED = "proposed"
    QUEUED = "queued"
    IGNORED = "ignored"
    REVERTED = "reverted"


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300))
    name_norm: Mapped[str] = mapped_column(String(300), index=True)
    tax_code: Mapped[str | None] = mapped_column(String(20), unique=True)
    emails: Mapped[list[Any]] = mapped_column(JSON, default=list)
    dunning_paused_until: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    invoices: Mapped[list[Invoice]] = relationship(back_populates="client")


class ClientAlias(Base):
    __tablename__ = "client_aliases"
    __table_args__ = (UniqueConstraint("kind", "value"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    value: Mapped[str] = mapped_column(String(300))
    source: Mapped[str] = mapped_column(String(20), default="human")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Invoice(Base):
    __tablename__ = "invoices"
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="invoice_amount_positive"),
        CheckConstraint(
            "paid_cents >= 0 AND paid_cents <= amount_cents", name="invoice_paid_range"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    number: Mapped[str] = mapped_column(String(50))
    number_norm: Mapped[str] = mapped_column(String(50), unique=True)
    issued_at: Mapped[date] = mapped_column(Date)
    due_at: Mapped[date] = mapped_column(Date, index=True)
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    paid_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    status: Mapped[InvoiceStatus] = mapped_column(
        _enum(InvoiceStatus), default=InvoiceStatus.OPEN, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    client: Mapped[Client] = relationship(back_populates="invoices")
    dunning_events: Mapped[list[DunningEvent]] = relationship(back_populates="invoice")

    @property
    def residual_cents(self) -> int:
        return self.amount_cents - (self.paid_cents or 0)

    def refresh_status(self) -> None:
        if self.status is InvoiceStatus.CANCELLED:
            return
        if self.paid_cents >= self.amount_cents:
            self.status = InvoiceStatus.PAID
        elif self.paid_cents > 0:
            self.status = InvoiceStatus.PARTIALLY_PAID
        else:
            self.status = InvoiceStatus.OPEN


class StatementImport(Base):
    __tablename__ = "statement_imports"

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(20))
    file_name: Mapped[str] = mapped_column(String(300))
    file_sha256: Mapped[str] = mapped_column(String(64))
    rows_total: Mapped[int] = mapped_column(Integer)
    rows_new: Mapped[int] = mapped_column(Integer)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BankTransaction(Base):
    __tablename__ = "bank_transactions"
    __table_args__ = (CheckConstraint("amount_cents > 0", name="transaction_amount_positive"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    idem_key: Mapped[str] = mapped_column(String(64), unique=True)
    import_id: Mapped[int | None] = mapped_column(ForeignKey("statement_imports.id"))
    booked_at: Mapped[date] = mapped_column(Date, index=True)
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    payer_name: Mapped[str | None] = mapped_column(String(300))
    payer_tax_code: Mapped[str | None] = mapped_column(String(20))
    payer_iban: Mapped[str | None] = mapped_column(String(40))
    purpose: Mapped[str] = mapped_column(Text, default="")
    bank_ref: Mapped[str | None] = mapped_column(String(100), index=True)
    status: Mapped[TxStatus] = mapped_column(_enum(TxStatus), default=TxStatus.NEW, index=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    decisions: Mapped[list[Decision]] = relationship(
        back_populates="transaction", order_by="Decision.id"
    )
    allocations: Mapped[list[Allocation]] = relationship(
        back_populates="transaction", order_by="Allocation.id"
    )


class Decision(Base):
    __tablename__ = "decisions"

    id: Mapped[int] = mapped_column(primary_key=True)
    transaction_id: Mapped[int] = mapped_column(ForeignKey("bank_transactions.id"), index=True)
    step: Mapped[str] = mapped_column(String(20))
    rule: Mapped[str] = mapped_column(String(50))
    score: Mapped[float] = mapped_column(Float, default=0.0)
    reason: Mapped[str] = mapped_column(Text, default="")
    mode: Mapped[DecisionMode] = mapped_column(_enum(DecisionMode))
    outcome: Mapped[DecisionOutcome] = mapped_column(_enum(DecisionOutcome))
    # [{"invoice_id": int | None, "amount_cents": int}]; invoice_id None is a client advance
    proposal: Mapped[list[Any]] = mapped_column(JSON, default=list)
    suggestions: Mapped[list[Any]] = mapped_column(JSON, default=list)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"))
    reviewed_decision_id: Mapped[int | None] = mapped_column(ForeignKey("decisions.id"))
    agreed: Mapped[bool | None] = mapped_column(Boolean)
    actor: Mapped[str] = mapped_column(String(100), default="system")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    transaction: Mapped[BankTransaction] = relationship(back_populates="decisions")


class Allocation(Base):
    __tablename__ = "allocations"
    __table_args__ = (CheckConstraint("amount_cents > 0", name="allocation_amount_positive"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    transaction_id: Mapped[int] = mapped_column(ForeignKey("bank_transactions.id"), index=True)
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoices.id"), index=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"))
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(10))  # invoice | advance
    decision_id: Mapped[int] = mapped_column(ForeignKey("decisions.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reverted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reverted_by: Mapped[str | None] = mapped_column(String(100))

    transaction: Mapped[BankTransaction] = relationship(back_populates="allocations")
    invoice: Mapped[Invoice | None] = relationship()
    decision: Mapped[Decision] = relationship()


class DunningEvent(Base):
    __tablename__ = "dunning_events"
    __table_args__ = (UniqueConstraint("invoice_id", "stage"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id"), index=True)
    stage: Mapped[int] = mapped_column(Integer)
    planned_for: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20))  # planned|sent|skipped|cancelled|failed
    reason: Mapped[str | None] = mapped_column(String(100))
    outbox_id: Mapped[int | None] = mapped_column(ForeignKey("outbox.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    invoice: Mapped[Invoice] = relationship(back_populates="dunning_events")


class OutboxMessage(Base):
    __tablename__ = "outbox"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))
    idem_key: Mapped[str] = mapped_column(String(100), unique=True)
    recipient: Mapped[str] = mapped_column(String(300))
    subject: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoices.id"))
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
