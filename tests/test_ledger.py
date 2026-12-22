from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from payrecon.config import Settings
from payrecon.ledger import Ledger, LedgerConflict
from payrecon.matching.allocation import Line
from payrecon.matching.engine import MatchingEngine
from payrecon.models import (
    BankTransaction,
    ClientAlias,
    DecisionOutcome,
    InvoiceStatus,
    TxStatus,
)

from .factories import add_client, add_invoice, add_payment


def test_confirm_posts_system_proposal(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    invoice = add_invoice(session, client, "1", 100_000)
    tx = add_payment(session, 100_000, "рах. 1", tax_code="12345678")
    system = MatchingEngine(session, settings).process(tx)

    decision = Ledger(session).confirm(tx.id, actor="anna")

    assert decision.agreed is True
    assert decision.reviewed_decision_id == system.id
    assert decision.actor == "anna"
    assert tx.status is TxStatus.POSTED
    assert invoice.status is InvoiceStatus.PAID


def test_correction_is_recorded_as_disagreement(session: Session, settings: Settings) -> None:
    client = add_client(session, "ФОП Петренко", tax_code="2233445566")
    first = add_invoice(session, client, "10", 50_000)
    second = add_invoice(session, client, "11", 50_000)
    tx = add_payment(session, 50_000, "рах. 10", tax_code="2233445566")
    MatchingEngine(session, settings).process(tx)

    decision = Ledger(session).resolve(tx.id, [Line(second.id, 50_000)], actor="anna")

    assert decision.agreed is False
    assert decision.rule == "manual"
    assert second.status is InvoiceStatus.PAID
    assert first.status is InvoiceStatus.OPEN


def test_cannot_allocate_more_than_owed_or_paid(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    invoice = add_invoice(session, client, "1", 100_000)
    tx = add_payment(session, 150_000, "За послуги", tax_code="12345678")
    MatchingEngine(session, settings).process(tx)
    ledger = Ledger(session)

    with pytest.raises(LedgerConflict, match="менший за рознесену суму"):
        ledger.resolve(tx.id, [Line(invoice.id, 150_000)], actor="anna")
    with pytest.raises(LedgerConflict, match="більше, ніж сума платежу"):
        ledger.resolve(tx.id, [Line(invoice.id, 100_000), Line(None, 60_000)], actor="anna")

    ledger.resolve(tx.id, [Line(invoice.id, 100_000), Line(None, 50_000)], actor="anna")
    assert tx.status is TxStatus.POSTED
    with pytest.raises(LedgerConflict, match="не чекає на перевірку"):
        ledger.ignore(tx.id, actor="anna")


def test_third_party_payment_goes_to_invoice_owner(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    invoice = add_invoice(session, client, "1", 100_000)
    tx = add_payment(session, 100_000, "За послуги", payer_name="Іваненко Іван", iban="UA11")
    MatchingEngine(session, settings).process(tx)

    Ledger(session).resolve(tx.id, [Line(invoice.id, 100_000)], actor="anna")

    assert tx.client_id == client.id
    assert session.scalars(select(ClientAlias)).all() == []


def test_remember_payer_teaches_resolver(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    first = add_invoice(session, client, "1", 100_000)
    add_invoice(session, client, "2", 70_000)
    tx = add_payment(session, 100_000, "За послуги", payer_name="Іваненко Іван", iban="UA991234")
    assert MatchingEngine(session, settings).process(tx).rule == "client_not_found"
    Ledger(session).resolve(tx.id, [Line(first.id, 100_000)], actor="anna", remember_payer=True)
    session.commit()

    later = add_payment(session, 70_000, "За послуги", iban="ua99 1234")
    decision = MatchingEngine(session, settings).process(later)

    aliases = {(a.kind, a.value) for a in session.scalars(select(ClientAlias))}
    assert aliases == {("iban", "UA991234"), ("name", "ivanenko ivan")}
    assert decision.client_id == client.id
    assert decision.rule == "unique_combination"


def test_ignore_marks_not_a_payment(session: Session, settings: Settings) -> None:
    tx = add_payment(session, 5_000, "Помилковий платіж", payer_name="Хтось")
    MatchingEngine(session, settings).process(tx)

    decision = Ledger(session).ignore(tx.id, actor="anna", reason="Помилковий платіж")

    assert decision.outcome is DecisionOutcome.IGNORED
    assert decision.agreed is True
    assert tx.status is TxStatus.IGNORED


def test_revert_restores_invoice_and_keeps_history(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    invoice = add_invoice(session, client, "1", 100_000)
    tx = add_payment(session, 100_000, "рах. 1", tax_code="12345678")
    MatchingEngine(session, settings, auto_steps=["number"]).process(tx)
    ledger = Ledger(session)

    assert ledger.revert(tx.id, actor="oleg") == 1

    assert invoice.status is InvoiceStatus.OPEN
    assert invoice.paid_cents == 0
    assert tx.status is TxStatus.QUEUED
    allocation = tx.allocations[0]
    assert allocation.reverted_by == "oleg"
    assert allocation.reverted_at is not None
    assert [d.rule for d in tx.decisions] == ["number_and_amount", "revert"]
    with pytest.raises(LedgerConflict, match="немає чого скасовувати"):
        ledger.revert(tx.id, actor="oleg")
    ledger.resolve(tx.id, [Line(invoice.id, 100_000)], actor="oleg")
    assert invoice.status is InvoiceStatus.PAID


def test_unknown_transaction(session: Session) -> None:
    with pytest.raises(LedgerConflict, match="не існує"):
        Ledger(session).confirm(999, actor="anna")
    assert session.get(BankTransaction, 999) is None


def test_currency_mismatch_is_refused(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    invoice = add_invoice(session, client, "1", 100_000)
    tx = add_payment(session, 100_000, "Payment", tax_code="12345678")
    tx.currency = "EUR"
    MatchingEngine(session, settings).process(tx)

    with pytest.raises(LedgerConflict, match="у UAH, а платіж у EUR"):
        Ledger(session).resolve(tx.id, [Line(invoice.id, 100_000)], actor="anna")
    assert invoice.paid_cents == 0
