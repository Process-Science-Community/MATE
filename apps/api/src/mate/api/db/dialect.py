"""Dialect helpers shared by app code, Alembic and the tests.

Production runs PostgreSQL; tests and `make lite` run SQLite. Code that has to
branch on the backend asks here instead of comparing dialect names inline, so
the two backends are told apart the same way everywhere.
"""

from __future__ import annotations

from sqlalchemy.engine import Connection, Dialect, Engine
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.orm import Session

Bindish = AsyncSession | Session | AsyncConnection | Connection | AsyncEngine | Engine | Dialect


def _dialect(bind: Bindish) -> Dialect | None:
    if isinstance(bind, Dialect):
        return bind
    if isinstance(bind, AsyncSession | Session):
        # Typed as always bound, but an unbound session must not crash the probe.
        inner = bind.bind
        return None if inner is None else inner.dialect
    return bind.dialect


def is_postgres(bind: Bindish) -> bool:
    """True when *bind* talks to PostgreSQL (any driver)."""
    dialect = _dialect(bind)
    return dialect is not None and dialect.name == "postgresql"


def sync_url(url: str) -> str:
    """The synchronous twin of an app `DATABASE_URL`.

    `postgresql+asyncpg` -> `postgresql+psycopg` (psycopg 3), `sqlite+aiosqlite`
    -> `sqlite`. Anything else is returned unchanged. Used where SQLAlchemy runs
    synchronously; today only the test fixtures call it. `alembic/env.py` and
    `migrate_to_postgres.py` still carry their own copies until F2 switches them here.
    """
    return url.replace("+aiosqlite", "").replace("+asyncpg", "+psycopg")
