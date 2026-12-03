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

Every PostgreSQL pool is built for a Patroni failover (§3.3.1): connect and
statement timeouts, ``target_session_attrs=read-write`` (a demoted node is
refused), ``application_name <kind>:<instance_id>``, UTC session time zone, TCP
keepalives. Three hooks per engine: ``do_connect`` turns a refused / reset / timed
out connect (a bare ``OSError`` or a raw driver error) into ``DatabaseUnavailable``;
``handle_error`` marks read-only / shutdown errors as disconnects, so the pool
discards the connection instead of handing it out again; and the pre-ping replaces
a connection whose ping failed with a raw driver error instead of raising.
"""

from __future__ import annotations

import math
import os
import threading
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import Dialect, ExceptionContext, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import ConnectionPoolEntry

from mate.api.config import get_settings
from mate.api.db.dialect import sync_url
from mate.api.db.resilience import DatabaseUnavailable, is_disconnect_error, is_transient_db_error
from mate.api.instance import application_name

# Pool sizes are settings (04 §3.2.2, §4.5: per pod <= app 10 + coord 6 + sync 6 + listen 1).
_POOL_RECYCLE_S = 1800
# TCP keepalives (asyncpg: the server's, via server_settings; psycopg: libpq's own), so
# a peer that vanished (node loss) is noticed in ~25 s, not after the kernel default.
_KEEPALIVES = {"idle": 10, "interval": 5, "count": 3}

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


def pg_connect_args(kind: str, *, app_name: str | None = None) -> dict[str, Any]:
    """asyncpg ``connect_args`` for a pool of ``kind`` (``app`` / ``coord``), §3.3.1."""
    settings = get_settings()
    return {
        "timeout": settings.db_connect_timeout_s,
        "command_timeout": settings.db_command_timeout_s,
        "target_session_attrs": settings.db_target_session_attrs,
        "server_settings": {
            "application_name": (app_name or application_name(kind))[:63],
            "timezone": "UTC",
            "idle_in_transaction_session_timeout": str(settings.db_idle_in_tx_timeout_ms),
            **{f"tcp_keepalives_{k}": str(v) for k, v in _KEEPALIVES.items()},
        },
    }


def pg_sync_connect_args(kind: str, *, app_name: str | None = None) -> dict[str, Any]:
    """psycopg (libpq) equivalent of ``pg_connect_args``."""
    settings = get_settings()
    return {
        # libpq takes whole seconds and treats anything below 2 as 2.
        "connect_timeout": max(2, math.ceil(settings.db_connect_timeout_s)),
        "target_session_attrs": settings.db_target_session_attrs,
        "application_name": (app_name or application_name(kind))[:63],
        "options": (
            "-c timezone=UTC"
            f" -c idle_in_transaction_session_timeout={settings.db_idle_in_tx_timeout_ms}"
        ),
        "keepalives": 1,
        **{f"keepalives_{k}": v for k, v in _KEEPALIVES.items()},
    }


def _connect_or_unavailable(
    dialect: Dialect, _rec: ConnectionPoolEntry, cargs: tuple[Any, ...], cparams: dict[str, Any]
) -> Any:
    """``do_connect``: a connect that failed for a transient reason is ``DatabaseUnavailable``.

    asyncpg raises a refused / reset / timed out connect as a bare ``OSError`` and a
    server refusal (starting up, too many connections, demoted node) as its own error,
    neither of which SQLAlchemy wraps. DBAPI errors (psycopg) are left to SQLAlchemy.
    """
    try:
        return dialect.connect(*cargs, **cparams)
    except dialect.loaded_dbapi.Error:
        raise
    except Exception as exc:
        if isinstance(exc, OSError) or is_transient_db_error(exc):
            raise DatabaseUnavailable(
                f"database connect failed: {type(exc).__name__}: {exc}"
            ) from exc
        raise


def _mark_disconnect(ctx: ExceptionContext) -> None:
    """``handle_error``: read-only (25006) and shutdown errors invalidate the connection.

    A pooled connection to a demoted primary otherwise stays in the pool and fails
    every write it is handed until it is recycled.
    """
    if not ctx.is_disconnect and is_disconnect_error(ctx.original_exception):
        ctx.is_disconnect = True


def _guard_pre_ping(dialect: Dialect) -> None:
    """A pre-ping that fails with a raw driver error means "reconnect", not "raise".

    After ``pg_terminate_backend`` (what a Patroni failover does to every session)
    asyncpg often fails the ping with a raw ``InternalClientError`` ("cannot switch
    to state ...") that SQLAlchemy does not wrap; its pre-ping only recognises DBAPI
    errors, so the checkout raised and the request got a 500 for every pooled
    connection. Returning False makes the pool replace the connection instead.
    """
    inner = dialect.do_ping
    dbapi_error: type[Exception] = dialect.loaded_dbapi.Error

    def do_ping(dbapi_connection: Any) -> bool:
        try:
            return inner(dbapi_connection)
        except dbapi_error:
            raise  # SQLAlchemy classifies these itself (is_disconnect / handle_error)
        except Exception:
            return False

    setattr(dialect, "do_ping", do_ping)  # noqa: B010 - per-engine instance override


def _install_pg_hooks(engine: Engine) -> None:
    event.listen(engine, "do_connect", _connect_or_unavailable)
    event.listen(engine, "handle_error", _mark_disconnect)
    _guard_pre_ping(engine.dialect)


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
                # Fail a request fast (503) rather than queue it behind a dead pool.
                "pool_timeout": settings.db_pool_timeout_s,
                "connect_args": pg_connect_args("app"),
            }
        )
        _engine = create_async_engine(
            settings.database_url,
            future=True,
            echo=False,
            pool_pre_ping=True,
            **pool_kwargs,
        )
        if not is_sqlite:
            _install_pg_hooks(_engine.sync_engine)
        else:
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
    pool_size: int | None = None,
    max_overflow: int | None = None,
) -> AsyncEngine:
    """A Postgres coord pool on *database_url* (asyncpg).

    ``app_name`` defaults to ``coord:<instance_id>`` (01 §4.6), so the harness can
    terminate this pool's backends by instance id. Tests build one per simulated pod.
    Sizes default to ``COORD_POOL_SIZE`` / ``COORD_MAX_OVERFLOW``. The checkout wait
    stays SQLAlchemy's default: lock waiters are bounded by their own lock timeout.
    """
    settings = get_settings()
    engine = create_async_engine(
        database_url,
        future=True,
        pool_pre_ping=True,
        pool_size=pool_size if pool_size is not None else settings.coord_pool_size,
        max_overflow=max_overflow if max_overflow is not None else settings.coord_max_overflow,
        pool_recycle=_POOL_RECYCLE_S,
        connect_args=pg_connect_args("coord", app_name=app_name),
    )
    _install_pg_hooks(engine.sync_engine)
    return engine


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
    settings = get_settings()
    engine = create_engine(
        url,
        future=True,
        pool_pre_ping=True,
        pool_size=settings.sync_pool_size,
        max_overflow=settings.sync_max_overflow,
        pool_recycle=_POOL_RECYCLE_S,
        connect_args=pg_sync_connect_args("sync", app_name=app_name),
    )
    _install_pg_hooks(engine)
    return engine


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
