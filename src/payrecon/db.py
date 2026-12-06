from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker


class DatabaseNotReady(RuntimeError):
    """The database cannot be reached or has no schema yet.

    ``reason`` is "folder" (the folder of a SQLite file does not exist), "missing" (the
    SQLite file does not exist), "unreachable" or "schema"; ``path`` is the SQLite file, if any.
    """

    def __init__(self, message: str, reason: str, path: Path | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.path = path


def make_engine(url: str, **kwargs: Any) -> Engine:
    sqlite = url.startswith("sqlite")
    if sqlite:
        kwargs.setdefault("connect_args", {"check_same_thread": False, "timeout": 30})
    elif url.startswith("postgresql"):
        kwargs.setdefault("connect_args", {"connect_timeout": 10})
    engine = create_engine(url, pool_pre_ping=True, **kwargs)
    if sqlite:
        _configure_sqlite(engine)
    return engine


def sqlite_file(engine: Engine) -> Path | None:
    """The absolute path of a file-based SQLite database; None for anything else.

    A relative path in the URL counts from the current folder, which is the usual reason a
    command "cannot open the database file" when started from another folder.
    """
    url = engine.url
    if url.get_backend_name() != "sqlite" or url.database in (None, "", ":memory:"):
        return None
    return Path(url.database).expanduser().resolve()


def ensure_schema(engine: Engine, table: str) -> None:
    """Fail early with a clear message instead of a stack trace from the first query.

    A missing SQLite file is reported, not created: connecting would leave an empty file
    behind, which later looks like a database that only lacks tables.
    """
    path = sqlite_file(engine)
    if path is not None and not path.parent.is_dir():
        raise DatabaseNotReady(
            f"folder {path.parent} of the SQLite file does not exist", "folder", path
        )
    if path is not None and not path.exists():
        raise DatabaseNotReady(f"SQLite file {path} does not exist", "missing", path)
    try:
        present = inspect(engine).has_table(table)
    except OperationalError as exc:
        raise DatabaseNotReady(str(exc.orig), "unreachable", path) from exc
    if not present:
        raise DatabaseNotReady("database has no tables yet", "schema", path)


def explain(exc: DatabaseNotReady, env_var: str, init_command: str) -> str:
    """What went wrong and what to run, for the command line."""
    if exc.reason in ("folder", "missing") and exc.path is not None:
        if exc.reason == "folder":
            problem = f"немає теки {exc.path.parent} для файлу бази {exc.path.name}"
        else:
            problem = f"немає файлу бази {exc.path}"
        return (
            f"помилка: {problem}.\n"
            f"Відносний шлях у {env_var} рахується від поточної теки {Path.cwd()}.\n"
            f"Запустіть команду з теки проєкту після `make demo` або створіть порожню базу: "
            f"{init_command}"
        )
    if exc.reason == "schema":
        return (
            "помилка: у базі ще немає таблиць.\n"
            f"Застосуйте міграції (alembic upgrade head) або для розробки: {init_command}"
        )
    return f"помилка: база недоступна ({exc}).\nПеревірте {env_var} і чи запущено сервер бази."


def prepare_sqlite_folder(engine: Engine) -> None:
    """Create the folder of a SQLite file, so a new database can be made anywhere."""
    path = sqlite_file(engine)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)


def _configure_sqlite(engine: Engine) -> None:
    # pysqlite starts transactions on its own, which breaks SAVEPOINT. Disable that and
    # emit BEGIN ourselves (the recipe from the SQLAlchemy SQLite dialect docs).
    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn: Any, _record: Any) -> None:
        dbapi_conn.isolation_level = None
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _on_begin(conn: Any) -> None:
        conn.exec_driver_sql("BEGIN")


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    session = factory()
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
