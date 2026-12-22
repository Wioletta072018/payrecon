from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from payrecon.config import Settings
from payrecon.dunning import DunningPlanner, next_window_start
from payrecon.matching.engine import MatchingEngine
from payrecon.models import Client, DunningEvent, OutboxMessage

from .factories import NOW, add_client, add_invoice, add_payment, add_statement


def plan(session: Session, settings: Settings, now: datetime = NOW) -> DunningPlanner:
    return DunningPlanner(session, settings, clock=lambda: now)


@pytest.fixture
def client(session: Session) -> Client:
    add_statement(session, NOW - timedelta(hours=1))
    return add_client(session, 'ТОВ "Ромашка"', tax_code="12345678", emails=("buh@romashka.ua",))


def events(session: Session) -> list[tuple[int, str, str | None]]:
    rows = session.scalars(select(DunningEvent).order_by(DunningEvent.stage))
    return [(e.stage, e.status, e.reason) for e in rows]


def test_first_reminder_is_the_first_overdue_letter(
    session: Session, settings: Settings, client: Client
) -> None:
    """Twelve days overdue and never reminded: the friendly letter goes first, not the final."""
    add_invoice(session, client, "1043", 120_000, due_at=date(2026, 11, 20))

    stats = plan(session, settings).run()

    assert (stats.planned, stats.skipped, stats.stopped) == (1, 1, None)
    assert events(session) == [(0, "skipped", "overdue"), (1, "planned", None)]
    message = session.scalars(select(OutboxMessage)).one()
    assert message.recipient == "buh@romashka.ua"
    assert message.subject == "Рахунок №1043 не оплачено"
    assert "1\u00a0200,00\u00a0UAH" in message.body
    assert "приложен" not in message.body
    assert message.idem_key.endswith(":1")


def test_stages_advance_one_at_a_time_with_a_gap(
    session: Session, settings: Settings, client: Client
) -> None:
    add_invoice(session, client, "1", 50_000, due_at=date(2026, 6, 1))
    subjects = []
    for week in range(5):
        moment = NOW + timedelta(days=7 * week)
        add_statement(session, moment - timedelta(hours=1))
        plan(session, settings, moment).run()
        subjects.append(len(session.scalars(select(OutboxMessage)).all()))
    assert subjects == [1, 2, 3, 4, 4]
    final = session.scalars(select(OutboxMessage).order_by(OutboxMessage.id.desc())).first()
    assert final is not None and final.subject.startswith("Останнє нагадування")


def test_pre_due_and_not_yet_due(session: Session, settings: Settings, client: Client) -> None:
    add_invoice(session, client, "1", 50_000, due_at=date(2026, 12, 4))
    add_invoice(session, client, "2", 50_000, due_at=date(2026, 12, 20))

    stats = plan(session, settings).run()

    assert stats.planned == 1
    assert session.scalars(select(OutboxMessage.subject)).one().startswith("Нагадування")


def test_rerun_does_not_duplicate(session: Session, settings: Settings, client: Client) -> None:
    add_invoice(session, client, "1", 50_000, due_at=date(2026, 11, 20))
    assert plan(session, settings).run().planned == 1
    assert plan(session, settings).run().planned == 0
    week_later = NOW + timedelta(days=7)
    add_statement(session, week_later - timedelta(hours=1))
    later = plan(session, settings, week_later).run()
    assert (later.planned, later.skipped) == (1, 0)


@pytest.mark.parametrize("hours_ago", [None, 30])
def test_stale_statement_stops_everything(
    session: Session, settings: Settings, hours_ago: int | None
) -> None:
    if hours_ago is not None:
        add_statement(session, NOW - timedelta(hours=hours_ago))
    client = add_client(session, 'ТОВ "Ромашка"', emails=("a@b.ua",))
    add_invoice(session, client, "1", 50_000, due_at=date(2026, 11, 1))

    stats = plan(session, settings).run()

    assert (stats.planned, stats.stopped) == (0, "stale_statement")


