"""Postgres-only checks of 0019_ha_foundation and the DB clock (01-foundation F3)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import psycopg
import sqlalchemy as sa

from mate.api.db.dialect import db_utcnow

from . import _db
from ._db import PgDatabase, PgServer


def _connect(db: PgDatabase) -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=db.host,
        port=db.port,
        user=db.user,
        password=db.password,
        dbname=db.name,
        autocommit=True,
    )


def test_0019_pg_storage_params_and_grant(pg_server: PgServer, pg_empty_db: PgDatabase) -> None:
    """Storage params keep the hot tables HOT-updatable and vacuumed; the web role
    may touch web_sessions and nothing else (least privilege)."""
    with pg_server.connect() as admin:
        admin.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mate_web')"
            " THEN CREATE ROLE mate_web NOLOGIN; END IF; END $$"
        )
    _db.alembic_upgrade_head(pg_empty_db.url())
    with _connect(pg_empty_db) as conn:
        opts = dict(
            conn.execute(
                "SELECT relname, reloptions FROM pg_class WHERE relname = ANY(%s)",
                (["jobs", "bus_events", "web_sessions", "rate_limit_buckets"],),
            ).fetchall()
        )
        can_sessions = conn.execute(
            "SELECT has_table_privilege('mate_web', 'web_sessions', 'UPDATE')"
        ).fetchone()
        can_jobs = conn.execute(
            "SELECT has_table_privilege('mate_web', 'jobs', 'SELECT')"
        ).fetchone()
    assert "fillfactor=80" in opts["jobs"]
    assert "fillfactor=70" in opts["web_sessions"]
    assert "fillfactor=70" in opts["rate_limit_buckets"]
    assert "autovacuum_vacuum_scale_factor=0.02" in opts["bus_events"]
    assert can_sessions == (True,)
    assert can_jobs == (False,)


def test_0019_downgrade_refuses_with_live_sessions(pg_empty_db: PgDatabase) -> None:
    """A downgrade would log out every user; it refuses unless explicitly allowed."""
    url = pg_empty_db.url()
    _db.alembic_upgrade_head(url)
    with _connect(pg_empty_db) as conn:
        conn.execute(
            "INSERT INTO web_sessions (sid_hash, key_id, token_ct, expires_at)"
            " VALUES (%s, 1, %s, now() + interval '1 day')",
            (b"\x01" * 32, b"ct"),
        )
    refused = _db.alembic(url, "downgrade", "0018_hub_datasets")
    assert refused.returncode != 0
    assert "MATE_ALLOW_DESTRUCTIVE_DOWNGRADE" in refused.stderr
    _db.alembic_ok(
        url, "downgrade", "0018_hub_datasets", env={"MATE_ALLOW_DESTRUCTIVE_DOWNGRADE": "1"}
    )


def test_db_utcnow_is_utc_under_non_utc_session(pg_db: PgDatabase) -> None:
    """A new primary with a non-UTC session time zone must not shift every lease by
    an hour (the reaper would requeue every running job)."""
    engine = sa.create_engine(pg_db.url("psycopg"), future=True)
    try:
        with engine.connect() as conn:
            conn.execute(sa.text("SET TIME ZONE 'Europe/Berlin'"))
            now_db = conn.execute(sa.select(db_utcnow(conn))).scalar_one()
    finally:
        engine.dispose()
    now_py = datetime.now(UTC).replace(tzinfo=None)
    assert now_db.tzinfo is None
    assert abs((now_db - now_py).total_seconds()) < 2


def test_claim_index_is_partial(pg_db: PgDatabase) -> None:
    """The claim index covers only queued rows, so it stays small however many
    finished jobs the table holds."""
    with _connect(pg_db) as conn:
        row = conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_jobs_claimable'"
        ).fetchone()
    assert row is not None
    assert "WHERE ((status)::text = 'queued'::text)" in row[0]
    assert "priority DESC" in row[0]
