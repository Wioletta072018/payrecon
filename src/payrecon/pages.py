from __future__ import annotations

import logging
from datetime import date
from typing import Annotated, Any
from urllib.parse import quote_plus

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .config import Settings
from .exports import ExportFormat, allocation_rows, render_csv
from .importers import STATEMENT_FORMATS, detect_format, import_transactions, parse_statement
from .invoices import EMAIL, parse_invoices_csv, upsert_invoices
from .matching.engine import MatchingEngine
from .matching.names import normalize_name
from .models import Client, Invoice, InvoiceStatus, OutboxMessage, utcnow
from .outbox import cancel_letter
from .reporting import operational_warnings
from .web import Guarded, SessionDep, UserDep, templates

log = logging.getLogger(__name__)
router = APIRouter()

FORMAT_LABELS = {
    "auto": "Визначити автоматично (iBank 2 UA, camt.053, CSV)",
    "ibank2ua": "iBank 2 UA: «Звіт Виписки» у CSV",
    "camt053": "ISO 20022 camt.053 (XML)",
    "generic": "CSV: date, amount, currency, payer_name, …",
}
LETTER_STATUSES = ("pending", "sending", "sent", "cancelled", "dead")
PAGE_SIZE = 50


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _read_upload(upload: UploadFile, limit: int) -> bytes:
    data = upload.file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(status_code=413, detail=f"файл більший за {limit // (1024 * 1024)} МБ")
    if not data.strip():
        raise ValueError("файл порожній")
    return data


def import_statement(
    session: Session, settings: Settings, data: bytes, file_name: str, fmt: str
) -> dict[str, Any]:
    """Import a statement and match its payments right away, as the scheduler would."""
    detected = detect_format(data) if fmt == "auto" else fmt
    txs = parse_statement(data, detected)
    result = import_transactions(
        session, txs, source=detected, file_name=file_name, file_bytes=data
    )
    session.commit()
    summary: dict[str, Any] = {
        "format": detected,
        "total": result.total,
        "new": result.new,
        "duplicates": result.duplicates,
        "skipped_outgoing": result.skipped_outgoing,
        "matched": None,
    }
    try:
        stats = MatchingEngine(session, settings).run()
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        log.exception("matching after upload failed; the scheduler will retry")
        return summary
    summary["matched"] = {
        "posted": stats.posted,
        "proposed": stats.proposed,
        "queued": stats.queued,
    }
    return summary


def _check_format(fmt: str) -> None:
    if fmt not in STATEMENT_FORMATS:
        raise ValueError(f"невідомий формат {fmt!r}")


def _upload_page(
    request: Request, session: Session, user: str, status_code: int = 200, **extra: Any
) -> HTMLResponse:
    settings = _settings(request)
    context = {
        "user": user,
        "formats": FORMAT_LABELS,
        "limit_mb": settings.upload_max_bytes // (1024 * 1024),
        "warnings": operational_warnings(session, settings, utcnow()),
        **extra,
    }
    return templates.TemplateResponse(request, "upload.html", context, status_code=status_code)


@router.get("/upload", response_class=HTMLResponse)
def upload_page(request: Request, session: SessionDep, user: UserDep) -> HTMLResponse:
    return _upload_page(request, session, user)


@router.post("/ui/upload/statement", response_class=HTMLResponse, dependencies=Guarded)
def ui_upload_statement(
    request: Request,
    session: SessionDep,
    user: UserDep,
    file: Annotated[UploadFile, File()],
    fmt: Annotated[str, Form(alias="format")] = "auto",
) -> HTMLResponse:
    settings = _settings(request)
    name = file.filename or "statement"
    try:
        _check_format(fmt)
        data = _read_upload(file, settings.upload_max_bytes)
        summary = import_statement(session, settings, data, name, fmt)
    except ValueError as exc:
        session.rollback()
        return _upload_page(request, session, user, 400, error=f"{name}: {exc}")
    except HTTPException as exc:
        return _upload_page(request, session, user, exc.status_code, error=f"{name}: {exc.detail}")
    log.info("statement %s uploaded by %s: %s", name, user, summary)
    return _upload_page(request, session, user, statement=summary, file_name=name)


