from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from .config import Settings
from .letters import DEFAULT_LETTERS, Letters, load_letters
from .models import (
    BankTransaction,
    Client,
    DunningEvent,
    Invoice,
    InvoiceStatus,
    OutboxMessage,
    StatementImport,
    TxStatus,
    as_utc,
    utcnow,
)
from .money import format_amount


@dataclass(frozen=True)
class Stage:
    number: int
    offset_days: int
    template: str


DEFAULT_LADDER: tuple[Stage, ...] = (
    Stage(0, -3, "pre_due"),
    Stage(1, 1, "overdue_1"),
    Stage(2, 7, "overdue_2"),
    Stage(3, 14, "escalation"),
    Stage(4, 30, "final"),
)
ACTIVE_EVENTS = ("planned", "sent")


@dataclass
class PlanStats:
    planned: int = 0
    skipped: int = 0
    held: int = 0
    stopped: str | None = None


@dataclass(frozen=True)
class Holds:
    """Invoices that a payment under review may settle."""

    invoices: frozenset[int]
    clients: frozenset[int]
    amounts: frozenset[tuple[str, int]]

    def holds(self, invoice: Invoice) -> bool:
        return (
            invoice.id in self.invoices
            or invoice.client_id in self.clients
            or (invoice.currency, invoice.residual_cents) in self.amounts
        )


def unmatched_payments(session: Session) -> int:
    return int(
        session.scalar(
            select(func.count())
            .select_from(BankTransaction)
            .where(BankTransaction.status == TxStatus.NEW)
        )
        or 0
    )


def review_holds(session: Session) -> Holds:
    invoices: set[int] = set()
    clients: set[int] = set()
    amounts: set[tuple[str, int]] = set()
    waiting = session.scalars(
        select(BankTransaction)
        .where(BankTransaction.status.in_([TxStatus.PROPOSED, TxStatus.QUEUED]))
        .options(selectinload(BankTransaction.decisions))
    )
    for tx in waiting:
        if tx.client_id is not None:
            clients.add(tx.client_id)
        else:
            amounts.add((tx.currency, tx.amount_cents))
        for decision in tx.decisions:
            invoices.update(
                int(line["invoice_id"])
                for line in decision.proposal or []
                if line.get("invoice_id")
            )
            invoices.update(int(i) for i in decision.suggestions or [])
    return Holds(frozenset(invoices), frozenset(clients), frozenset(amounts))


def last_import_at(session: Session) -> datetime | None:
    value = session.scalar(select(func.max(StatementImport.imported_at)))
    return as_utc(value) if value else None


def statement_is_fresh(session: Session, settings: Settings, now: datetime) -> bool:
    last = last_import_at(session)
    return last is not None and now - last <= timedelta(hours=settings.max_statement_age_hours)


def local_today(settings: Settings, now: datetime) -> date:
    return now.astimezone(ZoneInfo(settings.timezone)).date()


def in_sending_window(settings: Settings, now: datetime) -> bool:
    local = now.astimezone(ZoneInfo(settings.timezone))
    if settings.weekends_off and local.weekday() >= 5:
        return False
    return settings.sending_hours_start <= local.hour < settings.sending_hours_end


def next_window_start(settings: Settings, now: datetime) -> datetime:
    """The next moment letters may go out; ``now`` if the window is open."""
    if in_sending_window(settings, now):
        return now
    local = now.astimezone(ZoneInfo(settings.timezone))
    start = local.replace(hour=settings.sending_hours_start, minute=0, second=0, microsecond=0)
    if local.hour >= settings.sending_hours_start:
        start += timedelta(days=1)
    while settings.weekends_off and start.weekday() >= 5:
        start += timedelta(days=1)
    return start.astimezone(UTC)


def render(
    stage: Stage,
    invoice: Invoice,
    today: date,
    company: str,
    templates: Letters = DEFAULT_LETTERS,
) -> tuple[str, str]:
    subject, body = templates[stage.template]
    values = {
        "number": invoice.number,
        "due": invoice.due_at.strftime("%d.%m.%Y"),
        "amount": format_amount(invoice.residual_cents, invoice.currency),
        "days": max((today - invoice.due_at).days, 0),
        "company": company,
    }
    return subject.format(**values), body.format(**values)


