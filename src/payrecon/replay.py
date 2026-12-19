from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import Settings
from .evaluation import Truth
from .ledger import REVIEWABLE, Ledger, LedgerConflict, same_lines
from .matching.allocation import Line
from .matching.engine import MatchingEngine
from .models import BankTransaction, Invoice, TxStatus


@dataclass
class ReplayStats:
    days: int = 0
    processed: int = 0
    reviews: Counter[str] = field(default_factory=Counter)

    def as_dict(self) -> dict[str, object]:
        return {"days": self.days, "processed": self.processed, "reviews": dict(self.reviews)}


def review_by_truth(
    ledger: Ledger,
    tx: BankTransaction,
    expected: Truth,
    invoice_ids: dict[str, int],
    actor: str,
) -> str:
    """What an accountant who knows the right answer does."""
    system = Ledger.system_decision(tx)
    proposed = [Line.from_dict(d) for d in system.proposal] if system else []
    wanted = [Line(invoice_ids.get(number), amount) for number, amount in expected.lines]
    if proposed and same_lines(proposed, wanted):
        ledger.confirm(tx.id, actor=actor)
        return "confirmed"
    target = wanted or [Line(invoice_ids.get(n), amount) for n, amount in expected.resolution]
    if target:
        ledger.resolve(tx.id, target, actor=actor)
        return "corrected" if proposed else "resolved_from_queue"
    ledger.ignore(tx.id, actor=actor, reason="Не оплата рахунку")
    return "ignored"


def replay(
    session: Session, settings: Settings, truth: dict[str, Truth], *, actor: str = "simulator"
) -> ReplayStats:
    invoice_ids = {
        number: invoice_id
        for invoice_id, number in session.execute(select(Invoice.id, Invoice.number))
    }
    days = session.scalars(
        select(BankTransaction.booked_at)
        .where(BankTransaction.status == TxStatus.NEW)
        .distinct()
        .order_by(BankTransaction.booked_at)
    ).all()
    stats = ReplayStats()
    for day in days:
        engine = MatchingEngine(session, settings)
        txs = session.scalars(
            select(BankTransaction)
            .where(BankTransaction.status == TxStatus.NEW, BankTransaction.booked_at == day)
            .order_by(BankTransaction.id)
        ).all()
        for tx in txs:
            engine.process(tx)
        ledger = Ledger(session)
        for tx in txs:
            expected = truth.get(tx.bank_ref or "")
            if tx.status not in REVIEWABLE or expected is None:
                continue
            try:
                stats.reviews[review_by_truth(ledger, tx, expected, invoice_ids, actor)] += 1
            except LedgerConflict:
                stats.reviews["conflict"] += 1
        stats.days += 1
        stats.processed += len(txs)
    session.flush()
    return stats
