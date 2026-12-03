"""Lifespan per role, readiness and shutdown (04-state-storage §3.8, step S5).

Every test drives the real ``create_app()`` lifespan and the real probes in
``routes/health.py``. Multi-process behaviour (ticks claimed once across
instances, the worker role, sample seeding) is in ``pg/test_lifespan_pg.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select

from mate.api import shutdown
from mate.api.db import schema_gate
from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import PodHeartbeat
from mate.api.instance import instance_id
from mate.api.routes import health

from .conftest import _override_current_user_for_tests, stamp_image_head


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    """Set env vars for this test and re-read the cached settings (both undone after)."""
    from mate.api import config

    def _set(**values: str) -> None:
        for k, v in values.items():
            monkeypatch.setenv(k, v)
        config.get_settings.cache_clear()

    yield _set
    monkeypatch.undo()
    config.get_settings.cache_clear()


def _app() -> FastAPI:
    from mate.api.main import create_app

    app = create_app()
    _override_current_user_for_tests(app)
    return app


async def _get(app: FastAPI, path: str) -> Response:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        return await c.get(path)


async def _until(pred: Callable[[], Any], what: str, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not await pred():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"timed out waiting for {what}")
        await asyncio.sleep(0.02)


@contextlib.asynccontextmanager
async def _lifespan_in_background(app: FastAPI) -> AsyncIterator[asyncio.Event]:
    """Run the lifespan in a task; yields an event set once startup finished."""
    started, stop = asyncio.Event(), asyncio.Event()

    async def run() -> None:
        async with app.router.lifespan_context(app):
            started.set()
            await stop.wait()

    task = asyncio.create_task(run())
    try:
        yield started
    finally:
        stop.set()
        if not started.is_set():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _start_and_stop(app: FastAPI, timeout_s: float = 30.0) -> None:
    """Run the lifespan up and down, bounded: a startup that should fail but waits
    instead (for the DB, for the schema) fails the test rather than hanging it."""

    async def cycle() -> None:
        async with app.router.lifespan_context(app):
            pass

    await asyncio.wait_for(cycle(), timeout_s)


# --------------------------------------------------------------------------- #
# Readiness: schema gate, registered checks, shutdown
# --------------------------------------------------------------------------- #


@pytest.fixture
def fast_schema_gate(monkeypatch: pytest.MonkeyPatch, _sync_engine: Any) -> Iterator[Any]:
    """Re-read the revision every 20 ms; put the session DB back at head afterwards."""
    monkeypatch.setattr(schema_gate, "POLL_S", 0.02)
    try:
        yield _sync_engine
    finally:
        stamp_image_head(_sync_engine)


async def test_ready_false_until_schema_at_image_head(
    fast_schema_gate: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pod that starts before the migrate Job finished (DB one revision behind this
    image) must not become ready, nor start serving work, until the DB is at head."""
    (head,) = schema_gate.image_heads()
    previous = schema_gate.script_directory().get_revision(head).down_revision
    assert isinstance(previous, str)
    stamp_image_head(fast_schema_gate, [previous])
    reads = 0
    real_read = schema_gate.read_db_revisions

    async def counting_read(engine: Any = None) -> list[str]:
        nonlocal reads
        reads += 1
        return await real_read(engine)

    monkeypatch.setattr(schema_gate, "read_db_revisions", counting_read)
    app = _app()
    async with _lifespan_in_background(app) as started:

        async def gate_polled_a_few_times() -> bool:
            return reads >= 5

        await _until(gate_polled_a_few_times, "the gate to re-read the revision")
        resp = await _get(app, "/health/ready")
        assert resp.status_code == 503, resp.text
        assert {"starting", "schema"} <= set(resp.json()["failing"])
        assert not started.is_set()
        # Liveness is not readiness: a pod waiting for the Job must not be restarted.
        assert (await _get(app, "/health/live")).status_code == 200

        stamp_image_head(fast_schema_gate)  # the migrate Job finished

        async def ready() -> bool:
            return (await _get(app, "/health/ready")).status_code == 200

        await _until(ready, "ready once the DB is at head")
        assert started.is_set()
        body = (await _get(app, "/health/ready")).json()
        assert body["status"] == "ready" and body["role"] == "all"


