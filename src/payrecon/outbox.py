from __future__ import annotations

import logging
import smtplib
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Protocol

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings
from .dunning import (
    local_today,
    next_window_start,
    review_holds,
    statement_is_fresh,
    unmatched_payments,
)
from .invoices import EMAIL
from .models import Client, DunningEvent, Invoice, InvoiceStatus, OutboxMessage, as_utc, utcnow

log = logging.getLogger(__name__)
POSTPONE = {
    "stale_statement",
    "unmatched_payments",
    "payment_under_review",
    "outside_sending_hours",
}
MAX_BACKOFF_S = 6 * 3600


class SendError(Exception):
    def __init__(self, message: str, *, transient: bool = True) -> None:
        super().__init__(message)
        self.transient = transient


class EmailSender(Protocol):
    def send(self, *, to: str, subject: str, body: str, idempotency_key: str) -> None: ...


class ConsoleSender:
    def send(self, *, to: str, subject: str, body: str, idempotency_key: str) -> None:
        log.info("email to=%s subject=%s key=%s", to, subject, idempotency_key)


@dataclass
class MemorySender:
    """For tests: keeps sent letters and fails a given number of times."""

    fail_times: int = 0
    permanent: bool = False
    sent: list[tuple[str, str]] = field(default_factory=list)

    def send(self, *, to: str, subject: str, body: str, idempotency_key: str) -> None:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise SendError("smtp unavailable", transient=not self.permanent)
        self.sent.append((to, idempotency_key))


class SmtpSender:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.tls = ssl.create_default_context()
        if settings.smtp_security == "none" and settings.smtp_user:
            log.warning("SMTP credentials will be sent without TLS")

    def _connect(self) -> smtplib.SMTP:
        host, port = self.settings.smtp_host, self.settings.smtp_port
        if self.settings.smtp_security == "ssl":
            return smtplib.SMTP_SSL(host, port, timeout=30, context=self.tls)
        smtp = smtplib.SMTP(host, port, timeout=30)
        if self.settings.smtp_security == "starttls":
            smtp.starttls(context=self.tls)
        return smtp

    def send(self, *, to: str, subject: str, body: str, idempotency_key: str) -> None:
        if not EMAIL.fullmatch(to):
            raise SendError(f"invalid recipient {to!r}", transient=False)
        message = EmailMessage()
        message["From"] = self.settings.smtp_from
        message["To"] = to
        message["Subject"] = subject
        domain = self.settings.smtp_from.split("@")[-1]
        message["Message-ID"] = f"<{idempotency_key.replace(':', '.')}@{domain}>"
        message.set_content(body)
        try:
            with self._connect() as smtp:
                if self.settings.smtp_user and self.settings.smtp_password:
                    smtp.login(
                        self.settings.smtp_user, self.settings.smtp_password.get_secret_value()
                    )
                smtp.send_message(message)
        except smtplib.SMTPRecipientsRefused as exc:
            raise SendError(f"recipient refused: {exc}", transient=False) from exc
        except smtplib.SMTPAuthenticationError as exc:
            raise SendError(f"authentication failed: {exc.smtp_code}") from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise SendError(str(exc)) from exc


@dataclass
class WorkerStats:
    sent: int = 0
    cancelled: int = 0
    retried: int = 0
    dead: int = 0
    postponed: int = 0
    skipped: int = 0


