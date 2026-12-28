"""The database or Keycloak goes away for a while and comes back: no work is lost, nobody
is told something wrong, and nobody has to restart the API."""

from __future__ import annotations

import asyncio
import errno
import socket
import time
from typing import Any
from uuid import uuid4

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError

from mate.api.auth import jwks
from mate.api.config import get_settings
from mate.api.db.engine import get_sessionmaker, is_database_away
from mate.api.db.models import Job
from mate.api.events.bus import EventBus
from mate.api.jobs import runtime as runtime_module
from mate.api.jobs.runtime import JobRuntime

from . import auth_support
from .conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio

REFUSED = ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")


def _not_writable() -> PermissionError:
    """What a write into a folder of another system user raises."""
    path = get_settings().data_dir / "users" / "u" / "kpis.json"
    return PermissionError(errno.EACCES, "Permission denied", str(path))


async def test_jobs_wait_for_the_database_instead_of_getting_lost(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = get_sessionmaker()
    away = False

    def sessions() -> Any:
        if away:
            raise REFUSED
        return real()

    monkeypatch.setattr(runtime_module, "get_sessionmaker", lambda: sessions)
    settings = get_settings().model_copy(update={"worker_concurrency": 1})
    rt = JobRuntime(settings=settings, bus=EventBus())
    started, go_on = asyncio.Event(), asyncio.Event()
    settled: list[str] = []

    async def works(handle: Any) -> None:
        started.set()
        await go_on.wait()
        if handle.payload.get("fails"):
            raise REFUSED

    async def unfinished(_session: Any, _payload: dict[str, Any], reason: str) -> None:
        settled.append(reason)

    rt.register("test.outage", works, on_unfinished=unfinished)

    async def submit(**payload: Any) -> str:
        return await rt.submit(
            type_="test.outage", user_id=TEST_USER_ID, title="t", payload=payload
        )

    async with rt.lifespan():
        ids = [await submit(fails=True), await submit(), await submit()]
        await asyncio.wait_for(started.wait(), 5)
        away = True
        go_on.set()
        await asyncio.sleep(0.2)
        away = False
        deadline = time.monotonic() + 15
        states: list[tuple[str, str | None]] = []
        while time.monotonic() < deadline:
            async with real() as session:
                jobs = [await session.get(Job, job_id) for job_id in ids]
            states = [(job.status, job.error) for job in jobs if job is not None]
            if all(status in ("completed", "failed") for status, _ in states):
                break
            await asyncio.sleep(0.05)

    assert [status for status, _ in states] == ["failed", "completed", "completed"]
    # The reason is a sentence for the user, and what the job was for is settled with it.
    assert "database was not reachable" in (states[0][1] or "")
    assert settled == [states[0][1]]


async def test_only_an_unreachable_database_counts_as_away() -> None:
    lost = OperationalError("select 1", {}, Exception("x"), connection_invalidated=True)
    wrong = OperationalError("select 1", {}, Exception("no such table: jobs"))
    for exc in (
        REFUSED,
        socket.gaierror(8, "db: name not known"),  # its container is stopped
        asyncpg.CannotConnectNowError("the database system is starting up"),
        OSError(errno.EHOSTUNREACH, "No route to host"),
        lost,
    ):
        assert is_database_away(exc), exc
    for exc in (wrong, FileNotFoundError("a.parquet"), OSError(errno.ENOSPC, "full"), ValueError()):
        assert not is_database_away(exc), exc


async def test_a_request_during_a_database_outage_gets_a_503_the_page_can_read(
    client: AsyncClient,
) -> None:
    from mate.api.db.session import _yield_session
    from mate.api.main import app

    failure: Exception = REFUSED

    async def session() -> Any:
        raise failure
        yield

    app.dependency_overrides[_yield_session] = session
    origin = get_settings().cors_origins[0]
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://testserver") as c:
            response = await c.get("/api/v1/event-logs", headers={"Origin": origin})
            assert response.status_code == 503
            assert "try again" in response.json()["detail"]
            assert response.headers["retry-after"] == "5"
            assert response.headers["access-control-allow-origin"] == origin
            failure = OSError(errno.ENOSPC, "No space left on device")
            response = await c.get("/api/v1/event-logs")
            assert response.status_code == 507
            assert "no storage left" in response.json()["detail"]
            failure = _not_writable()
            response = await c.get("/api/v1/event-logs")
            assert response.status_code == 507
            assert "may not write" in response.json()["detail"]
            assert "/kpis.json" not in response.text
            for bug in (FileNotFoundError("a bug, not an outage"), PermissionError("no rows")):
                failure = bug
                assert (await c.get("/api/v1/event-logs")).status_code == 500
    finally:
        del app.dependency_overrides[_yield_session]


async def test_a_job_that_cannot_store_its_result_names_no_server_path(
    client: AsyncClient,
) -> None:
    rt = JobRuntime(settings=get_settings(), bus=EventBus())

    async def works(_handle: Any) -> None:
        raise _not_writable()

    rt.register("test.not_writable", works)
    async with rt.lifespan():
        job_id = await rt.submit(
            type_="test.not_writable", user_id=TEST_USER_ID, title="t", payload={}
        )
        deadline = time.monotonic() + 15
        status, error = "", None
        while status != "failed" and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            async with get_sessionmaker()() as session:
                job = await session.get(Job, job_id)
                status, error = (job.status, job.error) if job is not None else ("", None)
    assert status == "failed"
    assert "may not write" in (error or "") and "/" not in (error or "")


async def test_people_stay_signed_in_while_keycloak_is_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from mate.api.auth.dependencies import verified_user

    up = True

    async def fetch() -> dict[str, Any]:
        if not up:
            raise REFUSED
        return auth_support.jwks()

    monkeypatch.setattr(jwks, "_fetch_jwks", fetch)
    jwks.reset_cache_for_tests()
    user = str(uuid4())
    known = auth_support.bearer(user)["Authorization"]
    try:
        assert (await verified_user(known))[0] == user
        up = False
        jwks._cache.fetched_at -= get_settings().keycloak_jwks_ttl_seconds + 1
        for _ in range(2):  # the failed refresh, then the pause after it
            assert (await verified_user(known))[0] == user
        # Expired is still expired, and a key nobody can check is not "signed out".
        old = auth_support.bearer(user, exp=int(time.time()) - 60)["Authorization"]
        with pytest.raises(HTTPException) as expired:
            await verified_user(old)
        assert expired.value.status_code == 401
        with pytest.raises(HTTPException) as unknown:
            await verified_user(auth_support.bearer(user, kid="new")["Authorization"])
        assert unknown.value.status_code == 503
    finally:
        jwks.reset_cache_for_tests()
