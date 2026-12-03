"""Postgres fixtures (01-foundation §3.2). Every test in this folder is marked `pg`
(the root conftest adds the marker), so it runs only in the pg lane, `make ci-pg`.

The multi-process fixtures (`idp`, `fake_s3`, `cluster`) join in F4.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from ..conftest import seed_test_user
from . import _db
from ._db import PgDatabase, PgServer
from ._proxy import FlakyProxy


@pytest.fixture(scope="session")
def pg_server() -> PgServer:
    return _db.server_from_env()


@pytest.fixture(scope="session")
def pg_template(pg_server: PgServer) -> str:
    """Migrated (`alembic upgrade head`) and seeded with the test user."""
    return _db.ensure_template(pg_server, seed=seed_test_user)


@pytest.fixture
def pg_db(pg_server: PgServer, pg_template: str) -> Iterator[PgDatabase]:
    """A fresh clone of the template for this test only."""
    with _db.temp_database(pg_server, pg_template) as db:
        yield db


@pytest.fixture
def pg_empty_db(pg_server: PgServer) -> Iterator[PgDatabase]:
    """An empty database (from ``template0``), for migration tests."""
    with _db.temp_database(pg_server, "template0") as db:
        yield db


@pytest.fixture
def pg_proxy(pg_server: PgServer) -> Iterator[FlakyProxy]:
    """A ``FlakyProxy`` in front of the server: ``cut()``/``restore()`` simulate a failover."""
    proxy = FlakyProxy(pg_server.host, pg_server.port)
    try:
        yield proxy
    finally:
        proxy.close()
