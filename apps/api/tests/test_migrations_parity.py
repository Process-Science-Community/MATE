"""The schema prod gets from Alembic matches the schema the tests get from the models.

The API suite builds its DB with ``Base.metadata.create_all``; production runs
``alembic upgrade head``. A column added to ``models.py`` without a migration is
green in every test and missing in prod. This file migrates an empty DB to head
and diffs it against the models. It runs on SQLite in the api lane and on
Postgres in the pg lane (``pg_parity``), because reflection differs per dialect.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from mate.api.db.dialect import sync_url
from mate.api.db.models import Base

from .pg import _db

pytestmark = pytest.mark.pg_parity

# Diffs that exist today, keyed by (backend, "kind:table.object"), each with the
# reason it is tolerated. This list may only shrink: fix new drift in a migration
# (in the release's own revision when it is the same release), never by adding here.
KNOWN_DRIFT: dict[tuple[str, str], str] = {}

# Table, column and index diffs. Types are compared once the dialect type
# mapping is settled (`compare_type=False` until then, 01-foundation F1).
_CHECKED = {
    "add_table",
    "remove_table",
    "add_column",
    "remove_column",
    "modify_nullable",
    "add_index",
    "remove_index",
}


def _backend() -> str:
    return os.environ.get("MATE_TEST_DB", "sqlite")


@pytest.fixture
def empty_db_url(tmp_path: Path) -> Iterator[str]:
    """Async URL of an empty database on the backend this run tests."""
    if _backend() == "pg":
        with _db.temp_database(_db.server_from_env(), "template0") as db:
            yield db.url("asyncpg")
    else:
        yield f"sqlite+aiosqlite:///{tmp_path / 'migrated.db'}"


def _describe(diff: Any) -> list[str]:
    """Stable ``"kind:table.object"`` keys for one compare_metadata entry (checked kinds only).

    A ``modify_*`` entry is a list with one tuple per changed attribute of a column
    (type before nullable), so every tuple is described, not just the first.
    """
    out: list[str] = []
    for d in diff if isinstance(diff, list) else [diff]:
        kind = d[0]
        if kind not in _CHECKED:
            continue
        if kind in ("add_table", "remove_table"):
            out.append(f"{kind}:{d[1].name}")
        elif kind in ("add_index", "remove_index"):
            out.append(f"{kind}:{d[1].table.name}.{d[1].name}")
        elif kind in ("add_column", "remove_column"):
            out.append(f"{kind}:{d[2]}.{d[3].name}")
        else:  # modify_nullable: (kind, schema, table, column, ...)
            out.append(f"{kind}:{d[2]}.{d[3]}")
    return out


def test_models_match_migrations(empty_db_url: str) -> None:
    _db.alembic_upgrade_head(empty_db_url)
    engine = sa.create_engine(sync_url(empty_db_url), future=True)
    try:
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn, opts={"compare_type": False})
            diffs = compare_metadata(ctx, Base.metadata)
    finally:
        engine.dispose()
    found = {key for diff in diffs for key in _describe(diff)}
    known = {obj for backend, obj in KNOWN_DRIFT if backend == _backend()}
    new = sorted(found - known)
    fixed = sorted(known - found)
    assert not new, f"models.py and the migrations disagree (add a migration): {new}"
    assert not fixed, f"drift fixed, remove it from KNOWN_DRIFT: {fixed}"


def test_stuck_import_backfill_settles_only_logs_whose_last_import_ended(
    empty_db_url: str,
) -> None:
    """0022: a log left ``importing`` by an import that failed or was cancelled
    before the terminal write settled logs reads ``failed`` with that job's error
    (re-import works again); a log with an import still queued/running (even an
    older one), one already ``ready``, or one with no job yet (a submit in
    flight) is not touched."""
    _db.alembic_ok(empty_db_url, "upgrade", "0021_job_deferrals")
    engine = sa.create_engine(sync_url(empty_db_url), future=True)
    logs = {
        "lost": ("importing", [("failed", "Worker terminated before job completed.")]),
        "cancelled": ("importing", [("cancelled", None)]),
        "retried": ("importing", [("failed", "old"), ("queued", None)]),
        "rerun_failed": ("importing", [("completed", None), ("failed", "parse error")]),
        "older_running": ("importing", [("running", None), ("failed", "old")]),
        "newest_completed": ("importing", [("failed", "old"), ("completed", None)]),
        "no_job": ("importing", []),
        "ready": ("ready", [("failed", "old")]),
    }
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text("INSERT INTO users (id, created_at, last_seen_at) VALUES ('u', :t, :t)"),
                {"t": "2026-01-01 00:00:00"},
            )
            for log_id, (status, jobs) in logs.items():
                conn.execute(
                    sa.text(
                        "INSERT INTO process_logs (id, user_id, name, status, created_at,"
                        " position, mapping_needs_review) VALUES (:id, 'u', :id, :s, :t, 0, :f)"
                    ),
                    {"id": log_id, "s": status, "t": "2026-01-01 00:00:00", "f": False},
                )
                for i, (job_status, error) in enumerate(jobs):
                    conn.execute(
                        sa.text(
                            "INSERT INTO jobs (id, user_id, type, title, status, error, log_id,"
                            " payload_json, created_at, progress_current, priority) VALUES"
                            " (:id, 'u', 'event_log.import', 'import', :s, :e, :log, '{}', :t,"
                            " 0, 0)"
                        ),
                        {
                            "id": f"{log_id}-{i}",
                            "s": job_status,
                            "e": error,
                            "log": log_id,
                            "t": f"2026-01-01 00:00:0{i}",
                        },
                    )
        _db.alembic_upgrade_head(empty_db_url)
        with engine.connect() as conn:
            got = {
                r.id: (r.status, r.error)
                for r in conn.execute(sa.text("SELECT id, status, error FROM process_logs"))
            }
    finally:
        engine.dispose()
    assert got == {
        "lost": ("failed", "Worker terminated before job completed."),
        "cancelled": ("failed", "Import cancelled."),
        "retried": ("importing", None),
        "rerun_failed": ("failed", "parse error"),
        "older_running": ("importing", None),
        "newest_completed": ("importing", None),
        "no_job": ("importing", None),
        "ready": ("ready", None),
    }
