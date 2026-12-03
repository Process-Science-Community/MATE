"""Alembic environment - uses sync URL derived from the app's async URL.

Alembic itself runs synchronously; we swap the async driver token for its
sync counterpart so the same `DATABASE_URL` env var works for both runtime
and migrations.

On PostgreSQL the online path is made safe for several replicas and for a
migrate Job that starts during a failover (01-foundation §3.5):

1. connect with full-jitter retries until ``MATE_MIGRATION_CONNECT_TIMEOUT_S``
   (default 120) - a Patroni failover takes ~30 s; a rejected connect (wrong
   password, unknown role or database, pg_hba) is raised at once;
2. ``application_name = alembic:<instance id>``;
3. ``pg_advisory_lock(LockNs.MIGRATIONS, 0)`` on the session: a second migrator
   waits, then finds the DB at head and does nothing;
4. only then ``lock_timeout = MATE_MIGRATION_LOCK_TIMEOUT_MS`` (default 5000), so
   DDL behind a long transaction fails fast instead of queuing and blocking every
   later query on that table; the Job retries;
5. the migrations run in one transaction (transactional DDL), then unlock.

SQLite (tests, ``make lite``) keeps the plain path.
"""

from __future__ import annotations

import os
import random
import time
from logging.config import fileConfig

from alembic import context
from sqlalchemy import Connection, Engine, engine_from_config, pool, text
from sqlalchemy.exc import OperationalError

from mate.api.config import get_settings
from mate.api.db.dialect import is_postgres, sync_url
from mate.api.db.ha_ids import LockNs, lock_args
from mate.api.db.migrate import connect_rejected
from mate.api.db.models import Base
from mate.api.instance import application_name

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

_BACKOFF_FIRST_S = 0.5
_BACKOFF_MAX_S = 8.0


def _sync_url() -> str:
    return sync_url(get_settings().database_url)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    return default if raw in (None, "") else float(raw)


def run_migrations_offline() -> None:
    context.configure(
        url=_sync_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _connect_with_retry(connectable: Engine) -> Connection:
    """Connect, retrying ``OperationalError`` with full-jitter backoff until the deadline."""
    deadline = time.monotonic() + _env_float("MATE_MIGRATION_CONNECT_TIMEOUT_S", 120.0)
    attempt = 0
    while True:
        try:
            return connectable.connect()
        except OperationalError as exc:
            left = deadline - time.monotonic()
            # A wrong password / unknown database is a config error, not a failover:
            # fail now instead of retrying it for the whole connect budget.
            if left <= 0 or connect_rejected(exc):
                raise
            cap = min(_BACKOFF_MAX_S, _BACKOFF_FIRST_S * 2**attempt)
            delay = min(left, random.uniform(0, cap))
            print(f"alembic: database not reachable ({exc.orig!r}); retrying in {delay:.1f}s")
            time.sleep(delay)
            attempt += 1


def _run_postgres(connection: Connection) -> None:
    lock_sql, lock_params = lock_args(LockNs.MIGRATIONS, None)
    lock_timeout_ms = int(_env_float("MATE_MIGRATION_LOCK_TIMEOUT_MS", 5000))
    # Session-level settings and lock (not SET LOCAL): they outlive the commit below.
    connection.execute(
        text("SELECT set_config('application_name', :n, false)"), {"n": application_name("alembic")}
    )
    connection.execute(text("SET statement_timeout = 0"))
    # Waiting for another migrator is not a DDL lock wait: lock_timeout is still 0 here.
    connection.execute(text(f"SELECT pg_advisory_lock{lock_sql}"), lock_params)
    connection.execute(text(f"SET lock_timeout = {lock_timeout_ms}"))
    # Leave no transaction open, so Alembic owns (and commits) the migration transaction.
    connection.commit()
    try:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    finally:
        if not connection.closed and not connection.invalidated:
            connection.rollback()
            connection.execute(text(f"SELECT pg_advisory_unlock{lock_sql}"), lock_params)
            connection.commit()


def run_migrations_online() -> None:
    cfg = config.get_section(config.config_ini_section) or {}
    url = _sync_url()
    cfg["sqlalchemy.url"] = url
    connect_args: dict[str, object] = {}
    if url.startswith("postgresql"):
        # A blackholed primary must not hang the connect beyond the retry budget.
        connect_args["connect_timeout"] = 10
    connectable = engine_from_config(
        cfg, prefix="sqlalchemy.", poolclass=pool.NullPool, connect_args=connect_args
    )
    if not is_postgres(connectable):
        with connectable.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                render_as_batch=True,
            )
            with context.begin_transaction():
                context.run_migrations()
        return
    with _connect_with_retry(connectable) as connection:
        _run_postgres(connection)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
