"""Matching cascade: client → number and amount → combination → partial payment → person.

A step posts payments by itself only when listed in ``auto_steps``; otherwise it writes a
proposal (shadow mode) for an accountant to confirm or correct. Unconfirmed proposals reserve
invoice residuals so that two payments cannot both settle the same invoice.

A number-and-amount match is split in two steps. ``number``: the amount is unique among the
client's open invoices. ``number_twin``: another open invoice has the same amount, so a typo in
the number would go unnoticed; that step keeps separate statistics.
"""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..config import Settings
from ..ledger import Ledger, LedgerConflict
from ..models import (
    BankTransaction,
    Decision,
    DecisionMode,
    DecisionOutcome,
    Invoice,
    InvoiceStatus,
    TxStatus,
    utcnow,
)
from .allocation import (
    Line,
    OpenInvoice,
    SearchLimit,
    find_allocations,
    plan_full,
    plan_partial,
)
from .clients import ClientResolver
from .invoice_numbers import invoice_numbers

log = logging.getLogger(__name__)

REFUND = re.compile(r"\b(?:повернен\w*|повернут\w*|refund\w*|return of funds)\b", re.IGNORECASE)
_OPEN = (InvoiceStatus.OPEN, InvoiceStatus.PARTIALLY_PAID)
METHOD_LABELS = {
    "tax_code": "податковим кодом",
    "iban": "IBAN",
    "name_exact": "назвою",
    "name_fuzzy": "схожою назвою",
}


def has_twin(matched: list[OpenInvoice], open_invoices: list[OpenInvoice]) -> bool:
    """Does another open invoice of the client have the same residual as a matched one?"""
    ids = {inv.id for inv in matched}
    amounts = {inv.residual_cents for inv in matched}
    return any(inv.id not in ids and inv.residual_cents in amounts for inv in open_invoices)


@dataclass(frozen=True)
class Proposal:
    step: str
    rule: str
    score: float
    reason: str
    client_id: int | None = None
    lines: tuple[Line, ...] = ()
    suggestions: tuple[int, ...] = ()


@dataclass
class EngineStats:
    processed: int = 0
    posted: int = 0
    proposed: int = 0
    queued: int = 0
    by_rule: Counter[str] = field(default_factory=Counter)

    def as_dict(self) -> dict[str, object]:
        return {
            "processed": self.processed,
            "posted": self.posted,
            "proposed": self.proposed,
            "queued": self.queued,
            "by_rule": dict(self.by_rule),
        }


