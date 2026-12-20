from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Annotated, Any
from urllib.parse import quote_plus

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload, sessionmaker

from . import __version__, pages
from .auth import FailureLimiter, Verifier, is_hashed
from .config import Settings, get_settings
from .db import make_engine, make_session_factory
from .dunning import local_today
from .ledger import Ledger, LedgerConflict
from .matching.allocation import Line
from .matching.invoice_numbers import norm
from .models import BankTransaction, Client, Decision, Invoice, TxStatus, utcnow
from .reporting import build_report, operational_warnings
from .web import SECURITY_HEADERS, Guarded, SessionDep, UserDep, templates

log = logging.getLogger(__name__)


class LineIn(BaseModel):
    invoice_id: int | None = Field(default=None, description="null — аванс клієнта")
    amount_cents: int = Field(gt=0)


class ResolveIn(BaseModel):
    lines: list[LineIn] = Field(min_length=1, max_length=50)
    client_id: int | None = None
    remember_payer: bool = False


class IgnoreIn(BaseModel):
    reason: str = Field(default="Не оплата рахунку", min_length=1, max_length=300)


class PauseIn(BaseModel):
    until: date | None = Field(description="До якої дати не нагадувати; null — зняти паузу")


def _invoice_brief(invoice: Invoice) -> dict[str, Any]:
    return {
        "id": invoice.id,
        "number": invoice.number,
        "client_id": invoice.client_id,
        "due_at": invoice.due_at.isoformat(),
        "amount_cents": invoice.amount_cents,
        "residual_cents": invoice.residual_cents,
        "status": str(invoice.status),
    }


def _decision_out(decision: Decision) -> dict[str, Any]:
    return {
        "id": decision.id,
        "step": decision.step,
        "rule": decision.rule,
        "score": decision.score,
        "reason": decision.reason,
        "mode": str(decision.mode),
        "outcome": str(decision.outcome),
        "lines": decision.proposal,
        "suggestions": decision.suggestions,
        "client_id": decision.client_id,
        "agreed": decision.agreed,
        "actor": decision.actor,
        "created_at": decision.created_at.isoformat() if decision.created_at else None,
    }


def _tx_out(tx: BankTransaction, invoices: dict[int, Invoice]) -> dict[str, Any]:
    system = Ledger.system_decision(tx)
    related = []
    if system:
        ids = [line["invoice_id"] for line in system.proposal if line.get("invoice_id")]
        related = [invoices[i] for i in [*ids, *system.suggestions] if i in invoices]
    return {
        "id": tx.id,
        "booked_at": tx.booked_at.isoformat(),
        "amount_cents": tx.amount_cents,
        "currency": tx.currency,
        "payer_name": tx.payer_name,
        "payer_tax_code": tx.payer_tax_code,
        "payer_iban": tx.payer_iban,
        "purpose": tx.purpose,
        "bank_ref": tx.bank_ref,
        "status": str(tx.status),
        "client_id": tx.client_id,
        "decision": _decision_out(system) if system else None,
        "invoices": [_invoice_brief(inv) for inv in dict.fromkeys(related)],
    }


def _load_invoices(session: Session, txs: list[BankTransaction]) -> dict[int, Invoice]:
    ids: set[int] = set()
    for tx in txs:
        system = Ledger.system_decision(tx)
        if system:
            ids.update(line["invoice_id"] for line in system.proposal if line.get("invoice_id"))
            ids.update(system.suggestions)
    if not ids:
        return {}
    return {inv.id: inv for inv in session.scalars(select(Invoice).where(Invoice.id.in_(ids)))}


def _queue(
    session: Session, status: TxStatus | None, limit: int, offset: int
) -> tuple[list[BankTransaction], int]:
    statuses = [status] if status else [TxStatus.PROPOSED, TxStatus.QUEUED]
    where = BankTransaction.status.in_(statuses)
    total = session.scalar(select(func.count()).select_from(BankTransaction).where(where)) or 0
    txs = session.scalars(
        select(BankTransaction)
        .where(where)
        .order_by(BankTransaction.booked_at, BankTransaction.id)
        .limit(limit)
        .offset(offset)
        .options(selectinload(BankTransaction.decisions))
    ).all()
    return list(txs), total


