from __future__ import annotations

import smtplib
import ssl
from collections.abc import Callable
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from typing import ClassVar

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from payrecon.config import Settings
from payrecon.dunning import DunningPlanner
from payrecon.matching.engine import MatchingEngine
from payrecon.models import DunningEvent, Invoice, OutboxMessage, as_utc
from payrecon.outbox import MemorySender, OutboxWorker, SendError, SmtpSender

from .factories import NOW, add_client, add_invoice, add_payment, add_statement, fresh

Clock = Callable[[], datetime]


class Clockwork:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def planned(session: Session, settings: Settings) -> Invoice:
    """One overdue invoice and the letter planned for it."""
    add_statement(session, NOW - timedelta(hours=1))
    client = add_client(session, 'ТОВ "Ромашка"', emails=("buh@romashka.ua",))
    invoice = add_invoice(session, client, "1043", 120_000, due_at=date(2026, 11, 30))
    assert DunningPlanner(session, settings, clock=lambda: NOW).run().planned == 1
    session.commit()
    return invoice


def worker(
    factory: sessionmaker[Session], sender: MemorySender, settings: Settings, clock: Clock
) -> OutboxWorker:
    return OutboxWorker(factory, sender, settings, clock=clock)


def message(session: Session) -> OutboxMessage:
    stored = fresh(session).scalars(select(OutboxMessage)).one()
    session.commit()
    return stored


def event_status(session: Session) -> str:
    status = (
        fresh(session).scalars(select(DunningEvent.status).where(DunningEvent.stage == 1)).one()
    )
    session.commit()
    return status


def test_send(
    session: Session, factory: sessionmaker[Session], settings: Settings, planned: Invoice
) -> None:
    sender = MemorySender()

    stats = worker(factory, sender, settings, lambda: NOW).run_once()

    assert stats.sent == 1
    assert sender.sent == [("buh@romashka.ua", f"dunning:{planned.id}:1")]
    stored = message(session)
    assert (stored.status, stored.attempts) == ("sent", 1)
    assert event_status(session) == "sent"


def test_retries_with_backoff_then_dead_letter(
    session: Session, factory: sessionmaker[Session], settings: Settings, planned: Invoice
) -> None:
    sender = MemorySender(fail_times=10)
    clock = Clockwork(NOW)
    strict = settings.model_copy(update={"outbox_max_attempts": 3, "outbox_backoff_s": 60})
    w = worker(factory, sender, strict, clock)

    assert w.run_once().retried == 1
    assert as_utc(message(session).next_attempt_at) == NOW + timedelta(seconds=60)
    assert w.run_once().retried == 0
    clock.now = NOW + timedelta(seconds=61)
    assert w.run_once().retried == 1
    assert as_utc(message(session).next_attempt_at) == clock.now + timedelta(seconds=120)
    clock.now += timedelta(seconds=121)
    assert w.run_once().dead == 1

    stored = message(session)
    assert (stored.status, stored.attempts) == ("dead", 3)
    assert stored.last_error == "SendError: smtp unavailable"
    assert event_status(session) == "failed"


def test_permanent_error_is_not_retried(
    session: Session, factory: sessionmaker[Session], settings: Settings, planned: Invoice
) -> None:
    sender = MemorySender(fail_times=1, permanent=True)
    assert worker(factory, sender, settings, lambda: NOW).run_once().dead == 1
    assert message(session).attempts == 1


def test_paid_before_send_is_cancelled(
    session: Session, factory: sessionmaker[Session], settings: Settings, planned: Invoice
) -> None:
    planned.paid_cents = planned.amount_cents
    planned.refresh_status()
    session.commit()
    sender = MemorySender()

    stats = worker(factory, sender, settings, lambda: NOW).run_once()

    assert (stats.cancelled, sender.sent) == (1, [])
    stored = message(session)
    assert (stored.status, stored.last_error) == ("cancelled", "invoice_paid")
    assert event_status(session) == "cancelled"


def test_pause_requested_after_planning_cancels(
    session: Session, factory: sessionmaker[Session], settings: Settings, planned: Invoice
) -> None:
    planned.client.dunning_paused_until = date(2026, 12, 10)
    session.commit()

    assert worker(factory, MemorySender(), settings, lambda: NOW).run_once().cancelled == 1


