"""Per-test Postgres databases are isolated clones of the migrated template.

xdist runs many pg tests at once against one server; if a clone shared state
with another (or with the template), tests would pass or fail by run order.
"""

from __future__ import annotations

import pytest

from ..conftest import TEST_USER_ID
from . import _db
from ._db import PgDatabase, PgServer

pytestmark = pytest.mark.pg


async def test_clone_is_isolated(pg_server: PgServer, pg_template: str, pg_db: PgDatabase) -> None:
    with _db.temp_database(pg_server, pg_template) as other:
        # Both clones carry the template's migrated schema and seeded test user.
        for db in (pg_db, other):
            assert await db.fetchval("SELECT id FROM users WHERE id = $1", TEST_USER_ID)
            assert await db.fetchval("SELECT version_num FROM alembic_version")

        await pg_db.execute(
            "INSERT INTO users (id, created_at, last_seen_at) VALUES ($1, now(), now())",
            "clone-a-only",
        )
        assert await pg_db.fetchval("SELECT count(*) FROM users WHERE id = 'clone-a-only'") == 1
        assert await other.fetchval("SELECT count(*) FROM users WHERE id = 'clone-a-only'") == 0

    # The write never reached the template: a fresh clone starts clean.
    with _db.temp_database(pg_server, pg_template) as fresh:
        assert await fresh.fetchval("SELECT count(*) FROM users WHERE id = 'clone-a-only'") == 0