async def test_ready_true_when_schema_ahead_of_image(fast_schema_gate: Any) -> None:
    """During a rollout the old pods (N-1) see the new release's revision, unknown to
    their scripts: expand/contract keeps it compatible, so they stay ready."""
    stamp_image_head(fast_schema_gate, ["9999_from_a_newer_release"])
    app = _app()
    async with _lifespan_in_background(app) as started:
        await asyncio.wait_for(started.wait(), 30)
        resp = await _get(app, "/health/ready")
        assert resp.status_code == 200, resp.text


async def test_schema_gate_gives_up_after_schema_wait(
    fast_schema_gate: Any, env: Callable[..., None]
) -> None:
    """The gate is bounded (SCHEMA_WAIT_S): a DB that never reaches head fails startup
    instead of leaving a pod forever not ready without a log line."""
    (head,) = schema_gate.image_heads()
    previous = schema_gate.script_directory().get_revision(head).down_revision
    assert isinstance(previous, str)
    stamp_image_head(fast_schema_gate, [previous])
    env(SCHEMA_WAIT_S="0.2")
    app = _app()
    with pytest.raises(schema_gate.SchemaGateTimeoutError, match="behind"):
        await _start_and_stop(app)


async def test_ready_503_when_a_registered_check_fails(client: AsyncClient) -> None:
    """Checks other components register (worker draining / fenced, J3/J9) gate
    readiness and liveness; a check that raises counts as failing."""
    assert (await client.get("/health/ready")).status_code == 200
    draining = False
    health.register_readiness("worker.draining", lambda: not draining)

    def broken() -> bool:
        raise RuntimeError("probe bug")

    assert (await client.get("/health/ready")).status_code == 200
    draining = True
    resp = await client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.json()["failing"] == ["worker.draining"]
    draining = False
    assert (await client.get("/health/ready")).status_code == 200

    health.register_readiness("broken", broken)
    resp = await client.get("/health/ready")
    assert resp.status_code == 503 and resp.json()["failing"] == ["broken"]

    stalled = True
    health.register_liveness("claim_loop", lambda: not stalled)
    live = await client.get("/health/live")
    assert live.status_code == 503 and live.json()["failing"] == ["claim_loop"]
    stalled = False
    assert (await client.get("/health/live")).status_code == 200


async def test_registered_checks_do_not_survive_the_lifespan() -> None:
    """A check registered by one app lifetime (a component that is gone) must not keep
    the next one unready."""
    app = _app()
    async with app.router.lifespan_context(app):
        health.register_readiness("gone", lambda: False)
        assert (await _get(app, "/health/ready")).status_code == 503
    async with app.router.lifespan_context(app):
        assert (await _get(app, "/health/ready")).status_code == 200


async def test_ready_returns_503_when_shutting_down(client: AsyncClient) -> None:
    """From SIGTERM on (mark_shutting_down) the pod leaves the Service endpoints while
    uvicorn drains (03-bus §3.9); liveness stays 200 or k8s would kill the drain."""
    assert (await client.get("/health/ready")).status_code == 200
    try:
        shutdown.mark_shutting_down()
        resp = await client.get("/health/ready")
        assert resp.status_code == 503
        assert resp.json()["failing"] == ["shutting_down"]
        assert (await client.get("/health/live")).status_code == 200
        assert (await client.get("/health")).status_code == 200
    finally:
        shutdown._signalled, shutdown._since = False, None  # pyright: ignore[reportPrivateUsage]


async def test_not_ready_after_lifespan_teardown() -> None:
    app = _app()
    async with app.router.lifespan_context(app):
        assert (await _get(app, "/health/ready")).status_code == 200
    assert (await _get(app, "/health/ready")).status_code == 503


# --------------------------------------------------------------------------- #
# Startup refusals (04 §3.8.1)
# --------------------------------------------------------------------------- #

_PG_URL = "postgresql+asyncpg://mate:x@127.0.0.1:1/mate"  # never connected to


