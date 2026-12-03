"""SQLAlchemy async engine + sessionmaker.

PostgreSQL in production; SQLite is still accepted so `make dev` and the
test suite can run without a database server. The dialect is derived from
`DATABASE_URL` - the SQLite PRAGMAs below are applied only when it is one,
since `PRAGMA` is a syntax error on PostgreSQL.

Three pools per process on PostgreSQL (04-state-storage §3.2.2): the app pool
(`get_engine`, request handlers), the coord pool (`get_coord_engine`, session
advisory locks and leader connections, so lock holders never starve handlers)
and the sync pool (`get_sync_engine`, psycopg 3 for worker threads and child
processes). On SQLite the coord engine *is* the app engine and the sync engine
is a plain `sqlite3` engine on the same file.
"""

from __future__ import annotations

import os
import threading
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from mate.api.config import get_settings
from mate.api.db.dialect import sync_url
from mate.api.instance import application_name

# Coord and sync pool sizes (04 §3.2.2: per pod <= app 10 + coord 6 + sync 6 + listen 1).
# Module constants until the settings land in `config.py` (COORD_/SYNC_POOL_SIZE and
# *_MAX_OVERFLOW, 04 §4.5); `config.py` belongs to another step in this wave.
COORD_POOL_SIZE = 2
COORD_MAX_OVERFLOW = 4
SYNC_POOL_SIZE = 2
SYNC_MAX_OVERFLOW = 4
_POOL_RECYCLE_S = 1800

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None
_coord_engine: AsyncEngine | None = None
# The sync engine is per process: a forked child (execution worker) must not reuse
# the parent's psycopg sockets, so it is keyed by the pid that created it.
_sync_engine: tuple[int, Engine] | None = None
_sync_engine_lock = threading.Lock()


def _enable_wal_and_fk(
    dbapi_conn: Any, _record: Any
) -> None:  # pragma: no cover - SQLAlchemy event hook
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.close()


def _is_sqlite(url: str) -> bool:
    return make_url(url).get_backend_name() == "sqlite"


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        is_sqlite = _is_sqlite(settings.database_url)
        # SQLite is a single file with one writer - a pool is meaningless. On
        # PostgreSQL each replica keeps its own pool, so size it modestly:
        # api + worker pods multiply, and the server's max_connections is shared.
        pool_kwargs: dict[str, object] = (
            {}
            if is_sqlite
            else {
                "pool_size": settings.db_pool_size,
                "max_overflow": settings.db_max_overflow,
                # Recycle below any proxy/server idle timeout so a pooled
                # connection is never handed out already dead.
                "pool_recycle": _POOL_RECYCLE_S,
            }
        )
        _engine = create_async_engine(
            settings.database_url,
            future=True,
            echo=False,
            pool_pre_ping=True,
            **pool_kwargs,
        )
        if is_sqlite:
            # SQLAlchemy fires `connect` against the underlying DBAPI connection
            # (aiosqlite exposes `sync_connection`), so PRAGMAs apply on every
            # new connection. PostgreSQL needs none of this: WAL, durability and
            # FK enforcement are server-side defaults.
            event.listen(_engine.sync_engine, "connect", _enable_wal_and_fk)
    return _engine


def create_coord_engine(
    database_url: str,
    *,
    app_name: str | None = None,
    pool_size: int = COORD_POOL_SIZE,
    max_overflow: int = COORD_MAX_OVERFLOW,
) -> AsyncEngine:
    """A Postgres coord pool on *database_url* (asyncpg).

    ``app_name`` defaults to ``coord:<instance_id>`` (01 §4.6), so the harness can
    terminate this pool's backends by instance id. Tests build one per simulated pod.
    """
    return create_async_engine(
        database_url,
        future=True,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_recycle=_POOL_RECYCLE_S,
        connect_args={
            "server_settings": {
                "application_name": (app_name or application_name("coord"))[:63],
                "timezone": "UTC",
            }
        },
    )


def get_coord_engine() -> AsyncEngine:
    """Engine for session advisory locks and leader connections.

    PostgreSQL: a separate small pool (``coord:<instance_id>``), so a held lock pins a
    coord connection, never an app one. SQLite: the app engine (one process; the
    locks are process-local there).
    """
    global _coord_engine
    url = get_settings().database_url
    if _is_sqlite(url):
        return get_engine()
    if _coord_engine is None:
        _coord_engine = create_coord_engine(url)
    return _coord_engine


def create_sync_engine(database_url: str, *, app_name: str | None = None) -> Engine:
    """A synchronous engine on the twin of *database_url* (psycopg 3 / sqlite3)."""
    url = sync_url(database_url)
    if _is_sqlite(url):
        engine = create_engine(url, future=True, pool_pre_ping=True)
        event.listen(engine, "connect", _enable_wal_and_fk)
        return engine
    return create_engine(
        url,
        future=True,
        pool_pre_ping=True,
        pool_size=SYNC_POOL_SIZE,
        max_overflow=SYNC_MAX_OVERFLOW,
        pool_recycle=_POOL_RECYCLE_S,
        connect_args={
            "application_name": (app_name or application_name("sync"))[:63],
            "options": "-c timezone=UTC",
        },
    )


def get_sync_engine() -> Engine:
    """This process's sync engine, created lazily (also in forked child processes)."""
    global _sync_engine
    pid = os.getpid()
    current = _sync_engine
    if current is not None and current[0] == pid:
        return current[1]
    with _sync_engine_lock:
        current = _sync_engine
        if current is None or current[0] != pid:
            # Inherited from the parent: forget its pool without closing the
            # parent's sockets (close=False), then build this process's own.
            if current is not None:
                current[1].dispose(close=False)
            current = (pid, create_sync_engine(get_settings().database_url))
            _sync_engine = current
        return current[1]


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(
            get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _sessionmaker


async def dispose_engine() -> None:
    """Close this process's app, coord and sync pools."""
    global _engine, _sessionmaker, _coord_engine, _sync_engine
    if _coord_engine is not None:
        await _coord_engine.dispose()
    _coord_engine = None
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None
    with _sync_engine_lock:
        sync = _sync_engine
        _sync_engine = None
    if sync is not None:
        sync[1].dispose(close=sync[0] == os.getpid())
