"""Dialect helpers shared by app code, Alembic and the tests.

Production runs PostgreSQL; tests and `make lite` run SQLite. Code that has to
branch on the backend asks here instead of comparing dialect names inline, so
the two backends are told apart the same way everywhere.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

from sqlalchemy import DateTime, Interval, func, literal
from sqlalchemy.engine import Connection, Dialect, Engine
from sqlalchemy.exc import UnboundExecutionError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

Bindish = AsyncSession | Session | AsyncConnection | Connection | AsyncEngine | Engine | Dialect


def _dialect(bind: Bindish) -> Dialect | None:
    if isinstance(bind, Dialect):
        return bind
    if isinstance(bind, AsyncSession | Session):
        # get_bind() also resolves sessions bound through `binds=`; an unbound
        # session must not crash the probe.
        try:
            return bind.get_bind().dialect
        except UnboundExecutionError:
            return None
    return bind.dialect


def is_postgres(bind: Bindish) -> bool:
    """True when *bind* talks to PostgreSQL (any driver)."""
    dialect = _dialect(bind)
    return dialect is not None and dialect.name == "postgresql"


def sync_url(url: str) -> str:
    """The synchronous twin of an app `DATABASE_URL`.

    `postgresql+asyncpg` -> `postgresql+psycopg` (psycopg 3), `sqlite+aiosqlite`
    -> `sqlite`. Anything else is returned unchanged. Used where SQLAlchemy runs
    synchronously: `alembic/env.py`, `migrate_to_postgres.py` and the test fixtures.
    """
    return url.replace("+aiosqlite", "").replace("+asyncpg", "+psycopg")


def db_utcnow(bind: Bindish) -> ColumnElement[datetime]:
    """Naive-UTC "now" on the database clock, for every lease, claim, tick and expiry.

    Postgres: ``timezone('UTC', statement_timestamp())``, correct whatever the
    session time zone is (a misconfigured new primary must not shift leases by an
    hour). SQLite: the Python clock as a literal (one process, one clock).
    """
    if is_postgres(bind):
        return func.timezone("UTC", func.statement_timestamp(), type_=DateTime())
    return literal(datetime.now(UTC).replace(tzinfo=None), DateTime())


def db_utcnow_plus(bind: Bindish, seconds: float) -> ColumnElement[datetime]:
    """``db_utcnow(bind) + seconds`` on the same clock."""
    if is_postgres(bind):
        return db_utcnow(bind) + literal(timedelta(seconds=seconds), Interval())
    now = datetime.now(UTC).replace(tzinfo=None)
    return literal(now + timedelta(seconds=seconds), DateTime())


def require_sqlite_returning() -> None:
    """The SQLite claim path uses ``UPDATE ... RETURNING`` (SQLite >= 3.35)."""
    if sqlite3.sqlite_version_info < (3, 35):
        raise RuntimeError(
            f"SQLite {sqlite3.sqlite_version} lacks UPDATE ... RETURNING; need >= 3.35"
        )