@router.post("/ui/upload/invoices", response_class=HTMLResponse, dependencies=Guarded)
def ui_upload_invoices(
    request: Request, session: SessionDep, user: UserDep, file: Annotated[UploadFile, File()]
) -> HTMLResponse:
    settings = _settings(request)
    name = file.filename or "invoices.csv"
    try:
        result = upsert_invoices(
            session, parse_invoices_csv(_read_upload(file, settings.upload_max_bytes))
        )
        session.commit()
    except ValueError as exc:
        session.rollback()
        return _upload_page(request, session, user, 400, error=f"{name}: {exc}")
    except HTTPException as exc:
        return _upload_page(request, session, user, exc.status_code, error=f"{name}: {exc.detail}")
    log.info("invoices %s uploaded by %s: %s", name, user, result)
    return _upload_page(request, session, user, invoices=result, file_name=name)


@router.post("/api/statements", dependencies=Guarded)
def api_upload_statement(
    request: Request,
    session: SessionDep,
    user: UserDep,
    file: Annotated[UploadFile, File()],
    fmt: Annotated[str, Form(alias="format")] = "auto",
) -> dict[str, Any]:
    settings = _settings(request)
    try:
        _check_format(fmt)
        data = _read_upload(file, settings.upload_max_bytes)
        summary = import_statement(session, settings, data, file.filename or "statement", fmt)
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    log.info("statement %s uploaded by %s: %s", file.filename, user, summary)
    return summary


@router.post("/api/invoices", dependencies=Guarded)
def api_upload_invoices(
    request: Request, session: SessionDep, user: UserDep, file: Annotated[UploadFile, File()]
) -> dict[str, int]:
    settings = _settings(request)
    try:
        result = upsert_invoices(
            session, parse_invoices_csv(_read_upload(file, settings.upload_max_bytes))
        )
        session.commit()
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    log.info("invoices %s uploaded by %s: %s", file.filename, user, result)
    return {
        "clients_new": result.clients_new,
        "invoices_new": result.invoices_new,
        "invoices_existing": result.invoices_existing,
    }


@router.get("/export/allocations.csv")
def export_allocations(
    request: Request,
    session: SessionDep,
    _user: UserDep,
    date_from: Annotated[date | None, Query()] = None,
    date_to: Annotated[date | None, Query()] = None,
    fmt: Annotated[ExportFormat, Query(alias="format")] = "excel",
) -> Response:
    rows = allocation_rows(session, date_from, date_to, timezone=_settings(request).timezone)
    period = f"{date_from or 'start'}_{date_to or 'today'}"
    return Response(
        render_csv(rows, fmt),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="payrecon-{period}.csv"'},
    )