def _get_tx(session: Session, tx_id: int) -> BankTransaction:
    tx = session.get(BankTransaction, tx_id)
    if tx is None:
        raise HTTPException(status_code=404, detail="платіж не знайдено")
    return tx


def _run(session: Session, action: Any) -> Any:
    try:
        result = action()
        session.commit()
        return result
    except LedgerConflict as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _assign_lines(session: Session, tx: BankTransaction, invoice: Invoice) -> list[Line]:
    """The whole payment onto the chosen invoice; anything above its residual is an advance."""
    part = min(tx.amount_cents, invoice.residual_cents)
    if part <= 0:
        raise HTTPException(status_code=409, detail=f"рахунок {invoice.number} уже оплачено")
    lines = [Line(invoice.id, part)]
    if tx.amount_cents > part:
        lines.append(Line(None, tx.amount_cents - part))
    return lines


def create_app(
    settings: Settings | None = None,
    session_factory: sessionmaker[Session] | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    if session_factory is None:
        session_factory = make_session_factory(make_engine(settings.database_url))
    if not settings.users:
        log.warning("PAYRECON_USERS is empty: authentication is disabled")
    for name, secret in settings.users.items():
        if not is_hashed(secret.get_secret_value()):
            log.warning("password of %s is stored in plain text; use payrecon hash-password", name)

    app = FastAPI(title="payrecon", version=__version__)
    app.state.settings = settings
    app.state.session_factory = session_factory
    app.state.verifier = Verifier()
    app.state.limiter = FailureLimiter()

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    app.include_router(pages.router)

    @app.get("/health", response_model=None)
    def health(session: SessionDep) -> dict[str, str] | JSONResponse:
        try:
            session.execute(select(1))
        except SQLAlchemyError:
            return JSONResponse({"status": "database unavailable"}, status_code=503)
        return {"status": "ok", "version": __version__}

    @app.get("/api/queue")
    def api_queue(
        session: SessionDep,
        _user: UserDep,
        status: Annotated[TxStatus | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> dict[str, Any]:
        txs, total = _queue(session, status, limit, offset)
        invoices = _load_invoices(session, txs)
        return {"total": total, "items": [_tx_out(tx, invoices) for tx in txs]}

    @app.get("/api/transactions/{tx_id}")
    def api_transaction(tx_id: int, session: SessionDep, _user: UserDep) -> dict[str, Any]:
        tx = _get_tx(session, tx_id)
        result = _tx_out(tx, _load_invoices(session, [tx]))
        result["decisions"] = [_decision_out(d) for d in tx.decisions]
        result["allocations"] = [
            {
                "id": a.id,
                "invoice_id": a.invoice_id,
                "client_id": a.client_id,
                "amount_cents": a.amount_cents,
                "kind": a.kind,
                "reverted_at": a.reverted_at.isoformat() if a.reverted_at else None,
                "reverted_by": a.reverted_by,
            }
            for a in tx.allocations
        ]
        return result

    @app.post("/api/transactions/{tx_id}/confirm", dependencies=Guarded)
    def api_confirm(tx_id: int, session: SessionDep, user: UserDep) -> dict[str, Any]:
        decision = _run(session, lambda: Ledger(session).confirm(tx_id, actor=user))
        return _decision_out(decision)

    @app.post("/api/transactions/{tx_id}/resolve", dependencies=Guarded)
    def api_resolve(
        tx_id: int, body: ResolveIn, session: SessionDep, user: UserDep
    ) -> dict[str, Any]:
        lines = [Line(line.invoice_id, line.amount_cents) for line in body.lines]
        decision = _run(
            session,
            lambda: Ledger(session).resolve(
                tx_id,
                lines,
                actor=user,
                client_id=body.client_id,
                remember_payer=body.remember_payer,
            ),
        )
        return _decision_out(decision)

    @app.post("/api/transactions/{tx_id}/ignore", dependencies=Guarded)
    def api_ignore(
        tx_id: int, session: SessionDep, user: UserDep, body: IgnoreIn | None = None
    ) -> dict[str, Any]:
        reason = (body or IgnoreIn()).reason
        decision = _run(session, lambda: Ledger(session).ignore(tx_id, actor=user, reason=reason))
        return _decision_out(decision)

    @app.post("/api/transactions/{tx_id}/revert", dependencies=Guarded)
    def api_revert(tx_id: int, session: SessionDep, user: UserDep) -> dict[str, int]:
        count = _run(session, lambda: Ledger(session).revert(tx_id, actor=user))
        return {"reverted_allocations": count}

    @app.post("/api/clients/{client_id}/pause", dependencies=Guarded)
    def api_pause(
        client_id: int, body: PauseIn, session: SessionDep, user: UserDep
    ) -> dict[str, Any]:
        client = session.get(Client, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail="клієнта не знайдено")
        client.dunning_paused_until = body.until
        session.commit()
        log.info("dunning pause for client %s set to %s by %s", client_id, body.until, user)
        return {"client_id": client_id, "dunning_paused_until": body.until}

    @app.get("/api/report")
    def api_report(session: SessionDep, _user: UserDep) -> dict[str, Any]:
        return build_report(session, settings, local_today(settings, utcnow()))

    @app.get("/", response_class=HTMLResponse)
    def queue_page(
        request: Request,
        session: SessionDep,
        user: UserDep,
        status: Annotated[TxStatus | None, Query()] = None,
        page: Annotated[int, Query(ge=1)] = 1,
    ) -> HTMLResponse:
        size = 50
        txs, total = _queue(session, status, size, (page - 1) * size)
        invoices = _load_invoices(session, txs)
        items = [_tx_out(tx, invoices) for tx in txs]
        return templates.TemplateResponse(
            request,
            "queue.html",
            {
                "items": items,
                "total": total,
                "page": page,
                "pages": max(1, -(-total // size)),
                "status": status.value if status else "",
                "user": user,
                "error": request.query_params.get("error"),
                "warnings": operational_warnings(session, settings, utcnow()),
            },
        )

    @app.get("/report", response_class=HTMLResponse)
    def report_page(request: Request, session: SessionDep, user: UserDep) -> HTMLResponse:
        report = build_report(session, settings, local_today(settings, utcnow()))
        return templates.TemplateResponse(request, "report.html", {"r": report, "user": user})

    def _back(error: str | None = None) -> RedirectResponse:
        url = "/" if error is None else f"/?error={quote_plus(error)}"
        return RedirectResponse(url, status_code=303)

    def _ui(session: Session, action: Any) -> RedirectResponse:
        try:
            action()
            session.commit()
        except LedgerConflict as exc:
            session.rollback()
            return _back(str(exc))
        return _back()

    @app.post("/ui/transactions/{tx_id}/confirm", dependencies=Guarded)
    def ui_confirm(tx_id: int, session: SessionDep, user: UserDep) -> RedirectResponse:
        return _ui(session, lambda: Ledger(session).confirm(tx_id, actor=user))

    @app.post("/ui/transactions/{tx_id}/assign", dependencies=Guarded)
    def ui_assign(
        tx_id: int,
        session: SessionDep,
        user: UserDep,
        invoice_id: Annotated[int | None, Form()] = None,
        invoice_number: Annotated[str, Form(max_length=50)] = "",
        remember_payer: Annotated[bool, Form()] = False,
    ) -> RedirectResponse:
        tx = _get_tx(session, tx_id)
        invoice = None
        if invoice_number.strip():
            invoice = session.scalar(
                select(Invoice).where(Invoice.number_norm == norm(invoice_number))
            )
        elif invoice_id is not None:
            invoice = session.get(Invoice, invoice_id)
        if invoice is None:
            return _back("invoice not found")
        try:
            lines = _assign_lines(session, tx, invoice)
        except HTTPException as exc:
            return _back(str(exc.detail))
        return _ui(
            session,
            lambda: Ledger(session).resolve(
                tx_id, lines, actor=user, remember_payer=remember_payer
            ),
        )

    @app.post("/ui/transactions/{tx_id}/ignore", dependencies=Guarded)
    def ui_ignore(
        tx_id: int,
        session: SessionDep,
        user: UserDep,
        reason: Annotated[str, Form(min_length=1, max_length=300)] = "Не оплата рахунку",
    ) -> RedirectResponse:
        return _ui(session, lambda: Ledger(session).ignore(tx_id, actor=user, reason=reason))

    return app
