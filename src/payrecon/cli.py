from __future__ import annotations

import json
import logging
import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import Annotated

import typer
from sqlalchemy import make_url
from sqlalchemy.orm import Session, sessionmaker

from .auth import hash_password
from .config import STEPS, Settings, get_settings
from .db import (
    DatabaseNotReady,
    ensure_schema,
    explain,
    make_engine,
    make_session_factory,
    prepare_sqlite_folder,
    session_scope,
)
from .dunning import DEFAULT_LADDER, DunningPlanner, local_today, render
from .evaluation import dump_truth, evaluate_against_truth, load_truth, review_agreement
from .exports import allocation_rows, render_csv
from .importers import PRESETS, import_transactions, parse_camt053, parse_csv, to_csv
from .invoices import parse_invoices_csv, upsert_invoices
from .letters import load_letters
from .matching.engine import MatchingEngine
from .models import Base, Invoice, as_utc
from .outbox import ConsoleSender, EmailSender, OutboxWorker, SmtpSender
from .replay import replay as run_replay
from .reporting import build_report
from .synth import SynthConfig, generate

log = logging.getLogger(__name__)
app = typer.Typer(
    help="Автозвірка вхідних платежів із рахунками та нагадування боржникам.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)


def _settings() -> Settings:
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    return settings


@contextmanager
def _database(settings: Settings) -> Iterator[sessionmaker[Session]]:
    """The command's database: schema checked up front, connections closed at the end."""
    engine = make_engine(settings.database_url)
    try:
        try:
            ensure_schema(engine, "bank_transactions")
        except DatabaseNotReady as exc:
            typer.echo(explain(exc, "PAYRECON_DATABASE_URL", "payrecon init-db"), err=True)
            raise typer.Exit(1) from exc
        yield make_session_factory(engine)
    finally:
        engine.dispose()


@contextmanager
def _session(settings: Settings) -> Iterator[Session]:
    with _database(settings) as factory, session_scope(factory) as session:
        yield session


@app.command("init-db")
def init_db() -> None:
    """Створити таблиці для розробки (у продакшені — alembic upgrade head)."""
    settings = _settings()
    engine = make_engine(settings.database_url)
    try:
        prepare_sqlite_folder(engine)
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()
    typer.echo(f"ok: {make_url(settings.database_url).render_as_string(hide_password=True)}")


@app.command()
def synth(
    clients: int = 40,
    transactions: int = 600,
    seed: int = 42,
    out: Path = Path("statement.csv"),
    truth: Path = Path("truth.json"),
) -> None:
    """Створити синтетичних клієнтів і рахунки в базі, виписку CSV та еталонні відповіді."""
    settings = _settings()
    with _session(settings) as session:
        result = generate(
            session, SynthConfig(clients=clients, transactions=transactions, seed=seed)
        )
    out.write_text(to_csv(result.transactions), encoding="utf-8")
    dump_truth(result.truth, truth)
    typer.echo(f"виписка: {out} ({len(result.transactions)} рядків), еталон: {truth}")
    typer.echo("випадки: " + ", ".join(f"{k}={v}" for k, v in result.cases.most_common()))


@app.command("import-invoices")
def import_invoices(path: Path, encoding: str = "utf-8") -> None:
    """Завантажити клієнтів і рахунки з облікової системи (CSV). Повторне завантаження безпечне."""
    settings = _settings()
    rows = parse_invoices_csv(path.read_bytes(), encoding=encoding)
    with _session(settings) as session:
        result = upsert_invoices(session, rows)
    typer.echo(
        f"нових клієнтів: {result.clients_new}, нових рахунків: {result.invoices_new}, "
        f"уже були: {result.invoices_existing}"
    )


@app.command("import-csv")
def import_csv(
    path: Path,
    preset: Annotated[str, typer.Option(help=f"Формат: {', '.join(PRESETS)}")] = "generic",
) -> None:
    """Завантажити виписку CSV. Повторне завантаження того самого файлу нічого не задвоїть."""
    if preset not in PRESETS:
        raise typer.BadParameter(f"unknown preset {preset!r}; known: {', '.join(PRESETS)}")
    settings = _settings()
    data = path.read_bytes()
    txs = parse_csv(data, PRESETS[preset])
    with _session(settings) as session:
        result = import_transactions(
            session, txs, source="csv", file_name=path.name, file_bytes=data
        )
    typer.echo(
        f"рядків: {result.total}, нових: {result.new}, дублів: {result.duplicates}, "
        f"вихідних пропущено: {result.skipped_outgoing}"
    )


@app.command("import-camt")
def import_camt(path: Path) -> None:
    """Завантажити виписку ISO 20022 camt.053."""
    settings = _settings()
    data = path.read_bytes()
    txs = parse_camt053(data)
    with _session(settings) as session:
        result = import_transactions(
            session, txs, source="camt053", file_name=path.name, file_bytes=data
        )
    typer.echo(f"рядків: {result.total}, нових: {result.new}, дублів: {result.duplicates}")


@app.command()
def export(
    out: Annotated[Path, typer.Option(help="Куди записати CSV")] = Path("payrecon-export.csv"),
    date_from: Annotated[
        str | None, typer.Option("--from", help="Від дати платежу, 2026-11-01")
    ] = None,
    date_to: Annotated[str | None, typer.Option("--to", help="До дати платежу включно")] = None,
    fmt: Annotated[str, typer.Option("--format", help="excel або csv")] = "excel",
) -> None:
    """Вивантажити проведені платежі для облікової системи: рядок на кожне рознесення."""
    if fmt not in ("excel", "csv"):
        raise typer.BadParameter("format must be excel or csv")
    try:
        start = date.fromisoformat(date_from) if date_from else None
        end = date.fromisoformat(date_to) if date_to else None
    except ValueError as exc:
        raise typer.BadParameter(f"dates look like 2026-11-30: {exc}") from exc
    settings = _settings()
    with _session(settings) as session:
        rows = allocation_rows(session, start, end, timezone=settings.timezone)
    out.write_bytes(render_csv(rows, "excel" if fmt == "excel" else "csv"))
    typer.echo(f"{len(rows)} рядків → {out}")


@app.command("letters-preview")
def letters_preview() -> None:
    """Показати тексти листів на прикладі рахунку: перевірка свого файлу PAYRECON_LETTERS_FILE."""
    settings = _settings()
    letters = load_letters(settings.letters_file)
    sample = Invoice(number="1043", currency="UAH", amount_cents=1_250_000, paid_cents=250_000)
    today = date.today()
    for stage in DEFAULT_LADDER:
        sample.due_at = today - timedelta(days=stage.offset_days)
        subject, body = render(stage, sample, today, settings.company_name, letters)
        typer.echo(
            f"=== {stage.template} ({stage.offset_days:+d} дн.)\nТема: {subject}\n\n{body}\n"
        )


@app.command()
def match(
    auto_step: Annotated[
        list[str] | None,
        typer.Option(help=f"Крок, що проводить сам: {', '.join(STEPS)}. Можна повторювати."),
    ] = None,
    limit: int | None = None,
) -> None:
    """Зіставити нові платежі. Типово кроки з PAYRECON_AUTO_STEPS."""
    settings = _settings()
    unknown = set(auto_step or []) - set(STEPS)
    if unknown:
        raise typer.BadParameter(f"unknown steps: {', '.join(sorted(unknown))}")
    with _session(settings) as session:
        engine = MatchingEngine(session, settings, auto_steps=auto_step)
        stats = engine.run(limit)
    typer.echo(json.dumps(stats.as_dict(), ensure_ascii=False, indent=2))


@app.command()
def replay(truth: Path, actor: str = "simulator") -> None:
    """Тіньовий режим на еталоні: день за днем система пропонує, «бухгалтер» перевіряє.

    Бухгалтер знає правильні відповіді з truth.json: підтверджує правильні пропозиції,
    виправляє хибні й розбирає чергу. Наступний день зіставляється за виправленими даними,
    як у роботі.
    """
    settings = _settings()
    with _session(settings) as session:
        stats = run_replay(session, settings, load_truth(truth), actor=actor)
    typer.echo(json.dumps(stats.as_dict(), ensure_ascii=False))


@app.command()
def evaluate(truth: Path) -> None:
    """Точність і покриття зіставлення на розміченій виписці, за кроками каскаду."""
    settings = _settings()
    with _session(settings) as session:
        report = evaluate_against_truth(session, load_truth(truth))
        typer.echo(report.render())
        agreement = review_agreement(session)
        if agreement:
            typer.echo("\nЗгода бухгалтера з пропозиціями:")
            for step, stats in sorted(agreement.items()):
                typer.echo(f"  {step}: {stats.correct}/{stats.proposals}")


@app.command()
def report() -> None:
    """Зведення: черга, борг, листи й готовність кроків до автомату."""
    settings = _settings()
    with _session(settings) as session:
        data = build_report(session, settings, local_today(settings, datetime.now(UTC)))
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _parse_now(now: str | None) -> datetime | None:
    return as_utc(datetime.fromisoformat(now)) if now else None


@app.command("dunning-plan")
def dunning_plan(
    now: Annotated[
        str | None, typer.Option(help="Момент планування (ISO 8601), для демонстрації")
    ] = None,
) -> None:
    """Запланувати нагадування за неоплаченими рахунками (листи потраплять в outbox)."""
    settings = _settings()
    moment = _parse_now(now)

    def clock() -> datetime:
        return moment or datetime.now(UTC)

    with _session(settings) as session:
        stats = DunningPlanner(session, settings, clock=clock).run()
    typer.echo(
        f"заплановано: {stats.planned}, пропущено сходинок: {stats.skipped}"
        + (f", зупинено: {stats.stopped}" if stats.stopped else "")
    )


def _stop_event() -> threading.Event:
    """SIGTERM/SIGINT finish the current letter and stop: a letter killed between sending
    and committing would be sent again after the lock timeout."""
    stop = threading.Event()

    def handle(signum: int, _frame: FrameType | None) -> None:
        log.info("signal %s received, stopping after the current letter", signum)
        stop.set()

    signal.signal(signal.SIGTERM, handle)
    signal.signal(signal.SIGINT, handle)
    return stop


@app.command("outbox-run")
def outbox_run(
    sender: Annotated[str, typer.Option(help="console або smtp")] = "console",
    loop: Annotated[bool, typer.Option(help="Працювати постійно")] = False,
    interval: int = 30,
    batch: int = 50,
) -> None:
    """Надіслати листи з outbox: повтори із затримкою, скасування листів за оплаченими рахунками."""
    settings = _settings()
    if sender not in ("console", "smtp"):
        raise typer.BadParameter("sender must be console or smtp")
    transport: EmailSender = SmtpSender(settings) if sender == "smtp" else ConsoleSender()
    stop = _stop_event()
    with _database(settings) as factory:
        worker = OutboxWorker(factory, transport, settings)
        _drain_outbox(worker, stop, loop=loop, interval=interval, batch=batch)


def _drain_outbox(
    worker: OutboxWorker, stop: threading.Event, *, loop: bool, interval: int, batch: int
) -> None:
    failures = 0
    while not stop.is_set():
        try:
            stats = worker.run_once(batch, stop=stop.is_set)
        except Exception:
            if not loop:
                raise
            failures += 1
            log.exception("outbox pass failed (%d in a row)", failures)
            stop.wait(min(interval * 2**failures, 600))
            continue
        failures = 0
        typer.echo(
            f"надіслано: {stats.sent}, скасовано: {stats.cancelled}, повторів: {stats.retried}, "
            f"відкладено: {stats.postponed}, не доставлено: {stats.dead}"
        )
        if not loop:
            break
        stop.wait(interval)


@app.command("hash-password")
def hash_password_cmd() -> None:
    """Хеш пароля для PAYRECON_USERS (пароль запитується без відображення)."""
    password = typer.prompt("Пароль", hide_input=True, confirmation_prompt=True)
    if len(password) < 10:
        raise typer.BadParameter("пароль коротший за 10 символів")
    typer.echo(hash_password(password))


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Веб-інтерфейс і HTTP API."""
    import uvicorn

    from .api import create_app

    settings = _settings()
    with _database(settings) as factory:
        uvicorn.run(create_app(settings, factory), host=host, port=port, proxy_headers=True)


if __name__ == "__main__":
    app()
