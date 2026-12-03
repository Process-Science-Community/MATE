"""Postgres fixtures (01-foundation §3.2). Every test in this folder is marked `pg`
(the root conftest adds the marker), so it runs only in the pg lane, `make ci-pg`.

Multi-process fixtures (`idp`, `fake_s3`, `cluster`) drive real `mate-api`
processes through `harness.py` (01 §3.3).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from ..conftest import seed_test_user
from . import _db
from ._db import PgDatabase, PgServer
from ._proxy import FlakyProxy
from .harness import Cluster, FakeS3, TestIdP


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
async def app_db_is_pg_db(
    pg_db: PgDatabase, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """Point this process's ``DATABASE_URL`` (the real app, coord and sync engines) at
    ``pg_db``, whatever MATE_TEST_DB says."""
    from mate.api import config
    from mate.api.db.engine import dispose_engine

    await dispose_engine()
    monkeypatch.setenv("DATABASE_URL", pg_db.url())
    config.get_settings.cache_clear()
    yield
    await dispose_engine()
    monkeypatch.undo()
    config.get_settings.cache_clear()


@pytest.fixture
def pg_proxy(pg_server: PgServer) -> Iterator[FlakyProxy]:
    """A ``FlakyProxy`` in front of the server: ``cut()``/``restore()`` simulate a failover."""
    proxy = FlakyProxy(pg_server.host, pg_server.port)
    try:
        yield proxy
    finally:
        proxy.close()


@pytest.fixture(scope="session")
def idp() -> Iterator[TestIdP]:
    """RSA key + JWKS endpoint; instances validate real tokens against it."""
    provider = TestIdP()
    try:
        yield provider
    finally:
        provider.close()


@pytest.fixture(scope="session")
def _moto_server() -> Iterator[str]:
    from moto.server import ThreadedMotoServer

    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    try:
        yield f"http://{host}:{port}"
    finally:
        server.stop()


@pytest.fixture
def fake_s3(_moto_server: str) -> FakeS3:
    """A fresh bucket per test on the session's moto server."""
    s3 = FakeS3(_moto_server, f"mate-{uuid.uuid4().hex[:12]}")
    s3.client().create_bucket(Bucket=s3.bucket)
    return s3


@pytest.fixture
async def cluster(
    request: pytest.FixtureRequest,
    pg_db: PgDatabase,
    pg_proxy: FlakyProxy,
    idp: TestIdP,
    tmp_path: Path,
) -> AsyncIterator[Cluster]:
    """Real mate-api processes on ``pg_db`` behind ``pg_proxy``; stopped at teardown,
    and every instance's log is printed when the test failed."""
    c = Cluster(pg_db, tmp_path, idp=idp, proxy=pg_proxy)
    try:
        yield c
    finally:
        await c.stop_all()
        rep: Any = getattr(request.node, "rep_call", None)
        if rep is not None and rep.failed:
            for inst in c.instances:
                print(f"\n--- {inst.name} ({inst.instance_id}) log ---\n{inst.logs()}")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Any:
    rep = yield
    if rep.when == "call":
        item.rep_call = rep  # type: ignore[attr-defined]
    return rep
