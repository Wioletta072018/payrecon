from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .importers import normalize_iban
from .matching.allocation import Line
from .matching.names import normalize_name
from .models import (
    Allocation,
    BankTransaction,
    ClientAlias,
    Decision,
    DecisionMode,
    DecisionOutcome,
    Invoice,
    InvoiceStatus,
    TxStatus,
    utcnow,
)

REVIEWABLE = (TxStatus.PROPOSED, TxStatus.QUEUED)


class LedgerConflict(Exception):
    """The action is not possible in the current state of the data."""


def same_lines(a: Sequence[Line], b: Sequence[Line]) -> bool:
    def key(lines: Sequence[Line]) -> list[tuple[int, int]]:
        return sorted((line.invoice_id or 0, line.amount_cents) for line in lines)

    return key(a) == key(b)


class Ledger:
    def __init__(self, session: Session, *, clock: Callable[[], datetime] = utcnow) -> None:
        self.session = session
        self.clock = clock

    def _locked_invoice(self, invoice_id: int) -> Invoice:
        invoice = self.session.scalars(
            select(Invoice)
            .where(Invoice.id == invoice_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one_or_none()
        if invoice is None:
            raise LedgerConflict(f"рахунку {invoice_id} не існує")
        return invoice

    def _check(
        self, tx: BankTransaction, lines: Sequence[Line], client_id: int | None
    ) -> tuple[dict[int, Invoice], int | None]:
        """Every check before the first change; returns the invoices and the client."""
        if not lines:
            raise LedgerConflict("немає чого проводити")
        if any(line.amount_cents <= 0 for line in lines):
            raise LedgerConflict("сума рознесення має бути додатною")
        if sum(line.amount_cents for line in lines) > tx.amount_cents:
            raise LedgerConflict("рознесено більше, ніж сума платежу")
        per_invoice: Counter[int] = Counter()
        for line in lines:
            if line.invoice_id is not None:
                per_invoice[line.invoice_id] += line.amount_cents
        invoices: dict[int, Invoice] = {}
        for invoice_id in sorted(per_invoice):
            invoice = self._locked_invoice(invoice_id)
            if invoice.currency != tx.currency:
                raise LedgerConflict(
                    f"рахунок {invoice.number} у {invoice.currency}, а платіж у {tx.currency}"
                )
            if invoice.status in (InvoiceStatus.PAID, InvoiceStatus.CANCELLED):
                raise LedgerConflict(f"рахунок {invoice.number} має статус {invoice.status}")
            if invoice.residual_cents < per_invoice[invoice_id]:
                raise LedgerConflict(f"борг за рахунком {invoice.number} менший за рознесену суму")
            invoices[invoice_id] = invoice
        owners = {invoice.client_id for invoice in invoices.values()}
        if client_id is None and len(owners) == 1:
            client_id = next(iter(owners))
        if len(owners) > 1 or (client_id is not None and owners - {client_id}):
            raise LedgerConflict("рахунки належать іншому клієнту")
        if client_id is None and any(line.invoice_id is None for line in lines):
            raise LedgerConflict("для авансу потрібен відомий клієнт")
        return invoices, client_id

    def apply(
        self,
        tx: BankTransaction,
        lines: Sequence[Line],
        decision: Decision,
        client_id: int | None,
    ) -> None:
        with self.session.begin_nested():
            invoices, client_id = self._check(tx, lines, client_id)
            for line in lines:
                if line.invoice_id is not None:
                    invoice = invoices[line.invoice_id]
                    invoice.paid_cents += line.amount_cents
                    invoice.refresh_status()
                self.session.add(
                    Allocation(
                        transaction=tx,
                        invoice_id=line.invoice_id,
                        client_id=client_id,
                        amount_cents=line.amount_cents,
                        kind="invoice" if line.invoice_id is not None else "advance",
                        decision=decision,
                    )
                )
            tx.status = TxStatus.POSTED
            tx.client_id = client_id

    def _locked_tx(self, tx_id: int) -> BankTransaction:
        tx = self.session.get(BankTransaction, tx_id, with_for_update=True, populate_existing=True)
        if tx is None:
            raise LedgerConflict(f"платежу {tx_id} не існує")
        return tx

    def _tx_for_review(self, tx_id: int) -> BankTransaction:
        tx = self._locked_tx(tx_id)
        if tx.status not in REVIEWABLE:
            raise LedgerConflict(f"платіж {tx_id} має статус {tx.status} і не чекає на перевірку")
        return tx

    @staticmethod
    def system_decision(tx: BankTransaction) -> Decision | None:
        system = [d for d in tx.decisions if d.mode is not DecisionMode.HUMAN]
        return system[-1] if system else None

    def resolve(
        self,
        tx_id: int,
        lines: Sequence[Line],
        *,
        actor: str,
        client_id: int | None = None,
        remember_payer: bool = False,
    ) -> Decision:
        """Post the payment the way the accountant decided.

        The client comes from the chosen invoices (third-party payments are common); for a
        pure advance, from the system's proposal. ``remember_payer`` ties the payer's IBAN
        and name to that client, so the next payment from them is recognised.
        """
        with self.session.begin_nested():
            tx = self._tx_for_review(tx_id)
            system = self.system_decision(tx)
            if (
                client_id is None
                and system is not None
                and all(line.invoice_id is None for line in lines)
            ):
                client_id = system.client_id
            agreed = (
                system is not None
                and bool(system.proposal)
                and same_lines([Line.from_dict(d) for d in system.proposal], lines)
            )
            decision = Decision(
                transaction=tx,
                step="human",
                rule="confirmed" if agreed else "manual",
                score=1.0,
                reason="Рішення бухгалтера",
                mode=DecisionMode.HUMAN,
                outcome=DecisionOutcome.POSTED,
                proposal=[line.as_dict() for line in lines],
                client_id=client_id,
                reviewed_decision_id=system.id if system else None,
                agreed=agreed,
                actor=actor,
            )
            self.session.add(decision)
            self.apply(tx, lines, decision, client_id)
            decision.client_id = tx.client_id
            if remember_payer:
                self.remember_payer(tx)
            self.session.flush()
        return decision

    def confirm(self, tx_id: int, *, actor: str) -> Decision:
        tx = self._tx_for_review(tx_id)
        system = self.system_decision(tx)
        if system is None or not system.proposal:
            raise LedgerConflict("немає пропозиції системи, яку можна підтвердити")
        lines = [Line.from_dict(d) for d in system.proposal]
        return self.resolve(tx_id, lines, actor=actor, client_id=system.client_id)

    def ignore(self, tx_id: int, *, actor: str, reason: str = "Не оплата рахунку") -> Decision:
        with self.session.begin_nested():
            tx = self._tx_for_review(tx_id)
            system = self.system_decision(tx)
            decision = Decision(
                transaction=tx,
                step="human",
                rule="ignored",
                reason=reason,
                mode=DecisionMode.HUMAN,
                outcome=DecisionOutcome.IGNORED,
                reviewed_decision_id=system.id if system else None,
                agreed=system is not None and not system.proposal,
                actor=actor,
            )
            self.session.add(decision)
            tx.status = TxStatus.IGNORED
            self.session.flush()
        return decision

    def revert(self, tx_id: int, *, actor: str) -> int:
        """Amounts go back onto the invoices; the allocation rows stay in the history."""
        with self.session.begin_nested():
            tx = self._locked_tx(tx_id)
            active = [a for a in tx.allocations if a.reverted_at is None]
            if not active:
                raise LedgerConflict("немає чого скасовувати")
            now = self.clock()
            for allocation in sorted(active, key=lambda a: a.invoice_id or 0):
                if allocation.invoice_id is not None:
                    invoice = self._locked_invoice(allocation.invoice_id)
                    invoice.paid_cents -= allocation.amount_cents
                    invoice.refresh_status()
                allocation.reverted_at = now
                allocation.reverted_by = actor
            self.session.add(
                Decision(
                    transaction=tx,
                    step="human",
                    rule="revert",
                    reason="Проведення скасовано",
                    mode=DecisionMode.HUMAN,
                    outcome=DecisionOutcome.REVERTED,
                    actor=actor,
                )
            )
            tx.status = TxStatus.QUEUED
            self.session.flush()
        return len(active)

    def remember_payer(self, tx: BankTransaction) -> None:
        """Only on explicit request: a person who once paid for a company with a private card
        must not become that company for good."""
        if tx.client_id is None:
            return
        candidates = []
        iban = normalize_iban(tx.payer_iban)
        if iban:
            candidates.append(("iban", iban))
        name = normalize_name(tx.payer_name)
        if name:
            candidates.append(("name", name))
        for kind, value in candidates:
            exists = self.session.scalar(
                select(ClientAlias.id).where(ClientAlias.kind == kind, ClientAlias.value == value)
            )
            if exists is None:
                self.session.add(
                    ClientAlias(client_id=tx.client_id, kind=kind, value=value, source="human")
                )
        self.session.flush()