def test_worker_waits_for_sending_hours(
    session: Session, factory: sessionmaker[Session], settings: Settings, planned: Invoice
) -> None:
    night = NOW.replace(hour=20)
    add_statement(session, night - timedelta(hours=1))
    session.commit()
    sender = MemorySender()

    stats = worker(factory, sender, settings, lambda: night).run_once()

    stored = message(session)
    assert (stats.postponed, sender.sent) == (1, [])
    assert (stored.status, stored.attempts, stored.last_error) == (
        "pending",
        0,
        "outside_sending_hours",
    )
    assert as_utc(stored.next_attempt_at) == datetime(2026, 12, 3, 7, 0, tzinfo=NOW.tzinfo)


def test_stale_statement_postpones(
    session: Session, factory: sessionmaker[Session], settings: Settings, planned: Invoice
) -> None:
    later = NOW + timedelta(hours=30)

    stats = worker(factory, MemorySender(), settings, lambda: later).run_once()

    assert stats.postponed == 1
    assert as_utc(message(session).next_attempt_at) == later + timedelta(hours=1)


def test_claim_is_exclusive(
    session: Session, factory: sessionmaker[Session], settings: Settings, planned: Invoice
) -> None:
    first = worker(factory, MemorySender(), settings, lambda: NOW)
    second = worker(factory, MemorySender(), settings, lambda: NOW)
    message_id = message(session).id

    with factory() as a, factory() as b:
        assert first.claim(a, message_id) is True
        assert second.claim(b, message_id) is False


def test_stale_lock_is_recovered(
    session: Session, factory: sessionmaker[Session], settings: Settings, planned: Invoice
) -> None:
    stuck = message(session)
    stuck.status, stuck.locked_at, stuck.attempts = "sending", NOW - timedelta(hours=2), 1
    session.commit()
    sender = MemorySender()

    stats = worker(factory, sender, settings, lambda: NOW).run_once()

    assert stats.sent == 1
    assert message(session).attempts == 2


class BrokenSender:
    def send(self, *, to: str, subject: str, body: str, idempotency_key: str) -> None:
        raise ValueError("bug in a template")


def test_crashing_sender_does_not_leave_the_letter_stuck(
    session: Session, factory: sessionmaker[Session], settings: Settings, planned: Invoice
) -> None:
    stats = OutboxWorker(factory, BrokenSender(), settings, clock=lambda: NOW).run_once()

    stored = message(session)
    assert (stats.dead, stored.status) == (1, "dead")
    assert stored.last_error == "ValueError: bug in a template"


class FakeSMTP:
    instances: ClassVar[list[FakeSMTP]] = []

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.tls_context: ssl.SSLContext | None = None
        self.sent: list[EmailMessage] = []
        FakeSMTP.instances.append(self)

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def starttls(self, *, context: ssl.SSLContext) -> None:
        self.tls_context = context

    def login(self, user: str, password: str) -> None:
        pass

    def send_message(self, message: EmailMessage) -> None:
        self.sent.append(message)


def test_smtp_verifies_the_server_certificate(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    FakeSMTP.instances.clear()
    sender = SmtpSender(settings.model_copy(update={"smtp_user": "u"}))

    sender.send(to="buh@romashka.ua", subject="s", body="b", idempotency_key="dunning:1:1")

    [smtp] = FakeSMTP.instances
    assert smtp.tls_context is not None
    assert smtp.tls_context.verify_mode is ssl.CERT_REQUIRED
    assert smtp.tls_context.check_hostname is True
    assert smtp.sent[0]["Message-ID"] == "<dunning.1.1@example.com>"


@pytest.mark.parametrize("recipient", ["a@b.ua, evil@x.io", "Boss <boss@x.io>", "nobody"])
def test_smtp_refuses_suspicious_recipients(settings: Settings, recipient: str) -> None:
    with pytest.raises(SendError) as info:
        SmtpSender(settings).send(to=recipient, subject="s", body="b", idempotency_key="k")
    assert info.value.transient is False


def test_payment_arriving_after_planning_postpones_the_letter(
    session: Session, factory: sessionmaker[Session], settings: Settings, planned: Invoice
) -> None:
    add_payment(session, planned.amount_cents, "рах. 1043", payer_name="Ромашка")
    MatchingEngine(session, settings).run()
    session.commit()
    sender = MemorySender()

    stats = worker(factory, sender, settings, lambda: NOW).run_once()

    assert (stats.postponed, sender.sent) == (1, [])
    assert message(session).last_error == "payment_under_review"
