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
