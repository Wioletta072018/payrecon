from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from payrecon.config import Settings
from payrecon.matching.allocation import Line
from payrecon.matching.engine import MatchingEngine
from payrecon.models import DecisionMode, DecisionOutcome, InvoiceStatus, TxStatus

from .factories import add_client, add_invoice, add_payment


def _lines(decision_proposal: list[dict[str, int | None]]) -> list[Line]:
    return [Line.from_dict(d) for d in decision_proposal]


def test_number_and_amount_by_tax_code(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    invoice = add_invoice(session, client, "1043", 120_000)
    tx = add_payment(session, 120_000, "Оплата за рах. №1043", tax_code="12345678")

    decision = MatchingEngine(session, settings).process(tx)

    assert (decision.step, decision.rule) == ("number", "number_and_amount")
    assert decision.mode is DecisionMode.SHADOW
    assert _lines(decision.proposal) == [Line(invoice.id, 120_000)]
    assert tx.status is TxStatus.PROPOSED
    assert invoice.status is InvoiceStatus.OPEN


def test_auto_step_posts_payment(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    invoice = add_invoice(session, client, "1043", 120_000)
    tx = add_payment(session, 120_000, "рах. №01043", tax_code="12345678")

    decision = MatchingEngine(session, settings, auto_steps=["number"]).process(tx)

    assert decision.mode is DecisionMode.AUTO
    assert decision.outcome is DecisionOutcome.POSTED
    assert tx.status is TxStatus.POSTED
    assert invoice.status is InvoiceStatus.PAID
    assert [(a.invoice_id, a.amount_cents, a.kind) for a in tx.allocations] == [
        (invoice.id, 120_000, "invoice")
    ]


def test_client_by_fuzzy_name_and_combination(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Горизонт Плюс"')
    add_client(session, 'ТОВ "Вектор"')
    first = add_invoice(session, client, "1", 100_000)
    second = add_invoice(session, client, "2", 250_000)
    add_invoice(session, client, "3", 400_000)
    tx = add_payment(session, 350_000, "Оплата за послуги", payer_name="Horyzont Plyus LLC")

    decision = MatchingEngine(session, settings).process(tx)

    assert (decision.step, decision.rule) == ("combination", "unique_combination")
    assert "схожою назвою" in decision.reason
    assert _lines(decision.proposal) == [Line(first.id, 100_000), Line(second.id, 250_000)]


def test_number_with_same_amount_twin_is_a_separate_step(
    session: Session, settings: Settings
) -> None:
    """A typo between two same-amount invoices is invisible, so the step is counted apart."""
    client = add_client(session, "ФОП Петренко", tax_code="2233445566")
    september = add_invoice(session, client, "10", 50_000)
    add_invoice(session, client, "11", 50_000)
    add_invoice(session, client, "12", 70_000)
    twin = add_payment(session, 50_000, "Абонплата, рах. 10", tax_code="2233445566")
    unique = add_payment(session, 70_000, "Абонплата, рах. 12", tax_code="2233445566")

    engine = MatchingEngine(session, settings, auto_steps=["number"])
    first = engine.process(twin)
    second = engine.process(unique)

    assert (first.step, first.rule) == ("number_twin", "number_and_amount")
    assert _lines(first.proposal) == [Line(september.id, 50_000)]
    assert twin.status is TxStatus.PROPOSED
    assert (second.step, unique.status) == ("number", TxStatus.POSTED)


def test_identical_amounts_go_to_human(session: Session, settings: Settings) -> None:
    client = add_client(session, "ФОП Петренко", tax_code="2233445566")
    september = add_invoice(session, client, "10", 50_000)
    october = add_invoice(session, client, "11", 50_000)
    tx = add_payment(session, 50_000, "Абонентська плата", tax_code="2233445566")

    decision = MatchingEngine(session, settings).process(tx)

    assert (decision.rule, decision.outcome) == ("ambiguous", DecisionOutcome.QUEUED)
    assert tx.status is TxStatus.QUEUED
    assert set(decision.suggestions) == {september.id, october.id}


def test_third_party_payment_found_by_number(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    invoice = add_invoice(session, client, "1043", 120_000)
    tx = add_payment(
        session, 120_000, "Оплата за ТОВ Ромашка по рах. 1043", payer_name="Іваненко Іван"
    )

    decision = MatchingEngine(session, settings).process(tx)

    assert decision.rule == "number_without_client"
    assert decision.client_id == client.id
    assert _lines(decision.proposal) == [Line(invoice.id, 120_000)]


def test_unknown_payer_without_number_goes_to_human(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    add_invoice(session, client, "1043", 120_000)
    tx = add_payment(session, 120_000, "За послуги", payer_name="Іваненко Іван")

    decision = MatchingEngine(session, settings).process(tx)

    assert decision.rule == "client_not_found"
    assert tx.status is TxStatus.QUEUED


def test_refund_is_screened_out(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    add_invoice(session, client, "1043", 120_000)
    tx = add_payment(session, 120_000, "Повернення коштів за рах. 1043", tax_code="12345678")

    decision = MatchingEngine(session, settings).process(tx)

    assert (decision.step, decision.rule) == ("screen", "refund_marker")
    assert tx.status is TxStatus.QUEUED


def test_partial_payment_and_overpayment(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    invoice = add_invoice(session, client, "5", 100_000)
    other = add_client(session, 'ТОВ "Вектор"', tax_code="87654321")
    other_invoice = add_invoice(session, other, "6", 100_000)
    partial = add_payment(session, 40_000, "Часткова оплата рах. 5", tax_code="12345678")
    over = add_payment(session, 130_000, "Оплата рах. 6", tax_code="87654321")

    engine = MatchingEngine(session, settings, auto_steps=["partial"])
    first = engine.process(partial)
    second = engine.process(over)

    assert first.rule == "partial_payment"
    assert invoice.status is InvoiceStatus.PARTIALLY_PAID
    assert invoice.residual_cents == 60_000
    assert second.rule == "overpayment_advance"
    assert _lines(second.proposal) == [Line(other_invoice.id, 100_000), Line(None, 30_000)]
    assert sorted(a.kind for a in over.allocations) == ["advance", "invoice"]


def test_number_of_closed_invoice_is_not_guessed(session: Session, settings: Settings) -> None:
    """The cited invoice is already paid: maybe a second payment, not another invoice."""
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    paid = add_invoice(session, client, "1", 100_000)
    paid.paid_cents = 100_000
    paid.refresh_status()
    add_invoice(session, client, "2", 100_000)
    tx = add_payment(session, 100_000, "Оплата рах. 1", tax_code="12345678")

    decision = MatchingEngine(session, settings, auto_steps=["combination"]).process(tx)

    assert decision.rule == "number_not_open"
    assert tx.status is TxStatus.QUEUED


def test_number_of_other_client(session: Session, settings: Settings) -> None:
    payer = add_client(session, 'ТОВ "Холдинг"', tax_code="11111111")
    add_invoice(session, payer, "1", 100_000)
    subsidiary = add_client(session, 'ТОВ "Дочка"', tax_code="22222222")
    foreign = add_invoice(session, subsidiary, "2", 100_000)
    tx = add_payment(session, 100_000, "Оплата за ТОВ Дочка, рах. 2", tax_code="11111111")

    decision = MatchingEngine(session, settings, auto_steps=["combination"]).process(tx)

    assert decision.rule == "number_of_other_client"
    assert decision.suggestions == [foreign.id]
    assert tx.status is TxStatus.QUEUED


def test_pending_proposals_reserve_invoice(session: Session, settings: Settings) -> None:
    """Two equal payments citing one invoice: the second must not settle it again."""
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    add_invoice(session, client, "7", 100_000)
    first = add_payment(session, 100_000, "Оплата рах. 7", tax_code="12345678")
    second = add_payment(session, 100_000, "Оплата рах. 7", tax_code="12345678")

    MatchingEngine(session, settings).process(first)
    decision = MatchingEngine(session, settings).process(second)

    assert decision.rule == "number_not_open"
    assert first.status is TxStatus.PROPOSED
    assert second.status is TxStatus.QUEUED


def test_run_processes_only_new_and_counts(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    add_invoice(session, client, "1", 100_000)
    add_payment(session, 100_000, "рах. 1", tax_code="12345678")
    add_payment(session, 5_000, "Повернення коштів", tax_code="12345678")

    stats = MatchingEngine(session, settings).run()
    again = MatchingEngine(session, settings).run()

    assert (stats.processed, stats.proposed, stats.queued) == (2, 1, 1)
    assert stats.by_rule == {"number_and_amount": 1, "refund_marker": 1}
    assert again.processed == 0


def test_auto_conflict_falls_back_to_queue(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    invoice = add_invoice(session, client, "1", 100_000)
    tx = add_payment(session, 100_000, "рах. 1", tax_code="12345678")
    engine = MatchingEngine(session, settings, auto_steps=["number"])
    proposal = engine.propose(tx)
    invoice.status = InvoiceStatus.CANCELLED
    session.flush()
    monkeypatch.setattr(engine, "propose", lambda _tx: proposal)

    decision = engine.process(tx)

    assert decision.outcome is DecisionOutcome.QUEUED
    assert "не проведено" in decision.reason
    assert tx.status is TxStatus.QUEUED
    assert tx.allocations == []


def test_payment_in_another_currency_is_not_matched(session: Session, settings: Settings) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    add_invoice(session, client, "1043", 120_000)
    tx = add_payment(session, 120_000, "Payment for invoice 1043", tax_code="12345678")
    tx.currency = "EUR"

    decision = MatchingEngine(session, settings, auto_steps=["number"]).process(tx)

    assert decision.rule == "number_not_open"
    assert tx.status is TxStatus.QUEUED


def test_too_many_open_invoices_go_to_a_person(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    for n in range(40):
        add_invoice(session, client, str(100 + n), 10_000 + n)
    tx = add_payment(session, 999_999, "За послуги", tax_code="12345678")
    monkeypatch.setattr("payrecon.matching.allocation.SEARCH_BUDGET", 100)

    decision = MatchingEngine(session, settings).process(tx)

    assert decision.rule == "too_many_open_invoices"
    assert tx.status is TxStatus.QUEUED


def test_unexpected_error_queues_one_payment_and_the_run_goes_on(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = add_client(session, 'ТОВ "Ромашка"', tax_code="12345678")
    add_invoice(session, client, "1", 100_000)
    add_invoice(session, client, "2", 70_000)
    broken = add_payment(session, 100_000, "рах. 1", tax_code="12345678")
    fine = add_payment(session, 70_000, "рах. 2", tax_code="12345678")
    engine = MatchingEngine(session, settings)
    real = engine.propose

    def propose(tx: object) -> object:
        if tx is broken:
            raise KeyError("bug")
        return real(tx)  # type: ignore[arg-type]

    monkeypatch.setattr(engine, "propose", propose)
    stats = engine.run()

    assert stats.by_rule == {"engine_error": 1, "number_and_amount": 1}
    assert (broken.status, fine.status) == (TxStatus.QUEUED, TxStatus.PROPOSED)
    assert broken.decisions[-1].rule == "engine_error"