async def test_upload_enabled_with_multi_role_refuses_start(env: Callable[..., None]) -> None:
    """Uploaded modules are files on one pod's disk and the loader's locks are
    process-local: with api/worker pods, upload must refuse to start, loudly."""
    from mate.api.main import StartupRefusedError

    env(
        MATE_ROLE="api",
        MODULE_UPLOAD_ENABLED="true",
        STORAGE_MODE="s3",
        BUS_BACKEND="postgres",
        DATABASE_URL=_PG_URL,
        SCHEMA_WAIT_S="1",
    )
    app = _app()
    with pytest.raises(StartupRefusedError) as info:
        await _start_and_stop(app)
    assert "MODULE_UPLOAD_ENABLED" in str(info.value)
    assert ";" not in str(info.value)  # the only reason


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        pytest.param({"STORAGE_MODE": "local"}, "STORAGE_MODE=local", id="local-storage"),
        pytest.param({"DATABASE_URL": "sqlite+aiosqlite:///:memory:"}, "PostgreSQL", id="sqlite"),
        pytest.param({"BUS_BACKEND": "auto"}, "BUS_BACKEND=postgres", id="inprocess-bus"),
    ],
)
async def test_multi_role_refuses_unshared_storage_or_database(
    env: Callable[..., None], overrides: dict[str, str], reason: str
) -> None:
    """Local storage, SQLite and the in-process bus cannot be shared between pods:
    a worker or api role on them would silently split the data or the events."""
    from mate.api.main import StartupRefusedError

    base = {
        "MATE_ROLE": "worker",
        "MODULE_UPLOAD_ENABLED": "false",
        "STORAGE_MODE": "s3",
        "BUS_BACKEND": "postgres",
        "SCHEMA_WAIT_S": "1",
    }
    env(**{**base, "DATABASE_URL": _PG_URL, **overrides})
    app = _app()
    with pytest.raises(StartupRefusedError, match=reason):
        await _start_and_stop(app)


# --------------------------------------------------------------------------- #
# Shutdown: backup gate, heartbeat
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("in_app", [False, True], ids=["off", "on"])
async def test_no_pg_dump_on_shutdown_when_in_app_backup_off(
    env: Callable[..., None], monkeypatch: pytest.MonkeyPatch, in_app: bool
) -> None:
    """DB_BACKUP_IN_APP=false (k8s): neither the shutdown dump nor the hourly backup
    tick exists, so no pod runs pg_dump on every rollout. On (VM) both stay."""
    from mate.api import main
    from mate.api.coord.ticks import get_tick_scheduler
    from mate.api.storage import db_backup

    env(DB_BACKUP_IN_APP="true" if in_app else "false")
    dumps: list[str] = []
    monkeypatch.setattr(main, "backup_sync", lambda: dumps.append("dump") or True)
    app = _app()
    async with app.router.lifespan_context(app):
        assert ("db_backup.in_app" in get_tick_scheduler().names) is in_app
        assert dumps == []
    assert dumps == (["dump"] if in_app else [])
    # Never a dump per api/worker pod, even with the in-app backup on.
    monkeypatch.setattr(main.get_settings(), "role", "api")
    assert db_backup.shutdown_backup_enabled() is False


async def test_in_app_backup_does_not_run_at_boot_on_a_fresh_database(
    env: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A VM booted on a fresh or recreated metadata DB (before `db_backup restore`)
    must not upload that empty schema over the only S3 snapshot: the first backup
    is one interval after boot, as with the hourly loop it replaced."""
    from mate.api import main
    from mate.api.coord.ticks import get_tick_scheduler
    from mate.api.db.models import SchedulerTick

    env(DB_BACKUP_IN_APP="true")
    runs: list[str] = []

    async def _backup() -> None:
        runs.append("backup")

    monkeypatch.setattr(main, "backup_tick", _backup)
    app = _app()
    async with app.router.lifespan_context(app):
        await get_tick_scheduler().poll_once()
        async with get_sessionmaker()() as s:
            row = (
                await s.execute(
                    select(SchedulerTick).where(SchedulerTick.name == "db_backup.in_app")
                )
            ).scalar_one()
        assert row.run_count == 0
        assert runs == []


async def test_heartbeat_row_lives_while_running_and_is_deleted_on_shutdown() -> None:
    """Admin → System lists pods from pod_heartbeats: a running pod has its row from
    startup on, a cleanly stopped one is gone at once (not after the 1 h retention)."""

    async def row() -> PodHeartbeat | None:
        async with get_sessionmaker()() as s:
            return (
                await s.execute(select(PodHeartbeat).where(PodHeartbeat.pod_id == instance_id()))
            ).scalar_one_or_none()

    app = _app()
    async with app.router.lifespan_context(app):
        beat = await row()
        assert beat is not None
        assert (beat.role, beat.version) == ("all", "dev")
    assert await row() is None