@router.get("/letters", response_class=HTMLResponse)
def letters_page(
    request: Request,
    session: SessionDep,
    user: UserDep,
    status: Annotated[str | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
) -> HTMLResponse:
    query = select(OutboxMessage, Invoice.number).outerjoin(
        Invoice, Invoice.id == OutboxMessage.invoice_id
    )
    count = select(func.count()).select_from(OutboxMessage)
    if status in LETTER_STATUSES:
        query = query.where(OutboxMessage.status == status)
        count = count.where(OutboxMessage.status == status)
    total = session.scalar(count) or 0
    rows = session.execute(
        query.order_by(OutboxMessage.id.desc()).limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)
    ).all()
    by_status = {
        status_: count
        for status_, count in session.execute(
            select(OutboxMessage.status, func.count()).group_by(OutboxMessage.status)
        )
    }
    return templates.TemplateResponse(
        request,
        "letters.html",
        {
            "user": user,
            "letters": rows,
            "status": status if status in LETTER_STATUSES else "",
            "statuses": LETTER_STATUSES,
            "by_status": by_status,
            "page": page,
            "pages": max(1, -(-total // PAGE_SIZE)),
            "error": request.query_params.get("error"),
            "warnings": operational_warnings(session, _settings(request), utcnow()),
        },
    )


@router.post("/ui/letters/{message_id}/cancel", dependencies=Guarded)
def ui_cancel_letter(message_id: int, session: SessionDep, user: UserDep) -> RedirectResponse:
    if not cancel_letter(session, message_id):
        session.rollback()
        error = quote_plus("лист уже надсилається або оброблений")
        return RedirectResponse(f"/letters?error={error}", status_code=303)
    session.commit()
    log.info("letter %s cancelled by %s", message_id, user)
    return RedirectResponse("/letters", status_code=303)


@router.get("/clients", response_class=HTMLResponse)
def clients_page(
    request: Request,
    session: SessionDep,
    user: UserDep,
    q: Annotated[str, Query(max_length=100)] = "",
    page: Annotated[int, Query(ge=1)] = 1,
) -> HTMLResponse:
    query = select(Client)
    count = select(func.count()).select_from(Client)
    if q.strip():
        condition = Client.name_norm.contains(normalize_name(q), autoescape=True) | (
            Client.tax_code.contains(q.strip(), autoescape=True)
        )
        query, count = query.where(condition), count.where(condition)
    total = session.scalar(count) or 0
    clients = session.scalars(
        query.order_by(Client.name).limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)
    ).all()
    debts: dict[int, list[tuple[int, str]]] = {}
    if clients:
        for client_id, currency, cents in session.execute(
            select(
                Invoice.client_id,
                Invoice.currency,
                func.sum(Invoice.amount_cents - Invoice.paid_cents),
            )
            .where(
                Invoice.client_id.in_([c.id for c in clients]),
                Invoice.status.in_([InvoiceStatus.OPEN, InvoiceStatus.PARTIALLY_PAID]),
            )
            .group_by(Invoice.client_id, Invoice.currency)
        ):
            debts.setdefault(client_id, []).append((int(cents), currency))
    return templates.TemplateResponse(
        request,
        "clients.html",
        {
            "user": user,
            "clients": clients,
            "debts": debts,
            "q": q,
            "page": page,
            "pages": max(1, -(-total // PAGE_SIZE)),
            "error": request.query_params.get("error"),
        },
    )


def _back_to_clients(q: str, error: str | None = None) -> RedirectResponse:
    params = [f"q={quote_plus(q)}"] if q else []
    if error:
        params.append(f"error={quote_plus(error)}")
    return RedirectResponse("/clients" + ("?" + "&".join(params) if params else ""), 303)


@router.post("/ui/clients/{client_id}/pause", dependencies=Guarded)
def ui_pause_client(
    client_id: int,
    session: SessionDep,
    user: UserDep,
    until: Annotated[str, Form(max_length=10)] = "",
    q: Annotated[str, Form(max_length=100)] = "",
) -> RedirectResponse:
    client = session.get(Client, client_id)
    if client is None:
        return _back_to_clients(q, "клієнта не знайдено")
    try:
        client.dunning_paused_until = date.fromisoformat(until) if until else None
    except ValueError:
        return _back_to_clients(q, "дата має бути у вигляді 2026-12-31")
    session.commit()
    log.info("dunning pause for client %s set to %s by %s", client_id, until or None, user)
    return _back_to_clients(q)


@router.post("/ui/clients/{client_id}/emails", dependencies=Guarded)
def ui_client_emails(
    client_id: int,
    session: SessionDep,
    user: UserDep,
    emails: Annotated[str, Form(max_length=1000)] = "",
    q: Annotated[str, Form(max_length=100)] = "",
) -> RedirectResponse:
    client = session.get(Client, client_id)
    if client is None:
        return _back_to_clients(q, "клієнта не знайдено")
    parts = [e.strip() for e in emails.replace(",", ";").split(";") if e.strip()]
    bad = [e for e in parts if not EMAIL.fullmatch(e)]
    if bad:
        return _back_to_clients(q, f"це не адреса e-mail: {bad[0]}")
    client.emails = parts
    session.commit()
    log.info("emails of client %s changed by %s", client_id, user)
    return _back_to_clients(q)