class DunningPlanner:
    def __init__(
        self,
        session: Session,
        settings: Settings,
        *,
        ladder: tuple[Stage, ...] = DEFAULT_LADDER,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.session = session
        self.settings = settings
        self.ladder = ladder
        self.clock = clock
        self.letters = load_letters(settings.letters_file)

    def next_stage(self, invoice: Invoice, today: date) -> tuple[Stage | None, list[Stage]]:
        """The stage to send now, if any, and earlier stages that are no longer worth sending."""
        due = [s for s in self.ladder if invoice.due_at + timedelta(days=s.offset_days) <= today]
        done = {event.stage for event in invoice.dunning_events}
        pending = [s for s in due if s.number not in done]
        if not pending:
            return None, []
        active = [e.planned_for for e in invoice.dunning_events if e.status in ACTIVE_EVENTS]
        if active and (today - max(active)).days < self.settings.dunning_min_gap_days:
            return None, []
        obsolete = []
        while pending and pending[0].offset_days < 0 and today > invoice.due_at:
            obsolete.append(pending.pop(0))
        return (pending[0] if pending else None), obsolete

    def run(self) -> PlanStats:
        now = as_utc(self.clock())
        today = local_today(self.settings, now)
        stats = PlanStats()
        if not statement_is_fresh(self.session, self.settings, now):
            stats.stopped = "stale_statement"
            return stats
        if unmatched_payments(self.session):
            stats.stopped = "unmatched_payments"
            return stats
        if not in_sending_window(self.settings, now):
            stats.stopped = "outside_sending_hours"
            return stats
        sent_recently = self.session.scalar(
            select(func.count())
            .select_from(OutboxMessage)
            .where(
                OutboxMessage.kind == "dunning",
                OutboxMessage.created_at >= now - timedelta(hours=24),
            )
        )
        budget = self.settings.daily_email_cap - int(sent_recently or 0)

        invoices = self.session.scalars(
            select(Invoice)
            .join(Client, Client.id == Invoice.client_id)
            .where(
                Invoice.status.in_([InvoiceStatus.OPEN, InvoiceStatus.PARTIALLY_PAID]),
                or_(Client.dunning_paused_until.is_(None), Client.dunning_paused_until < today),
            )
            .order_by(Invoice.due_at, Invoice.id)
            .options(selectinload(Invoice.client), selectinload(Invoice.dunning_events))
        ).all()
        holds = review_holds(self.session)
        for invoice in invoices:
            if invoice.residual_cents <= 0 or not invoice.client.emails:
                continue
            if holds.holds(invoice):
                stats.held += 1
                continue
            stage, obsolete = self.next_stage(invoice, today)
            if stage is None and not obsolete:
                continue
            if stage is not None and budget <= 0:
                stats.stopped = "daily_cap"
                break
            for old in obsolete:
                self.session.add(
                    DunningEvent(
                        invoice_id=invoice.id,
                        stage=old.number,
                        planned_for=today,
                        status="skipped",
                        reason="overdue",
                    )
                )
                stats.skipped += 1
            if stage is None:
                continue
            subject, body = render(stage, invoice, today, self.settings.company_name, self.letters)
            message = OutboxMessage(
                kind="dunning",
                idem_key=f"dunning:{invoice.id}:{stage.number}",
                recipient=invoice.client.emails[0],
                subject=subject,
                body=body,
                invoice_id=invoice.id,
                next_attempt_at=now,
                created_at=now,
            )
            self.session.add(message)
            self.session.flush()
            self.session.add(
                DunningEvent(
                    invoice_id=invoice.id,
                    stage=stage.number,
                    planned_for=today,
                    status="planned",
                    outbox_id=message.id,
                )
            )
            stats.planned += 1
            budget -= 1
        self.session.flush()
        return stats
