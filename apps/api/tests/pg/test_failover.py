"""DB resilience against a real Postgres (04-state-storage §3.3, §3.14, step S2).

A Patroni switchover does three things to a running pod: its connections are reset
and new ones refused for ~30 s (``FlakyProxy.outage``), its sessions are terminated
(``pg_terminate_backend``), and a connection may land on a demoted, read-only node.
Requests must see 503 + Retry-After or success, never 500, and the pod must serve
again on its own once the database is back.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from mate.api.db.engine import get_engine, get_sessionmaker
from mate.api.db.resilience import is_transient_db_error

from ._db import PgDatabase
from .harness import Cluster, wait_until


def _user() -> str:
    return str(uuid.uuid4())


def _assert_db_unavailable(resp: httpx.Response) -> None:
    assert resp.status_code == 503, resp.text
    assert resp.headers["retry-after"] == "5"
    assert resp.json()["code"] == "db_unavailable"


async def test_db_outage_answers_503_with_retry_after_then_recovers(cluster: Cluster) -> None:
    """During the failover window reads and writes answer 503 + Retry-After (a refused
    connect fails fast, not after a hang), and the pod serves again by itself."""
    inst = await cluster.start("a")
    async with inst.client(cluster.token(_user())) as c:
        assert (await c.get("/api/v1/dashboards")).status_code == 200
        with cluster.proxy.outage():
            _assert_db_unavailable(await c.get("/api/v1/dashboards"))
            _assert_db_unavailable(await c.post("/api/v1/dashboards", json={"name": "x"}))

        async def serving() -> bool:
            return (await c.get("/api/v1/dashboards")).status_code == 200

        await wait_until(serving, timeout_s=10, interval_s=0.2, what="a to serve again")


async def test_terminated_backends_mid_request_returns_503_then_recovers(
    cluster: Cluster,
) -> None:
    """After every backend of the pod was terminated (what a failover does to its
    sessions), the next request is 200 or 503 and the one after is 200. A pooled
    connection whose session is gone must be replaced, not handed to a request (asyncpg
    fails the pre-ping on it with a raw error SQLAlchemy did not treat as a disconnect,
    which was a 500 per pooled connection)."""
    inst = await cluster.start("a")
    async with inst.client(cluster.token(_user())) as c:
        for round_ in range(5):
            assert (await c.get("/api/v1/dashboards")).status_code == 200
            assert await cluster.db.terminate_backends(application_name=inst.instance_id) > 0
            first = await c.get("/api/v1/dashboards")
            assert first.status_code in (200, 503), (round_, first.status_code, first.text)
            if first.status_code == 503:
                _assert_db_unavailable(first)
            second = await c.get("/api/v1/dashboards")
            assert second.status_code == 200, (round_, second.status_code, second.text)


@pytest.mark.usefixtures("app_db_is_pg_db")
async def test_statement_on_a_terminated_session_is_transient(pg_db: PgDatabase) -> None:
    """A request that already holds a connection when the server ends its session gets
    a transient error (503), never a 500. asyncpg reports this either wrapped
    (connection closed) or as a raw ``InternalClientError`` that SQLAlchemy does not
    wrap; seen as the one 500 in the S2 docker-restart drill. Repeated, since which of
    the two shows up depends on timing."""
    for _ in range(20):
        async with get_sessionmaker()() as s:
            pid = (await s.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            await pg_db.execute("SELECT pg_terminate_backend($1)", pid)
            with pytest.raises(Exception) as raised:  # the shape varies with timing
                await s.execute(text("SELECT 1"))
            assert is_transient_db_error(raised.value), repr(raised.value)


@pytest.mark.usefixtures("app_db_is_pg_db")
async def test_readonly_error_invalidates_pooled_connection() -> None:
    """A pooled connection that reached a read-only node (a demoted primary still behind
    a stale endpoint) is discarded on its first failed write, so the retry gets a fresh
    connection instead of failing until ``pool_recycle``. Session-level
    ``default_transaction_read_only`` stands in for the demoted node (the server is
    shared, so no ALTER ROLE)."""
    engine = get_engine()
    async with engine.connect() as c:
        ro_pid = (await c.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        await c.execute(text("SET SESSION default_transaction_read_only = on"))
        await c.commit()

    write = text("UPDATE users SET email = email WHERE false")
    with pytest.raises(DBAPIError) as raised:
        async with engine.begin() as c:
            assert (await c.execute(text("SELECT pg_backend_pid()"))).scalar_one() == ro_pid
            await c.execute(write)
    assert is_transient_db_error(raised.value)

    async with engine.begin() as c:
        assert (await c.execute(text("SELECT pg_backend_pid()"))).scalar_one() != ro_pid
        await c.execute(write)