class OutboxWorker:
    def __init__(
        self,
        factory: sessionmaker[Session],
        sender: EmailSender,
        settings: Settings,
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.factory = factory
        self.sender = sender
        self.settings = settings
        self.clock = clock
        self.stats = WorkerStats()

    def run_once(self, batch: int = 50, *, stop: Callable[[], bool] = lambda: False) -> WorkerStats:
        """One pass over due letters; ``stop`` is checked between letters."""
        self.stats = WorkerStats()
        now = self.clock()
        with self.factory() as session:
            stale = now - timedelta(seconds=self.settings.outbox_lock_timeout_s)
            session.execute(
                update(OutboxMessage)
                .where(OutboxMessage.status == "sending", OutboxMessage.locked_at < stale)
                .values(status="pending", locked_at=None)
            )
            session.commit()
            ids = session.scalars(
                select(OutboxMessage.id)
                .where(OutboxMessage.status == "pending", OutboxMessage.next_attempt_at <= now)
                .order_by(OutboxMessage.id)
                .limit(batch)
            ).all()
        for message_id in ids:
            if stop():
                break
            self.process(message_id)
        return self.stats

    def claim(self, session: Session, message_id: int) -> bool:
        result = session.execute(
            update(OutboxMessage)
            .where(OutboxMessage.id == message_id, OutboxMessage.status == "pending")
            .values(
                status="sending",
                locked_at=self.clock(),
                attempts=OutboxMessage.attempts + 1,
            )
            .execution_options(synchronize_session=False)
        )
        session.commit()
        return bool(result.rowcount == 1)  # type: ignore[attr-defined]

    def _recheck(self, session: Session, message: OutboxMessage) -> tuple[str, datetime] | None:
        """Why a reminder must not go out now, and when to try again; None if it may.

        Things change after planning: the invoice gets paid, the client asks for a pause,
        the worker starts at night, or no statement has been loaded for too long.
        """
        if message.kind != "dunning" or message.invoice_id is None:
            return None
        now = as_utc(self.clock())
        invoice = session.get(Invoice, message.invoice_id)
        if invoice is None or invoice.status in (InvoiceStatus.PAID, InvoiceStatus.CANCELLED):
            return "invoice_paid", now
        client = session.get(Client, invoice.client_id)
        today = local_today(self.settings, now)
        if client and client.dunning_paused_until and client.dunning_paused_until >= today:
            return "client_paused", now
        if not statement_is_fresh(session, self.settings, now):
            return "stale_statement", now + timedelta(hours=1)
        if unmatched_payments(session):
            return "unmatched_payments", now + timedelta(minutes=30)
        if review_holds(session).holds(invoice):
            return "payment_under_review", now + timedelta(hours=1)
        window = next_window_start(self.settings, now)
        if window > now:
            return "outside_sending_hours", window
        return None

    def _set_event_status(self, session: Session, message: OutboxMessage, status: str) -> None:
        event = session.scalar(select(DunningEvent).where(DunningEvent.outbox_id == message.id))
        if event is not None:
            event.status = status

    def process(self, message_id: int) -> None:
        with self.factory() as session:
            if not self.claim(session, message_id):
                self.stats.skipped += 1
                return
            message = session.get(OutboxMessage, message_id)
            if message is None:
                return
            now = self.clock()
            check = self._recheck(session, message)
            reason = check[0] if check else None
            if check and reason in POSTPONE:
                message.status = "pending"
                message.attempts -= 1
                message.next_attempt_at = check[1]
                message.last_error = reason
                message.locked_at = None
                session.commit()
                self.stats.postponed += 1
                return
            if reason is not None:
                message.status = "cancelled"
                message.last_error = reason
                message.locked_at = None
                self._set_event_status(session, message, "cancelled")
                session.commit()
                self.stats.cancelled += 1
                return
            try:
                self.sender.send(
                    to=message.recipient,
                    subject=message.subject,
                    body=message.body,
                    idempotency_key=message.idem_key,
                )
            except Exception as exc:
                transient = isinstance(exc, SendError) and exc.transient
                if not isinstance(exc, SendError):
                    log.exception("sender crashed on outbox message %s", message.id)
                message.last_error = f"{type(exc).__name__}: {exc}"[:2000]
                message.locked_at = None
                if not transient or message.attempts >= self.settings.outbox_max_attempts:
                    message.status = "dead"
                    self._set_event_status(session, message, "failed")
                    self.stats.dead += 1
                else:
                    message.status = "pending"
                    delay = self.settings.outbox_backoff_s * 2 ** (message.attempts - 1)
                    message.next_attempt_at = now + timedelta(seconds=min(delay, MAX_BACKOFF_S))
                    self.stats.retried += 1
                session.commit()
                return
            message.status = "sent"
            message.sent_at = now
            message.locked_at = None
            self._set_event_status(session, message, "sent")
            session.commit()
            self.stats.sent += 1


def cancel_letter(session: Session, message_id: int) -> bool:
    """Cancel a letter that has not been picked up yet; False if it is already being sent,
    sent or finished."""
    result = session.execute(
        update(OutboxMessage)
        .where(OutboxMessage.id == message_id, OutboxMessage.status == "pending")
        .values(status="cancelled", last_error="cancelled by a person")
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:  # type: ignore[attr-defined]
        return False
    event = session.scalar(select(DunningEvent).where(DunningEvent.outbox_id == message_id))
    if event is not None:
        event.status = "cancelled"
        event.reason = "cancelled_by_user"
    return True
