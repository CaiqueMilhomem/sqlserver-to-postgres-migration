"""SQLAlchemy engine factories and connectivity helpers."""

from __future__ import annotations

import time

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import OperationalError

from sql2pg.config import Settings
from sql2pg.logging import get_logger

log = get_logger(__name__)


def mssql_engine(settings: Settings, database: str | None = None) -> Engine:
    return create_engine(settings.mssql_url(database), pool_pre_ping=True)


def pg_engine(settings: Settings) -> Engine:
    return create_engine(settings.pg_url(), pool_pre_ping=True)


def wait_for(engine: Engine, name: str, timeout_s: float = 120.0) -> None:
    """Block until the database accepts connections (containers may still be booting)."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            log.info("database.ready", db=name)
            return
        except OperationalError as exc:
            if time.monotonic() > deadline:
                raise TimeoutError(f"{name} not reachable after {timeout_s:.0f}s") from exc
            log.info("database.waiting", db=name)
            time.sleep(3)


def ensure_mssql_database(settings: Settings) -> None:
    """Create the source database on a fresh SQL Server container if it does not exist."""
    master = mssql_engine(settings, database="master")
    wait_for(master, "mssql")
    with master.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        exists = conn.execute(
            text("SELECT 1 FROM sys.databases WHERE name = :n"), {"n": settings.mssql_database}
        ).scalar()
        if not exists:
            conn.exec_driver_sql(f"CREATE DATABASE [{settings.mssql_database}]")
            log.info("mssql.database_created", database=settings.mssql_database)
    master.dispose()
