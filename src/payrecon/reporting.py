from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import STEPS, Settings
from .dunning import statement_is_fresh, unmatched_payments
from .evaluation import review_agreement
from .models import BankTransaction, Invoice, InvoiceStatus, OutboxMessage

AUTO_READY_MAX_ERROR = 0.005


def build_report(session: Session, settings: Settings, today: date) -> dict[str, Any]:
    tx_counts = {
        status: count
        for status, count in session.execute(
            select(BankTransaction.status, func.count()).group_by(BankTransaction.status)
        )
    }
    open_statuses = [InvoiceStatus.OPEN, InvoiceStatus.PARTIALLY_PAID]
    debt = {
        currency: int(cents)
        for currency, cents in session.execute(
            select(Invoice.currency, func.sum(Invoice.amount_cents - Invoice.paid_cents))
            .where(Invoice.status.in_(open_statuses))
            .group_by(Invoice.currency)
            .order_by(Invoice.currency)
        )
    }
    overdue = session.scalar(
        select(func.count()).where(Invoice.status.in_(open_statuses), Invoice.due_at < today)
    )
    outbox = {
        status: count
        for status, count in session.execute(
            select(OutboxMessage.status, func.count()).group_by(OutboxMessage.status)
        )
    }
    agreement = review_agreement(session)
    steps = {}
    for step in STEPS:
        stats = agreement.get(step)
        upper = stats.error_upper_95 if stats else None
        steps[step] = {
            "reviewed": stats.proposals if stats else 0,
            "agreed": stats.correct if stats else 0,
            "precision": stats.precision if stats else None,
            "error_upper_95": upper,
            "auto": step in settings.auto_steps,
            "ready_for_auto": upper is not None and upper <= AUTO_READY_MAX_ERROR,
        }
    return {
        "date": today.isoformat(),
        "transactions": {str(k): v for k, v in tx_counts.items()},
        "open_debt": debt,
        "overdue_invoices": int(overdue or 0),
        "outbox": outbox,
        "steps": steps,
    }


def operational_warnings(session: Session, settings: Settings, now: datetime) -> list[str]:
    """What stops reminders or needs a person right now, for the top of the pages."""
    warnings = []
    if not statement_is_fresh(session, settings, now):
        warnings.append(
            f"Немає виписки за останні {settings.max_statement_age_hours} год — нагадування "
            "не надсилаються, щоб не написати тому, хто вже заплатив."
        )
    waiting = unmatched_payments(session)
    if waiting:
        payments = plural(
            waiting, "платіж ще не пройшов", "платежі ще не пройшли", "платежів ще не пройшли"
        )
        warnings.append(f"{waiting} {payments} зіставлення — нагадування чекають на нього.")
    dead = session.scalar(
        select(func.count()).select_from(OutboxMessage).where(OutboxMessage.status == "dead")
    )
    if dead:
        letters = plural(dead, "лист не доставлено", "листи не доставлено", "листів не доставлено")
        warnings.append(f"{dead} {letters} — див. сторінку «Листи».")
    return warnings


def plural(n: int, one: str, few: str, many: str) -> str:
    """Ukrainian plural: 1 платіж, 2 платежі, 5 платежів, 11 платежів, 21 платіж."""
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many