@pytest.mark.parametrize(
    "moment",
    [
        datetime(2026, 12, 2, 18, 30, tzinfo=UTC),
        datetime(2026, 12, 5, 10, 0, tzinfo=UTC),
    ],
)
def test_quiet_hours_and_weekends(session: Session, settings: Settings, moment: datetime) -> None:
    add_statement(session, moment - timedelta(hours=1))
    client = add_client(session, 'ТОВ "Ромашка"', emails=("a@b.ua",))
    add_invoice(session, client, "1", 50_000, due_at=date(2026, 11, 1))

    assert plan(session, settings, moment).run().stopped == "outside_sending_hours"
    relaxed = settings.model_copy(update={"weekends_off": False, "sending_hours_end": 23})
    assert plan(session, relaxed, moment).run().planned == 1


def test_paused_client_and_paid_invoice_are_skipped(
    session: Session, settings: Settings, client: Client
) -> None:
    add_invoice(session, client, "1", 50_000, due_at=date(2026, 11, 1))
    paid = add_invoice(session, client, "2", 50_000, due_at=date(2026, 11, 1))
    paid.paid_cents = 50_000
    paid.refresh_status()
    silent = add_client(session, "ФОП Без пошти", emails=())
    add_invoice(session, silent, "3", 50_000, due_at=date(2026, 11, 1))
    client.dunning_paused_until = date(2026, 12, 2)

    assert plan(session, settings).run().planned == 0

    client.dunning_paused_until = date(2026, 12, 1)
    assert plan(session, settings).run().planned == 1


def test_daily_cap(session: Session, settings: Settings, client: Client) -> None:
    for number in ("1", "2", "3"):
        add_invoice(session, client, number, 50_000, due_at=date(2026, 11, 1))
    capped = settings.model_copy(update={"daily_email_cap": 2})

    first = plan(session, capped).run()
    second = plan(session, capped, NOW + timedelta(hours=1)).run()
    tomorrow = NOW + timedelta(days=1, hours=1)
    add_statement(session, tomorrow - timedelta(hours=1))
    next_day = plan(session, capped, tomorrow).run()

    assert (first.planned, first.stopped) == (2, "daily_cap")
    assert (second.planned, second.stopped) == (0, "daily_cap")
    assert next_day.planned == 1


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 12, 4, 18, 0, tzinfo=UTC), datetime(2026, 12, 7, 7, 0, tzinfo=UTC)),
        (datetime(2026, 12, 2, 5, 0, tzinfo=UTC), datetime(2026, 12, 2, 7, 0, tzinfo=UTC)),
        (NOW, NOW),
    ],
)
def test_next_window_start(settings: Settings, now: datetime, expected: datetime) -> None:
    assert next_window_start(settings, now) == expected


def test_no_reminders_while_payments_are_unmatched(
    session: Session, settings: Settings, client: Client
) -> None:
    add_invoice(session, client, "1", 50_000, due_at=date(2026, 11, 1))
    add_payment(session, 50_000, "рах. 1", tax_code="12345678")

    assert plan(session, settings).run().stopped == "unmatched_payments"


def test_paid_invoice_waiting_for_review_is_held(
    session: Session, settings: Settings, client: Client
) -> None:
    """In shadow mode the invoice stays open until the payment is confirmed."""
    add_invoice(session, client, "1", 50_000, due_at=date(2026, 11, 1))
    stranger = add_client(session, 'ТОВ "Вектор"', tax_code="87654321", emails=("v@v.ua",))
    add_invoice(session, stranger, "2", 70_000, due_at=date(2026, 11, 1))
    unrelated = add_client(session, 'ТОВ "Горизонт"', tax_code="11111111", emails=("g@g.ua",))
    add_invoice(session, unrelated, "3", 90_000, due_at=date(2026, 11, 1))
    add_payment(session, 50_000, "рах. 1", tax_code="12345678")
    add_payment(session, 70_000, "За послуги", payer_name="Іваненко Іван")
    MatchingEngine(session, settings).run()

    stats = plan(session, settings).run()

    assert (stats.planned, stats.held) == (1, 2)
    assert session.scalars(select(OutboxMessage.recipient)).one() == "g@g.ua"