class MatchingEngine:
    def __init__(
        self,
        session: Session,
        settings: Settings,
        *,
        auto_steps: Iterable[str] | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.session = session
        self.settings = settings
        self.auto_steps = set(settings.auto_steps if auto_steps is None else auto_steps)
        self.resolver = ClientResolver(
            session, threshold=settings.name_threshold, margin=settings.name_margin
        )
        self.ledger = Ledger(session, clock=clock)
        self.reserved: defaultdict[int, int] = defaultdict(int)
        self._load_reservations()
        self.stats = EngineStats()

    def _load_reservations(self) -> None:
        pending = self.session.scalars(
            select(BankTransaction)
            .where(BankTransaction.status == TxStatus.PROPOSED)
            .options(selectinload(BankTransaction.decisions))
        )
        for tx in pending:
            decision = Ledger.system_decision(tx)
            for line in decision.proposal if decision else []:
                if line.get("invoice_id"):
                    self.reserved[line["invoice_id"]] += int(line["amount_cents"])

    def _open_invoices(
        self,
        currency: str,
        *,
        client_id: int | None = None,
        numbers: list[str] | None = None,
    ) -> list[tuple[OpenInvoice, int]]:
        query = select(Invoice).where(Invoice.status.in_(_OPEN), Invoice.currency == currency)
        if client_id is not None:
            query = query.where(Invoice.client_id == client_id)
        if numbers is not None:
            query = query.where(Invoice.number_norm.in_(numbers))
        result = []
        for inv in self.session.scalars(query):
            residual = inv.residual_cents - self.reserved[inv.id]
            if residual > 0:
                result.append(
                    (OpenInvoice(inv.id, inv.number_norm, inv.due_at, residual), inv.client_id)
                )
        return result

    def propose(self, tx: BankTransaction) -> Proposal:
        amount, tol = tx.amount_cents, self.settings.amount_tolerance_cents
        if REFUND.search(tx.purpose or ""):
            return Proposal("screen", "refund_marker", 0.0, "У призначенні — повернення коштів")

        numbers = invoice_numbers(tx.purpose or "")
        numbered = self._open_invoices(tx.currency, numbers=numbers) if numbers else []
        match = self.resolver.resolve(tx.payer_tax_code, tx.payer_iban, tx.payer_name)
        if match is None:
            return self._without_client(tx.currency, amount, numbered)

        client_id, score = match.client_id, match.score / 100
        how = f"клієнт за {METHOD_LABELS[match.method]}"
        by_number = [inv for inv, owner in numbered if owner == client_id]
        if numbers and not by_number:
            # The payer cites an invoice that is not among their open ones. Guessing by amount
            # here is dangerous: this may be a second payment of a settled invoice.
            if numbered:
                return Proposal(
                    "suggest",
                    "number_of_other_client",
                    0.0,
                    f"{how}; рахунок із призначення виставлено іншому клієнту",
                    client_id,
                    suggestions=tuple(inv.id for inv, _ in numbered[:3]),
                )
            return Proposal(
                "suggest",
                "number_not_open",
                0.0,
                f"{how}; рахунку з призначення немає серед відкритих — можлива повторна оплата",
                client_id,
            )

        open_invoices = [inv for inv, _ in self._open_invoices(tx.currency, client_id=client_id)]
        total = sum(inv.residual_cents for inv in by_number)
        if by_number and abs(total - amount) <= tol:
            twin = has_twin(by_number, open_invoices)
            return Proposal(
                "number_twin" if twin else "number",
                "number_and_amount",
                score,
                f"{how}; номер і сума збіглися"
                + ("; є інший відкритий рахунок на ту саму суму" if twin else ""),
                client_id,
                tuple(plan_full(by_number)),
            )
        if by_number:
            less = amount < total
            return Proposal(
                "partial",
                "partial_payment" if less else "overpayment_advance",
                score,
                f"{how}; номер є, сума {'менша' if less else 'більша'} за борг",
                client_id,
                tuple(plan_partial(amount, by_number)),
            )

        try:
            combos = find_allocations(
                amount,
                open_invoices,
                tol_cents=tol,
                max_k=self.settings.max_invoices_per_combination,
            )
        except SearchLimit:
            return Proposal(
                "suggest",
                "too_many_open_invoices",
                0.0,
                f"{how}; забагато відкритих рахунків, щоб перебрати комбінації",
                client_id,
            )
        if len(combos) == 1:
            return Proposal(
                "combination",
                "unique_combination",
                score,
                f"{how}; рівно одна комбінація рахунків під суму",
                client_id,
                tuple(plan_full(combos[0])),
            )
        ranked = sorted(open_invoices, key=lambda i: (abs(i.residual_cents - amount), i.due_at))
        return Proposal(
            "suggest",
            "ambiguous" if combos else "no_match",
            0.0,
            f"{how}; під суму підходять кілька комбінацій рахунків"
            if combos
            else f"{how}; немає рахунків, що підходять за сумою",
            client_id,
            suggestions=tuple(inv.id for inv in ranked[:3]),
        )

    def _without_client(
        self, currency: str, amount: int, numbered: list[tuple[OpenInvoice, int]]
    ) -> Proposal:
        """Unknown payer, often a third party paying for a client: only a number can help."""
        clients = {owner for _, owner in numbered}
        invoices = [inv for inv, _ in numbered]
        total = sum(inv.residual_cents for inv in invoices)
        if len(clients) == 1 and abs(total - amount) <= self.settings.amount_tolerance_cents:
            owner = clients.pop()
            others = [i for i, _ in self._open_invoices(currency, client_id=owner)]
            twin = has_twin(invoices, others)
            return Proposal(
                "number_twin" if twin else "number",
                "number_without_client",
                0.9,
                "Платника не знайдено, але номер рахунку і сума збіглися",
                owner,
                tuple(plan_full(invoices)),
            )
        return Proposal(
            "suggest",
            "client_not_found",
            0.0,
            "Платника немає в довіднику",
            suggestions=tuple(inv.id for inv in invoices[:3]),
        )

    def process(self, tx: BankTransaction) -> Decision:
        proposal = self.propose(tx)
        auto = bool(proposal.lines) and proposal.step in self.auto_steps
        if auto:
            outcome = DecisionOutcome.POSTED
        elif proposal.lines:
            outcome = DecisionOutcome.PROPOSED
        else:
            outcome = DecisionOutcome.QUEUED
        decision = Decision(
            transaction=tx,
            step=proposal.step,
            rule=proposal.rule,
            score=proposal.score,
            reason=proposal.reason,
            mode=DecisionMode.AUTO if auto else DecisionMode.SHADOW,
            outcome=outcome,
            proposal=[line.as_dict() for line in proposal.lines],
            suggestions=list(proposal.suggestions),
            client_id=proposal.client_id,
        )
        self.session.add(decision)
        tx.client_id = proposal.client_id
        if auto:
            try:
                self.ledger.apply(tx, proposal.lines, decision, proposal.client_id)
            except LedgerConflict as exc:
                decision.outcome = DecisionOutcome.QUEUED
                decision.reason += f"; не проведено: {exc}"
                tx.status = TxStatus.QUEUED
        else:
            tx.status = TxStatus.PROPOSED if proposal.lines else TxStatus.QUEUED
            for line in proposal.lines:
                if line.invoice_id is not None:
                    self.reserved[line.invoice_id] += line.amount_cents

        self.stats.processed += 1
        self.stats.by_rule[proposal.rule] += 1
        if tx.status is TxStatus.POSTED:
            self.stats.posted += 1
        elif tx.status is TxStatus.PROPOSED:
            self.stats.proposed += 1
        else:
            self.stats.queued += 1
        return decision

    def run(self, limit: int | None = None) -> EngineStats:
        """Each payment is processed in its own savepoint: an unexpected error queues that
        payment for a person and the run goes on. Payments are claimed with
        ``FOR UPDATE SKIP LOCKED``, so runs that overlap (the scheduler and an upload)
        never process one payment twice."""
        query = (
            select(BankTransaction.id)
            .where(BankTransaction.status == TxStatus.NEW)
            .order_by(BankTransaction.booked_at, BankTransaction.id)
        )
        if limit is not None:
            query = query.limit(limit)
        for tx_id in self.session.scalars(query).all():
            reserved = dict(self.reserved)
            try:
                with self.session.begin_nested():
                    tx = self._claim(tx_id)
                    if tx is not None:
                        self.process(tx)
            except Exception as exc:
                log.exception("matching failed for transaction %s", tx_id)
                self.reserved = defaultdict(int, reserved)
                # The rolled-back savepoint released the row lock: claim the payment again.
                failed = self._claim(tx_id)
                if failed is not None:
                    self._queue_after_error(failed, exc)
        self.session.flush()
        return self.stats

    def _claim(self, tx_id: int) -> BankTransaction | None:
        """The payment, locked for this run, if it is still new and no other run holds it."""
        return self.session.scalars(
            select(BankTransaction)
            .where(BankTransaction.id == tx_id, BankTransaction.status == TxStatus.NEW)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        ).one_or_none()

    def _queue_after_error(self, tx: BankTransaction, exc: Exception) -> None:
        self.session.add(
            Decision(
                transaction=tx,
                step="error",
                rule="engine_error",
                reason=f"Помилка зіставлення: {type(exc).__name__}",
                mode=DecisionMode.SHADOW,
                outcome=DecisionOutcome.QUEUED,
            )
        )
        tx.status = TxStatus.QUEUED
        self.stats.processed += 1
        self.stats.queued += 1
        self.stats.by_rule["engine_error"] += 1
