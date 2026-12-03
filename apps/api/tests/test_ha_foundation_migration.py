"""Migration 0019_ha_foundation on both backends (01-foundation §3.6, F3).

``pg_parity``: runs on SQLite in the api lane and on Postgres in the pg lane.
Postgres-only checks live in ``tests/pg/test_ha_foundation_pg.py``.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from mate.api.db.dialect import db_utcnow, db_utcnow_plus, sync_url
from mate.api.db.models import BusEvent, Job

from .pg import _db

pytestmark = pytest.mark.pg_parity

PREV = "0018_hub_datasets"
HEAD = "0019_ha_foundation"
USER = "00000000-0000-7000-8000-0000000000aa"
LOG = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def empty_db_url(tmp_path: Path) -> Iterator[str]:
    if os.environ.get("MATE_TEST_DB", "sqlite") == "pg":
        with _db.temp_database(_db.server_from_env(), "template0") as db:
            yield db.url("asyncpg")
    else:
        yield f"sqlite+aiosqlite:///{tmp_path / 'migrated.db'}"


@pytest.fixture
def engine(empty_db_url: str) -> Iterator[sa.Engine]:
    eng = sa.create_engine(sync_url(empty_db_url), future=True)
    yield eng
    eng.dispose()


def _schema(engine: sa.Engine) -> dict[str, tuple[frozenset[str], frozenset[str]]]:
    insp = sa.inspect(engine)
    return {
        t: (
            frozenset(c["name"] for c in insp.get_columns(t)),
            frozenset(str(ix["name"]) for ix in insp.get_indexes(t)),
        )
        for t in insp.get_table_names()
    }


def _seed_user(conn: sa.Connection) -> None:
    conn.execute(
        sa.text("INSERT INTO users (id, created_at, last_seen_at) VALUES (:id, :t, :t)"),
        {"id": USER, "t": datetime(2026, 1, 1)},
    )


def _insert_old_job(conn: sa.Connection, job_id: str, payload: str, status: str = "queued") -> None:
    # Exactly the statement shape 0018-era code issues (it never names 0019 columns).
    conn.execute(
        sa.text(
            "INSERT INTO jobs (id, user_id, type, title, payload_json, status,"
            " progress_current, priority, created_at)"
            " VALUES (:id, :user, 'event_log.import', 't', :payload, :status, 0, 0, :created)"
        ),
        {
            "id": job_id,
            "user": USER,
            "payload": payload,
            "status": status,
            "created": datetime(2026, 1, 2),
        },
    )


def test_0019_roundtrip(empty_db_url: str, engine: sa.Engine) -> None:
    """The rollback path in staging: 0018 -> 0019 -> 0018 leaves exactly the 0018
    schema, and upgrading again rebuilds exactly the same 0019 schema."""
    _db.alembic_ok(empty_db_url, "upgrade", PREV)
    at_prev = _schema(engine)
    _db.alembic_ok(empty_db_url, "upgrade", HEAD)
    at_head = _schema(engine)
    assert set(at_head) - set(at_prev) >= {"bus_events", "job_workers", "web_sessions"}
    _db.alembic_ok(empty_db_url, "downgrade", PREV)
    assert _schema(engine) == at_prev
    _db.alembic_ok(empty_db_url, "upgrade", HEAD)
    assert _schema(engine) == at_head


def test_0019_old_writer_insert_and_update_jobs(empty_db_url: str, engine: sa.Engine) -> None:
    """Mixed-version window: 0018-era pods keep inserting and updating jobs on the
    0019 schema, and their rows get the documented defaults."""
    _db.alembic_upgrade_head(empty_db_url)
    with engine.begin() as conn:
        _seed_user(conn)
        _insert_old_job(conn, "job-old", f'{{"log_id": "{LOG}"}}')
        conn.execute(
            sa.text("UPDATE jobs SET status = 'running', started_at = :t WHERE id = 'job-old'"),
            {"t": datetime(2026, 1, 3)},
        )
    with engine.connect() as conn:
        row = conn.execute(
            sa.text(
                "SELECT status, attempt, max_attempts, resumable, worker_id, settled_at,"
                " log_lines_dropped FROM jobs WHERE id = 'job-old'"
            )
        ).one()
    assert row.status == "running"
    assert (row.attempt, row.max_attempts, row.log_lines_dropped) == (0, 1, 0)
    assert not row.resumable
    assert row.worker_id is None and row.settled_at is None


def test_0019_backfills_log_id(empty_db_url: str, engine: sa.Engine) -> None:
    """``log_id`` comes from the payload only when it is a 36-char id; terminal rows
    count as settled (so the outbox never replays pre-0019 hooks). Re-running the
    migration (a failover mid-migration, then the Job retries) changes nothing."""
    _db.alembic_ok(empty_db_url, "upgrade", PREV)
    with engine.begin() as conn:
        _seed_user(conn)
        _insert_old_job(conn, "j-valid", f'{{"log_id": "{LOG}"}}')
        _insert_old_job(conn, "j-missing", "{}")
        _insert_old_job(conn, "j-short", '{"log_id": "abc"}')
        _insert_old_job(conn, "j-done", "{}", status="completed")
        conn.execute(
            sa.text("UPDATE jobs SET finished_at = :t WHERE id = 'j-done'"),
            {"t": datetime(2026, 1, 5)},
        )
        _insert_old_job(conn, "j-failed-nofinish", "{}", status="failed")

    def snapshot() -> dict[str, tuple[Any, Any]]:
        with engine.connect() as conn:
            # Through the mapped table, so SQLite's text timestamps parse back to datetime.
            rows = conn.execute(sa.select(Job.id, Job.log_id, Job.settled_at)).all()
        return {r.id: (r.log_id, r.settled_at) for r in rows}

    _db.alembic_ok(empty_db_url, "upgrade", HEAD)
    first = snapshot()
    assert first["j-valid"][0] == LOG
    assert first["j-missing"][0] is None and first["j-short"][0] is None
    assert first["j-valid"][1] is None  # queued: not settled
    assert first["j-done"][1] == datetime(2026, 1, 5)
    assert first["j-failed-nofinish"][1] == datetime(2026, 1, 2)  # falls back to created_at

    # A retried Job after a partial run: the version row says 0018, objects exist.
    _db.alembic_ok(empty_db_url, "stamp", PREV)
    _db.alembic_ok(empty_db_url, "upgrade", HEAD)
    assert snapshot() == first
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT count(*) FROM bus_meta")).scalar_one() == 1


def test_bigint_ids_autoincrement(empty_db_url: str, engine: sa.Engine) -> None:
    """bus_events ids are assigned by the DB and increase on both backends (a SQLite
    BIGINT primary key is not a rowid alias and would stay NULL)."""
    _db.alembic_upgrade_head(empty_db_url)
    table = BusEvent.__table__
    ids: list[int] = []
    with engine.begin() as conn:
        for _ in range(3):
            res = conn.execute(
                sa.insert(table).values(
                    uid=uuid.uuid4(),
                    topic="t",
                    payload={},
                    origin="test",
                    created_at=datetime(2026, 1, 1),
                )
            )
            assert res.inserted_primary_key is not None
            ids.append(int(res.inserted_primary_key[0]))
    assert ids == sorted(ids) and len(set(ids)) == 3


def test_db_utcnow_plus_orders_correctly(_sync_engine: sa.Engine) -> None:
    """Lease expiry comparisons are done in SQL on both backends (SQLite compares
    the literals as text), so now + 90 s must sort after now."""
    with _sync_engine.connect() as conn:
        later = conn.execute(sa.select(db_utcnow_plus(conn, 90) > db_utcnow(conn))).scalar_one()
        earlier = conn.execute(sa.select(db_utcnow_plus(conn, -90) < db_utcnow(conn))).scalar_one()
    assert bool(later) and bool(earlier)
