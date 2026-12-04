"""Lazy module processing: a log is `ready` the moment it is parsed, and a module
computes for it only when something asks - or, if its manifest says `eager`, at import.

Drives the `ModuleProcessingCoordinator` end to end with real fixture modules:
`precompute_mod` (lazy - the default) and `eager_mod` (`precompute: eager`), both
subscribing to `log.imported` with a `@job`. Chained modules and ordering live in
`test_precompute_ordering.py`.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from .conftest import (
    TEST_USER_EMAIL,
    TEST_USER_ID,
    _override_current_user_for_tests,
    _seed_module_installs_for_test_user,
)

pytestmark = pytest.mark.pg_parity

FIXTURES = Path(__file__).parent / "fixtures"
IMPORT_JOB_TYPE = "event_log.import"


# --------------------------------------------------------------------------- #
# Harness
# --------------------------------------------------------------------------- #


@contextlib.asynccontextmanager
async def mods_client(
    tmp_path: Path, *mods: str, admin: bool = False
) -> AsyncIterator[AsyncClient]:
    """App with the named fixture modules loaded as defaults and owned by the test user."""
    for name in mods:
        shutil.copytree(FIXTURES / "modules" / name, tmp_path / "modules" / name)

    prev_modules = os.environ.get("MODULES_DIR")
    os.environ["MODULES_DIR"] = str(tmp_path / "modules")

    from mate.api import config as cfg

    cfg.get_settings.cache_clear()
    shutil.rmtree(cfg.get_settings().uploaded_modules_dir, ignore_errors=True)

    try:
        from mate.api.main import create_app

        app = create_app()
        _override_current_user_for_tests(app)
        if admin:
            from mate.api.auth.dependencies import CurrentUser, get_current_user

            admin_user = CurrentUser(
                id=TEST_USER_ID,
                email=TEST_USER_EMAIL,
                preferred_username="test",
                name="Test User",
                roles=("user", "admin"),
            )

            async def _admin_user() -> CurrentUser:
                return admin_user

            app.dependency_overrides[get_current_user] = _admin_user
        transport = ASGITransport(app=app)
        async with (
            AsyncClient(transport=transport, base_url="http://testserver") as c,
            app.router.lifespan_context(app),
        ):
            await _seed_module_installs_for_test_user()
            yield c
    finally:
        if prev_modules is None:
            os.environ.pop("MODULES_DIR", None)
        else:
            os.environ["MODULES_DIR"] = prev_modules
        cfg.get_settings.cache_clear()


async def wait_until(
    check: Callable[[], Awaitable[Any]], *, timeout: float = 20.0, what: str = "condition"
) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if await check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out after {timeout:g}s waiting for {what}")


async def import_sample(c: AsyncClient, name: str = "lazy-test") -> str:
    """Import `sample.csv` and return its log id once it is `ready`."""
    with (FIXTURES / "sample.csv").open("rb") as f:
        resp = await c.post(
            "/api/v1/event-logs",
            files={"file": ("sample.csv", f, "text/csv")},
            data={"name": name},
        )
    assert resp.status_code == 202, resp.text
    log_id = resp.json()["log_id"]

    async def _ready() -> bool:
        detail = (await c.get(f"/api/v1/event-logs/{log_id}")).json()
        assert detail["status"] != "failed", detail.get("error")
        return detail["status"] == "ready"

    await wait_until(_ready, what="the import to finish")
    return log_id


async def module_jobs(log_id: str, module_id: str) -> list[Any]:
    """Every `Job` row of `module_id` for `log_id`, oldest first."""
    from sqlalchemy import select

    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job

    async with get_sessionmaker()() as session:
        rows = (
            (
                await session.execute(
                    select(Job).where(Job.module_id == module_id).order_by(Job.created_at, Job.id)
                )
            )
            .scalars()
            .all()
        )
    return [j for j in rows if (j.payload_json or {}).get("log_id") == log_id]


async def import_job(log_id: str) -> Any:
    from sqlalchemy import select

    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job

    async with get_sessionmaker()() as session:
        rows = (
            (await session.execute(select(Job).where(Job.type == IMPORT_JOB_TYPE))).scalars().all()
        )
    return next(j for j in rows if (j.payload_json or {}).get("log_id") == log_id)


async def run_row(log_id: str, module_id: str) -> Any:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import LogModuleRun

    async with get_sessionmaker()() as session:
        return await session.get(LogModuleRun, (log_id, module_id))


async def set_run(log_id: str, module_id: str, **fields: Any) -> None:
    """Upsert a run row for the log's *current* revision (unless overridden)."""
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import EventLog, LogModuleRun

    async with get_sessionmaker()() as session:
        log_row = await session.get(EventLog, log_id)
        assert log_row is not None
        row = await session.get(LogModuleRun, (log_id, module_id))
        if row is None:
            row = LogModuleRun(log_id=log_id, module_id=module_id, user_id=TEST_USER_ID)
            session.add(row)
        row.status = "queued"
        row.data_revision = log_row.data_revision
        for key, value in fields.items():
            setattr(row, key, value)
        await session.commit()


async def state(log_id: str, module_id: str) -> str:
    from mate.api.modules.processing import get_coordinator

    coordinator = get_coordinator()
    assert coordinator is not None
    states = await coordinator.list_states(TEST_USER_ID, log_id)
    return next(s.status for s in states if s.module_id == module_id)


async def data_revision(log_id: str) -> int:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import EventLog

    async with get_sessionmaker()() as session:
        row = await session.get(EventLog, log_id)
        assert row is not None
        return int(row.data_revision)


def coordinator_or_fail() -> Any:
    from mate.api.modules.processing import get_coordinator

    coordinator = get_coordinator()
    assert coordinator is not None
    return coordinator


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #


def _row(status: str, revision: int = 1, version: str | None = "1.0.0", job: str | None = "j"):
    from mate.api.modules.processing import _Row

    return _Row(
        status=status,
        job_id=job,
        data_revision=revision,
        module_version=version,
        error=None,
        finished_at=None,
    )


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (None, "idle"),
        (_row("ready"), "ready"),
        (_row("ready", revision=0), "stale"),  # the data moved on
        (_row("ready", version="0.9.0"), "stale"),  # the module was upgraded
        (_row("ready", version=None), "ready"),  # backfilled row: version unknown
        (_row("failed"), "failed"),
        (_row("failed", revision=0), "stale"),  # a failure before the data changed
        (_row("cancelled"), "cancelled"),
        (_row("queued", revision=0), "queued"),  # in flight is reported as such
        (_row("running", revision=0), "running"),
    ],
)
def test_derive_status(row: Any, expected: str) -> None:
    from mate.api.modules.processing import _derive

    assert _derive(row, 1, "1.0.0") == expected


def test_waiting_row_has_no_job() -> None:
    assert _row("queued", job=None).waiting is True
    assert _row("queued", job="j1").waiting is False
    assert _row("ready", job=None).waiting is False


@pytest.mark.parametrize(
    ("mode", "used", "allow_eager", "expected"),
    [
        ("lazy", False, True, False),  # never opened, not eager: stays lazy
        ("eager", False, True, True),  # eager, first import
        ("eager", False, False, False),  # eager but only a refilter: not woken
        ("lazy", True, False, True),  # used on the log: refreshed
        (None, True, False, True),  # chained module (no import mode) already used
        (None, False, True, False),
    ],
)
def test_auto_run_rule(mode: str | None, used: bool, allow_eager: bool, expected: bool) -> None:
    from mate.api.modules.processing import _auto_run

    assert _auto_run(mode=mode, in_working_set=used, allow_eager=allow_eager) is expected


# --------------------------------------------------------------------------- #
# Import
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_import_is_ready_at_once_and_only_eager_modules_run(tmp_path: Path) -> None:
    async with mods_client(tmp_path, "precompute_mod", "eager_mod") as c:
        log_id = await import_sample(c)
        assert (await data_revision(log_id)) >= 1

        # The eager module runs in the background, grouped under the import job.
        async def _eager_started() -> bool:
            return bool(await module_jobs(log_id, "eager_mod"))

        await wait_until(_eager_started, what="the eager module's job")
        [eager_job] = await module_jobs(log_id, "eager_mod")
        assert eager_job.parent_job_id == (await import_job(log_id)).id

        # The lazy module costs nothing: no job, no run row, state `idle`.
        await asyncio.sleep(0.3)
        assert await module_jobs(log_id, "precompute_mod") == []
        assert await run_row(log_id, "precompute_mod") is None

        states = {
            s.module_id: s for s in await coordinator_or_fail().list_states(TEST_USER_ID, log_id)
        }
        assert states["precompute_mod"].status == "idle"
        assert states["precompute_mod"].precompute == "lazy"
        assert states["eager_mod"].precompute == "eager"

        async def _eager_ready() -> bool:
            return await state(log_id, "eager_mod") == "ready"

        await wait_until(_eager_ready, what="the eager run to finish")


@pytest.mark.asyncio
async def test_disabled_eager_module_does_not_run_on_import(tmp_path: Path) -> None:
    async with mods_client(tmp_path, "eager_mod") as c:
        resp = await c.put(
            "/api/v1/modules/eager_mod/config", json={"config": {}, "enabled": False}
        )
        assert resp.status_code == 200, resp.text

        log_id = await import_sample(c)
        await asyncio.sleep(0.4)
        assert await module_jobs(log_id, "eager_mod") == []

        await c.put("/api/v1/modules/eager_mod/config", json={"config": {}, "enabled": True})


@pytest.mark.asyncio
async def test_import_without_subscriber_is_ready_immediately(client: AsyncClient) -> None:
    """No module with an import-time precompute installed (the default test client loads
    none) - the import is `ready` as soon as the parse completes."""
    log_id = await import_sample(client, "No-subscriber")
    detail = (await client.get(f"/api/v1/event-logs/{log_id}")).json()
    assert detail["status"] == "ready"


# --------------------------------------------------------------------------- #
# Admin override
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_admin_override_makes_a_lazy_module_eager(tmp_path: Path) -> None:
    async with mods_client(tmp_path, "precompute_mod", "sample_mod", admin=True) as c:
        rows = {r["id"]: r for r in (await c.get("/api/v1/admin/modules")).json()}
        assert rows["precompute_mod"]["precompute"] == {
            "manifest": "lazy",
            "effective": "lazy",
            "overridden": False,
        }
        # A module with no import-time precompute has nothing to switch.
        assert rows["sample_mod"]["precompute"] is None
        refused = await c.put("/api/v1/admin/modules/sample_mod/precompute", json={"mode": "eager"})
        assert refused.status_code == 400

        resp = await c.put(
            "/api/v1/admin/modules/precompute_mod/precompute", json={"mode": "eager"}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["precompute"] == {
            "manifest": "lazy",
            "effective": "eager",
            "overridden": True,
        }

        log_id = await import_sample(c)

        async def _started() -> bool:
            return bool(await module_jobs(log_id, "precompute_mod"))

        await wait_until(_started, what="the overridden module's job")

        # Choosing the manifest's own value clears the override rather than storing it.
        back = await c.put("/api/v1/admin/modules/precompute_mod/precompute", json={"mode": "lazy"})
        assert back.json()["precompute"]["overridden"] is False


# --------------------------------------------------------------------------- #
# On use
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_ensure_runs_a_lazy_module_once_even_when_called_concurrently(
    tmp_path: Path,
) -> None:
    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)
        coordinator = coordinator_or_fail()

        first, second = await asyncio.gather(
            coordinator.ensure(TEST_USER_ID, log_id, "precompute_mod"),
            coordinator.ensure(TEST_USER_ID, log_id, "precompute_mod"),
        )
        assert first[0].job_id is not None
        assert first[0].job_id == second[0].job_id
        assert len(await module_jobs(log_id, "precompute_mod")) == 1

        async def _ready() -> bool:
            return await state(log_id, "precompute_mod") == "ready"

        await wait_until(_ready, what="the run to finish")

        # A finished, fresh result is never recomputed - not even with `force`.
        again = await coordinator.ensure(TEST_USER_ID, log_id, "precompute_mod", force=True)
        assert again[0].status == "ready"
        assert len(await module_jobs(log_id, "precompute_mod")) == 1


@pytest.mark.asyncio
async def test_failed_run_is_not_retried_unless_forced_nor_refreshed(tmp_path: Path) -> None:
    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)
        coordinator = coordinator_or_fail()
        await set_run(log_id, "precompute_mod", status="failed", error="boom")

        # Opening the module again does not loop on a failure...
        [failed] = await coordinator.ensure(TEST_USER_ID, log_id, "precompute_mod")
        assert (failed.status, failed.error) == ("failed", "boom")
        assert await module_jobs(log_id, "precompute_mod") == []

        # ...and a committed filter leaves it alone (it is not in the working set).
        resp = await c.put(
            "/api/v1/event-logs/" + log_id + "/active-filter",
            json={"filter": [{"field": "activity", "op": "equals", "value": "register order"}]},
        )
        assert resp.status_code == 200, resp.text
        await asyncio.sleep(0.4)
        assert await module_jobs(log_id, "precompute_mod") == []

        # An explicit retry does run it.
        [retry] = await coordinator.ensure(TEST_USER_ID, log_id, "precompute_mod", force=True)
        assert retry.job_id is not None

        async def _ready() -> bool:
            return await state(log_id, "precompute_mod") == "ready"

        await wait_until(_ready, what="the retried run to finish")


# --------------------------------------------------------------------------- #
# Data changes
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_filter_commit_refreshes_only_modules_already_used(tmp_path: Path) -> None:
    from mate.api.modules.cache import ResultCache

    async with mods_client(tmp_path, "precompute_mod", "eager_mod") as c:
        log_id = await import_sample(c)

        async def _eager_ready() -> bool:
            return await state(log_id, "eager_mod") == "ready"

        await wait_until(_eager_ready, what="the eager run to finish")
        revision_before = await data_revision(log_id)
        sentinel = ResultCache(log_id, "eager_mod", TEST_USER_ID).dir / "left-over.json"
        sentinel.write_text("{}")

        resp = await c.put(
            f"/api/v1/event-logs/{log_id}/active-filter",
            json={"filter": [{"field": "activity", "op": "equals", "value": "register order"}]},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["modules_retriggered"] is True
        assert await data_revision(log_id) == revision_before + 1

        # The used module recomputes against the new data, from an emptied cache...
        async def _refreshed() -> bool:
            row = await run_row(log_id, "eager_mod")
            return (
                row is not None
                and row.status == "ready"
                and row.data_revision == revision_before + 1
            )

        await wait_until(_refreshed, what="the used module to refresh")
        assert len(await module_jobs(log_id, "eager_mod")) == 2
        assert not sentinel.exists()

        # ...and the module nobody opened stays lazy.
        assert await module_jobs(log_id, "precompute_mod") == []
        assert await state(log_id, "precompute_mod") == "idle"


@pytest.mark.asyncio
async def test_cell_edit_makes_runs_stale_then_refreshes_after_the_debounce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mate.api.modules import processing

    monkeypatch.setattr(processing, "REFRESH_DELAY_S", 0.6)
    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)
        await coordinator_or_fail().ensure(TEST_USER_ID, log_id, "precompute_mod")

        async def _ready() -> bool:
            return await state(log_id, "precompute_mod") == "ready"

        await wait_until(_ready, what="the first run to finish")
        revision_before = await data_revision(log_id)

        resp = await c.patch(
            f"/api/v1/event-logs/{log_id}/events/0", json={"field": "resource", "value": "carol"}
        )
        assert resp.status_code == 200, resp.text
        assert await data_revision(log_id) == revision_before + 1
        # Immediately after the edit the result is known to be out of date...
        assert await state(log_id, "precompute_mod") == "stale"

        # ...and once the edits go quiet the used module is refreshed on its own.
        async def _refreshed() -> bool:
            row = await run_row(log_id, "precompute_mod")
            return (
                row is not None
                and row.status == "ready"
                and row.data_revision == revision_before + 1
            )

        await wait_until(_refreshed, what="the debounced refresh")
        assert len(await module_jobs(log_id, "precompute_mod")) == 2


# --------------------------------------------------------------------------- #
# Job completion + restart
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_terminal_event_of_a_superseded_job_is_ignored(tmp_path: Path) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job
    from mate.api.uuid7 import uuid7_str

    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)
        await coordinator_or_fail().ensure(TEST_USER_ID, log_id, "precompute_mod")

        async def _ready() -> bool:
            return await state(log_id, "precompute_mod") == "ready"

        await wait_until(_ready, what="the run to finish")
        current = (await run_row(log_id, "precompute_mod")).job_id

        # A job the row no longer points at (it was superseded) reports a failure late.
        stale_id = uuid7_str()
        async with get_sessionmaker()() as session:
            session.add(
                Job(
                    id=stale_id,
                    user_id=TEST_USER_ID,
                    type="module.precompute_mod.event.log_imported",
                    title="old",
                    module_id="precompute_mod",
                    payload_json={"log_id": log_id},
                    status="failed",
                    error="late",
                )
            )
            await session.commit()
        await coordinator_or_fail().on_terminal_job({"id": stale_id})

        row = await run_row(log_id, "precompute_mod")
        assert (row.status, row.job_id, row.error) == ("ready", current, None)


async def test_a_step_that_fails_after_its_caller_was_cancelled_still_raises_the_cancel() -> None:
    """The caller's cancel must survive a failing protected step. The processing
    loop catches a re-run's errors and carries on, so a cancel swallowed here kept
    the loop alive and shutdown's ``await`` on it hung."""
    from mate.api.modules.processing import _to_completion

    started, fail = asyncio.Event(), asyncio.Event()

    async def step() -> None:
        started.set()
        await fail.wait()
        raise RuntimeError("db is locked")

    caller = asyncio.ensure_future(_to_completion(step()))
    await started.wait()
    caller.cancel()
    await asyncio.sleep(0)  # the cancel lands while the step still runs
    assert not caller.done()
    fail.set()
    with pytest.raises(asyncio.CancelledError):
        await caller


@pytest.mark.asyncio
async def test_a_cancel_right_after_submit_still_records_the_job_on_its_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller of a re-run is cancelled the moment its job is committed to the
    queue (shutdown cancelling the processing loop inside `_release_waiters`,
    `coordinator.stop()` cancelling a release). The run still records that job:
    otherwise it runs unseen, and the next ensure clears the cache under it and
    submits a second one."""
    from mate.api.modules.loader import get_module_loader

    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)
        coordinator = coordinator_or_fail()
        await coordinator.ensure(TEST_USER_ID, log_id, "precompute_mod")

        async def _ready() -> bool:
            return await state(log_id, "precompute_mod") == "ready"

        await wait_until(_ready, what="the first run to finish")
        first = (await run_row(log_id, "precompute_mod")).job_id
        await set_run(log_id, "precompute_mod", status="ready", job_id=first, data_revision=-1)

        rt = get_module_loader().runtime
        submit = rt.submit
        submitted: list[str] = []
        caller: list[asyncio.Task[Any]] = []

        async def _submit_then_cancel_caller(*args: Any, **kwargs: Any) -> str:
            job_id = await submit(*args, **kwargs)  # committed to the queue
            submitted.append(job_id)
            caller[0].cancel()
            return job_id

        with monkeypatch.context() as m:
            m.setattr(rt, "submit", _submit_then_cancel_caller)
            caller.append(
                asyncio.create_task(coordinator.ensure(TEST_USER_ID, log_id, "precompute_mod"))
            )
            with pytest.raises(asyncio.CancelledError):
                await caller[0]
        [rerun] = submitted
        assert (await run_row(log_id, "precompute_mod")).job_id == rerun

        # Queued, running or done: the next ensure leaves it be.
        marker = _cache_marker(log_id, "precompute_mod")
        await coordinator.ensure(TEST_USER_ID, log_id, "precompute_mod")
        assert marker.exists()
        assert [j.id for j in await module_jobs(log_id, "precompute_mod")] == [first, rerun]
        await wait_until(_ready, what="the re-run to finish")
        assert (await run_row(log_id, "precompute_mod")).job_id == rerun


@pytest.mark.asyncio
async def test_reconcile_boot_restarts_a_run_whose_job_was_lost(tmp_path: Path) -> None:
    from mate.api.uuid7 import uuid7_str

    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)
        lost = uuid7_str()  # a queued job the crash took with the in-memory queue
        await set_run(log_id, "precompute_mod", status="queued", job_id=lost)

        await coordinator_or_fail().reconcile_boot()

        row = await run_row(log_id, "precompute_mod")
        assert row.job_id not in (None, lost)

        async def _ready() -> bool:
            return await state(log_id, "precompute_mod") == "ready"

        await wait_until(_ready, what="the restarted run to finish")


@pytest.mark.asyncio
async def test_reconcile_boot_takes_the_outcome_of_a_job_that_finished_while_down(
    tmp_path: Path,
) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job
    from mate.api.uuid7 import uuid7_str

    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)
        done = uuid7_str()
        async with get_sessionmaker()() as session:
            session.add(
                Job(
                    id=done,
                    user_id=TEST_USER_ID,
                    type="module.precompute_mod.event.log_imported",
                    title="finished offline",
                    module_id="precompute_mod",
                    payload_json={"log_id": log_id},
                    status="completed",
                )
            )
            await session.commit()
        await set_run(log_id, "precompute_mod", status="running", job_id=done)

        await coordinator_or_fail().reconcile_boot()

        row = await run_row(log_id, "precompute_mod")
        assert (row.status, row.job_id) == ("ready", done)
        assert len(await module_jobs(log_id, "precompute_mod")) == 1  # nothing resubmitted


@pytest.mark.asyncio
async def test_aborted_boot_leaves_a_dead_owners_run_for_the_next_boot_to_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pod restarts while a dead worker's precompute job is still `running`, but
    its startup aborts (a MODULES_REQUIRED module is missing). It must not have
    settled that job: a job the boot sweep made terminal is invisible to every later
    sweep, and with no module-processing loop yet nothing would settle its run. The
    next pod boots beside another live worker (so no boot reconcile): its own boot
    sweep fails the job and the run ends `failed` instead of spinning forever.
    On SQLite (one process, no other live worker) the boot reconcile restarts it."""
    import uuid

    from sqlalchemy import delete, select

    from mate.api.config import get_settings
    from mate.api.db.dialect import db_utcnow, is_postgres
    from mate.api.db.engine import get_engine, get_sessionmaker
    from mate.api.db.models import Job, JobWorker
    from mate.api.main import create_app
    from mate.api.modules.loader import ModulesRequiredError

    async with mods_client(tmp_path / "boot-0", "precompute_mod") as c:
        log_id = await import_sample(c)

    on_pg = is_postgres(get_engine())
    dead, live = f"dead-{uuid.uuid4().hex[:8]}", f"live-{uuid.uuid4().hex[:8]}"
    job_id = str(uuid.uuid4())

    def _worker(wid: str, seen: Any) -> JobWorker:
        return JobWorker(
            id=wid,
            pod=f"pod-of-{wid}",
            role="worker",
            started_at=seen,
            heartbeat_at=seen,
            concurrency=1,
            offload_slots=1,
            job_types=[],
            running_json=[],
        )

    async with get_sessionmaker()() as session:
        now = await session.scalar(select(db_utcnow(session)))
        assert now is not None
        ttl = get_settings().job_lease_ttl_seconds
        session.add(_worker(dead, now - timedelta(seconds=ttl + 5)))
        session.add(_worker(live, now))  # another worker pod, heartbeating
        session.add(
            Job(
                id=job_id,
                user_id=TEST_USER_ID,
                type="module.precompute_mod.event.log_imported",
                title="killed with its worker",
                module_id="precompute_mod",
                log_id=log_id,
                payload_json={"log_id": log_id},
                status="running",
                worker_id=dead,
                attempt=1,
            )
        )
        await session.commit()
    await set_run(log_id, "precompute_mod", status="running", job_id=job_id)
    try:
        monkeypatch.setenv("MODULES_DIR", str(tmp_path / "boot-0" / "modules"))
        monkeypatch.setenv("MODULES_REQUIRED", "no_such_module")
        get_settings.cache_clear()
        app = create_app()
        with pytest.raises(ModulesRequiredError):
            async with app.router.lifespan_context(app):
                pass
        assert (await _job_row(job_id)).status == "running"  # left for the next boot
        monkeypatch.delenv("MODULES_REQUIRED")

        async with mods_client(tmp_path / "boot-2", "precompute_mod"):
            if on_pg:
                row = await run_row(log_id, "precompute_mod")
                assert (row.status, row.job_id) == ("failed", job_id)
                assert row.error == "Worker terminated before job completed."
            else:

                async def _ready() -> bool:
                    return await state(log_id, "precompute_mod") == "ready"

                await wait_until(_ready, what="the reconciled run to finish")
                assert (await run_row(log_id, "precompute_mod")).job_id != job_id
            assert (await _job_row(job_id)).status == "failed"
    finally:
        async with get_sessionmaker()() as session:
            await session.execute(delete(Job).where(Job.id == job_id))
            await session.execute(delete(JobWorker).where(JobWorker.id.in_((dead, live))))
            await session.commit()


class _OtherWorker:
    """A second worker process's runtime (own engine, worker id, 2 s heartbeat) whose
    job of ``typ`` runs until cancelled and then takes until ``gate`` opens to
    stop - a live owner that is slow to stop. Its job is tagged with (log, module)
    as a precompute job of that module would be."""

    def __init__(self, typ: str) -> None:
        import uuid

        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from mate.api.config import get_settings
        from mate.api.events.bus import EventBus
        from mate.api.jobs.runtime import JobRuntime

        self.typ = typ
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self.exited = asyncio.Event()
        self.engine = create_async_engine(get_settings().database_url)
        self.rt = JobRuntime(
            get_settings().model_copy(update={"role": "worker", "job_heartbeat_seconds": 2}),
            bus=EventBus(),
            worker_id=f"other-{uuid.uuid4().hex[:8]}",
            sessionmaker=async_sessionmaker(self.engine, expire_on_commit=False),
        )
        self.rt.register(typ, self._run)

    async def _run(self, handle: Any) -> None:
        self.started.set()
        try:
            while True:
                await handle.progress(1)  # the cooperative cancel point
                await asyncio.sleep(0.02)
        except asyncio.CancelledError:
            while not self.gate.is_set():
                with contextlib.suppress(asyncio.CancelledError):
                    await self.gate.wait()
            raise
        finally:
            self.exited.set()

    async def start_job(self, log_id: str, module_id: str) -> str:
        from sqlalchemy import update

        from mate.api.db.engine import get_sessionmaker
        from mate.api.db.models import Job

        await self.rt.start()
        job_id = await self.rt.submit(
            type_=self.typ, user_id=TEST_USER_ID, title="old run", payload={"log_id": log_id}
        )
        await asyncio.wait_for(self.started.wait(), timeout=30)
        async with get_sessionmaker()() as session:
            await session.execute(update(Job).where(Job.id == job_id).values(module_id=module_id))
            await session.commit()
        return job_id

    async def close(self) -> None:
        from sqlalchemy import delete

        from mate.api.db.engine import get_sessionmaker
        from mate.api.db.models import Job

        self.gate.set()
        await self.rt.stop()
        await self.engine.dispose()
        async with get_sessionmaker()() as session:
            await session.execute(delete(Job).where(Job.type == self.typ))
            await session.commit()


async def _job_row(job_id: str) -> Any:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job

    async with get_sessionmaker()() as session:
        return await session.get(Job, job_id)


def _cache_marker(log_id: str, module_id: str) -> Path:
    from mate.api.modules.cache import ResultCache

    marker = ResultCache(log_id, module_id, TEST_USER_ID).dir / "old-output.json"
    marker.write_text("{}")
    return marker


@pytest.mark.asyncio
async def test_rerun_over_a_dead_owners_job_does_not_wait(tmp_path: Path) -> None:
    """The old job's worker was SIGKILLed: its heartbeat is older than the lease
    TTL, but no sweep has settled its row yet (still `running`). Its lease expired,
    so nothing can still write its output: re-running the stale run neither waits
    for it nor parks; a new job is submitted at once and finishes. (An owner silent
    for less than the TTL may be alive - a stalled heartbeat - and is waited for:
    `test_job_queue.py::test_wait_stopped_waits_for_a_silent_owner_until_its_lease_expired`.)"""
    import time
    import uuid

    from sqlalchemy import delete, select

    from mate.api.db.dialect import db_utcnow
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job, JobWorker
    from mate.api.jobs.runtime import get_job_runtime
    from mate.api.modules.processing import STOP_WAIT_S

    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)
        rt = get_job_runtime()
        age = rt.owner_dead_after_s() + 5
        dead, old = f"dead-{uuid.uuid4().hex[:8]}", str(uuid.uuid4())
        async with get_sessionmaker()() as session:
            now = await session.scalar(select(db_utcnow(session)))
            assert now is not None
            seen = now - timedelta(seconds=age)
            session.add(
                JobWorker(
                    id=dead,
                    pod="gone",
                    role="worker",
                    started_at=seen,
                    heartbeat_at=seen,
                    concurrency=1,
                    offload_slots=1,
                    job_types=[],
                    running_json=[],
                )
            )
            session.add(
                Job(
                    id=old,
                    user_id=TEST_USER_ID,
                    type="module.precompute_mod.event.log_imported",
                    title="killed with its worker",
                    module_id="precompute_mod",
                    log_id=log_id,
                    payload_json={"log_id": log_id},
                    status="running",
                    worker_id=dead,
                    attempt=1,
                )
            )
            await session.commit()
        try:
            await set_run(log_id, "precompute_mod", status="running", job_id=old, data_revision=-1)

            t0 = time.monotonic()
            [result] = await coordinator_or_fail().ensure(TEST_USER_ID, log_id, "precompute_mod")
            took = time.monotonic() - t0

            assert result.status == "queued" and result.job_id not in (None, old)
            assert took < STOP_WAIT_S, f"ensure waited {took:.1f}s for a dead owner's job"

            async def _ready() -> bool:
                return await state(log_id, "precompute_mod") == "ready"

            await wait_until(_ready, what="the new run to finish")
        finally:
            async with get_sessionmaker()() as session:
                await session.execute(delete(Job).where(Job.id == old))
                await session.execute(delete(JobWorker).where(JobWorker.id == dead))
                await session.commit()


@pytest.mark.asyncio
async def test_rerun_over_a_slow_live_owner_parks_then_runs_once_it_stopped(
    tmp_path: Path,
) -> None:
    """The old job runs on another live worker that takes long to stop. `ensure`
    gives it one short budget (cancel and kill together), then parks the run
    (`queued`, no job) and returns, leaving the cache alone; once the old job has
    stopped, the run is cleared, submitted and finishes."""
    import time
    import uuid

    from mate.api.modules.processing import STOP_WAIT_S

    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)
        other = _OtherWorker(f"test.slow.{uuid.uuid4().hex[:8]}")
        try:
            old = await other.start_job(log_id, "precompute_mod")
            await set_run(log_id, "precompute_mod", status="running", job_id=old, data_revision=-1)
            marker = _cache_marker(log_id, "precompute_mod")

            t0 = time.monotonic()
            [result] = await coordinator_or_fail().ensure(TEST_USER_ID, log_id, "precompute_mod")
            took = time.monotonic() - t0

            assert took < STOP_WAIT_S + 2, f"ensure held the request {took:.1f}s"
            assert (result.status, result.job_id) == ("queued", None)
            row = await run_row(log_id, "precompute_mod")
            assert (row.status, row.job_id) == ("queued", None)
            assert marker.exists(), "the cache was cleared while the old job still ran"
            assert (await _job_row(old)).status == "running"

            other.gate.set()

            async def _ready() -> bool:
                return await state(log_id, "precompute_mod") == "ready"

            await wait_until(_ready, what="the parked run to be released and finish")
            assert other.exited.is_set()
            assert (await _job_row(old)).status == "cancelled"
            assert not marker.exists()
            assert (await run_row(log_id, "precompute_mod")).job_id not in (None, old)
        finally:
            await other.close()


@pytest.mark.asyncio
async def test_rerun_leaves_other_jobs_of_the_module_on_the_log_alone(tmp_path: Path) -> None:
    """A job of the module on the same log that is not this run's (a user-started
    route job, say) keeps running when the stale run is re-run: it is neither
    cancelled nor waited for, and the new run is submitted at once."""
    import uuid

    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)
        other = _OtherWorker(f"test.slow.{uuid.uuid4().hex[:8]}")
        try:
            unrelated = await other.start_job(log_id, "precompute_mod")
            await set_run(log_id, "precompute_mod", status="ready", job_id=None, data_revision=-1)

            [result] = await coordinator_or_fail().ensure(TEST_USER_ID, log_id, "precompute_mod")

            assert result.status == "queued" and result.job_id not in (None, unrelated)
            job = await _job_row(unrelated)
            assert (job.status, job.cancel_requested_at) == ("running", None)

            async def _ready() -> bool:
                return await state(log_id, "precompute_mod") == "ready"

            await wait_until(_ready, what="the new run to finish")
            assert (await _job_row(unrelated)).status == "running"
        finally:
            await other.close()


def _failing_release_checks(monkeypatch: pytest.MonkeyPatch, failures: int | None) -> list[int]:
    """Make the release's `wait_stopped` checks (the long ones; the request's own
    stay within STOP_WAIT_S) raise a DB error: the first ``failures`` of them, or
    every one with more than STOP_WAIT_S + 0.5 s left when None. Returns a
    one-item counter of the errors raised."""
    from sqlalchemy.exc import OperationalError

    from mate.api.jobs.runtime import get_job_runtime
    from mate.api.modules.processing import STOP_WAIT_S

    rt = get_job_runtime()
    real = rt.wait_stopped
    raised = [0]

    async def flaky(job_id: str, timeout_s: float | None = None) -> bool:
        long = timeout_s is not None and timeout_s > STOP_WAIT_S + 0.5
        if long and (failures is None or raised[0] < failures):
            raised[0] += 1
            raise OperationalError("SELECT jobs", {}, Exception("connection reset"))
        return await real(job_id, timeout_s=timeout_s)

    monkeypatch.setattr(rt, "wait_stopped", flaky)
    return raised


@pytest.mark.asyncio
async def test_parked_run_is_released_after_a_failing_stop_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The release's check of the old job hits DB errors: it retries, and once the
    old job stopped the parked run is submitted and finishes."""
    import uuid

    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)
        other = _OtherWorker(f"test.slow.{uuid.uuid4().hex[:8]}")
        raised = _failing_release_checks(monkeypatch, failures=2)
        try:
            old = await other.start_job(log_id, "precompute_mod")
            await set_run(log_id, "precompute_mod", status="running", job_id=old, data_revision=-1)

            [result] = await coordinator_or_fail().ensure(TEST_USER_ID, log_id, "precompute_mod")
            assert (result.status, result.job_id) == ("queued", None)
            assert (await run_row(log_id, "precompute_mod")).superseded_job_id == old

            async def _retried() -> bool:
                return raised[0] == 2

            await wait_until(_retried, what="the release to hit both errors")
            other.gate.set()

            async def _ready() -> bool:
                return await state(log_id, "precompute_mod") == "ready"

            await wait_until(_ready, what="the parked run to be released and finish")
            row = await run_row(log_id, "precompute_mod")
            assert row.job_id not in (None, old) and row.superseded_job_id is None
        finally:
            await other.close()


@pytest.mark.asyncio
async def test_parked_run_fails_when_its_stop_check_keeps_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the release's checks of the old job fail (DB errors) and it is still
    running when the budget runs out, the run fails with a reason instead of
    staying parked with nothing to release it (the cache is left alone)."""
    import uuid

    from mate.api.modules.processing import _STOPPED_ERROR, STOP_WAIT_S

    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)
        coordinator = coordinator_or_fail()
        monkeypatch.setattr(coordinator, "_release_budget_s", lambda: STOP_WAIT_S + 3)
        other = _OtherWorker(f"test.slow.{uuid.uuid4().hex[:8]}")
        raised = _failing_release_checks(monkeypatch, failures=None)
        try:
            old = await other.start_job(log_id, "precompute_mod")
            await set_run(log_id, "precompute_mod", status="running", job_id=old, data_revision=-1)
            marker = _cache_marker(log_id, "precompute_mod")

            [result] = await coordinator.ensure(TEST_USER_ID, log_id, "precompute_mod")
            assert (result.status, result.job_id) == ("queued", None)

            async def _failed() -> bool:
                return await state(log_id, "precompute_mod") == "failed"

            await wait_until(_failed, what="the release to give up")
            assert raised[0] >= 1
            assert (await run_row(log_id, "precompute_mod")).error == _STOPPED_ERROR
            assert marker.exists()
        finally:
            await other.close()


@pytest.mark.asyncio
async def test_a_run_whose_release_gives_up_fails_the_runs_parked_behind_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`precompute_mod` is parked behind its old job (another live worker, slow to
    stop) and `chained_mod` behind `precompute_mod`. When the release gives up
    (budget spent, old job still running), `precompute_mod` fails - and so does
    `chained_mod`, without another `ensure`: a parked run has no job of its own
    whose settle would fail its waiters."""
    import uuid

    from mate.api.modules.processing import _STOPPED_ERROR

    async with mods_client(tmp_path, "precompute_mod", "chained_mod") as c:
        log_id = await import_sample(c)
        coordinator = coordinator_or_fail()
        monkeypatch.setattr(coordinator, "_release_budget_s", lambda: 1.0)
        other = _OtherWorker(f"test.slow.{uuid.uuid4().hex[:8]}")
        try:
            old = await other.start_job(log_id, "precompute_mod")
            await set_run(log_id, "precompute_mod", status="running", job_id=old, data_revision=-1)

            states = await coordinator.ensure(TEST_USER_ID, log_id, "chained_mod")
            assert [(s.module_id, s.status, s.job_id) for s in states] == [
                ("precompute_mod", "queued", None),
                ("chained_mod", "queued", None),
            ]

            async def _chained_failed() -> bool:
                return await state(log_id, "chained_mod") == "failed"

            await wait_until(_chained_failed, what="chained_mod to fail with its prerequisite")
            assert (await run_row(log_id, "precompute_mod")).error == _STOPPED_ERROR
            assert _STOPPED_ERROR in (await run_row(log_id, "chained_mod")).error
        finally:
            await other.close()


@pytest.mark.asyncio
async def test_a_failed_prerequisite_still_stops_the_dependents_old_job(tmp_path: Path) -> None:
    """`chained_mod` runs J1 on another live worker; the log's data moves on and
    `precompute_mod` fails for it. Re-running `chained_mod` fails it (its
    prerequisite failed) - and cancels J1 and records it, so the later forced
    re-run does not clear the cache and submit J2 while J1 still writes: J2 waits
    until J1 has stopped."""
    import uuid

    async with mods_client(tmp_path, "precompute_mod", "chained_mod") as c:
        log_id = await import_sample(c)
        other = _OtherWorker(f"test.slow.{uuid.uuid4().hex[:8]}")
        try:
            j1 = await other.start_job(log_id, "chained_mod")
            await set_run(log_id, "chained_mod", status="running", job_id=j1, data_revision=-1)
            await set_run(log_id, "precompute_mod", status="failed", error="boom")
            marker = _cache_marker(log_id, "chained_mod")

            states = await coordinator_or_fail().ensure(TEST_USER_ID, log_id, "chained_mod")
            assert states[-1].status == "failed"
            row = await run_row(log_id, "chained_mod")
            assert (row.job_id, row.superseded_job_id) == (None, j1)
            assert (await _job_row(j1)).cancel_requested_at is not None

            await coordinator_or_fail().ensure(TEST_USER_ID, log_id, "chained_mod", force=True)

            async def _parked_behind_j1() -> bool:
                # precompute_mod re-ran; chained_mod's release gave J1 its budget
                # and escalated to kill (J1 still runs: the gate is shut).
                return (
                    await state(log_id, "precompute_mod") == "ready"
                    and (await _job_row(j1)).cancel_mode == "kill"
                )

            await wait_until(_parked_behind_j1, what="chained_mod to wait for J1")
            row = await run_row(log_id, "chained_mod")
            assert (row.status, row.job_id) == ("queued", None)
            assert marker.exists(), "the cache was cleared while J1 still ran"

            other.gate.set()

            async def _ready() -> bool:
                return await state(log_id, "chained_mod") == "ready"

            await wait_until(_ready, what="chained_mod to run once J1 stopped")
            assert not marker.exists()
            assert (await run_row(log_id, "chained_mod")).job_id not in (None, j1)
        finally:
            await other.close()


@pytest.mark.asyncio
async def test_run_parked_behind_a_prerequisite_waits_for_its_old_job_on_release(
    tmp_path: Path,
) -> None:
    """A stale `chained_mod` run whose old job runs on another live worker is parked
    behind `precompute_mod` (its old job cancelled, not waited for). When
    `precompute_mod` finishes, the release must not clear `chained_mod`'s cache while
    that old job still runs: it parks again and submits once the job stopped."""
    import uuid

    async with mods_client(tmp_path, "precompute_mod", "chained_mod") as c:
        log_id = await import_sample(c)
        other = _OtherWorker(f"test.slow.{uuid.uuid4().hex[:8]}")
        try:
            old = await other.start_job(log_id, "chained_mod")
            await set_run(log_id, "chained_mod", status="running", job_id=old, data_revision=-1)
            marker = _cache_marker(log_id, "chained_mod")

            states = await coordinator_or_fail().ensure(TEST_USER_ID, log_id, "chained_mod")
            assert [(s.module_id, s.status) for s in states] == [
                ("precompute_mod", "queued"),
                ("chained_mod", "queued"),
            ]

            async def _released_and_killed() -> bool:
                # The release ran the submit path, gave the old job its budget and
                # escalated to kill: it is still running (the gate is shut).
                job = await _job_row(old)
                return (
                    await state(log_id, "precompute_mod") == "ready" and job.cancel_mode == "kill"
                )

            await wait_until(_released_and_killed, what="the release to give up waiting")
            row = await run_row(log_id, "chained_mod")
            assert (row.status, row.job_id) == ("queued", None)
            assert marker.exists(), "the release cleared the cache while the old job ran"

            other.gate.set()

            async def _ready() -> bool:
                return await state(log_id, "chained_mod") == "ready"

            await wait_until(_ready, what="chained_mod to run once the old job stopped")
            assert not marker.exists()
        finally:
            await other.close()


# --------------------------------------------------------------------------- #
# Events
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_run_events_carry_the_owner_and_follow_the_run(tmp_path: Path) -> None:
    from mate.api.events import get_event_bus

    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)
        seen: list[dict[str, Any]] = []
        completed: list[dict[str, Any]] = []

        async def _collect() -> None:
            async with get_event_bus().subscribe(
                ["module_run.updated", "precompute_mod.completed"]
            ) as stream:
                ready.set()
                async for env in stream:
                    if env.payload.get("log_id") != log_id:
                        continue
                    if env.topic == "precompute_mod.completed":
                        completed.append(env.payload)
                    else:
                        seen.append(env.payload)
                    if completed and seen and seen[-1]["status"] == "ready":
                        return

        ready = asyncio.Event()
        collector = asyncio.create_task(_collect())
        await ready.wait()
        await coordinator_or_fail().ensure(TEST_USER_ID, log_id, "precompute_mod")
        await asyncio.wait_for(collector, timeout=20)

        # Every user-scoped event names its owner, or the SSE fan-out would leak it.
        assert all(p["user_id"] == TEST_USER_ID for p in [*seen, *completed])
        assert [p["status"] for p in seen] == ["queued", "ready"]
        assert seen[0]["job_id"] == seen[1]["job_id"]
        assert completed[0]["log_id"] == log_id


# --------------------------------------------------------------------------- #
# HTTP surface
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_module_runs_routes(tmp_path: Path) -> None:
    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = await import_sample(c)

        listed = (await c.get(f"/api/v1/event-logs/{log_id}/module-runs")).json()
        assert {r["module_id"]: r["status"] for r in listed}["precompute_mod"] == "idle"

        started = await c.post(f"/api/v1/event-logs/{log_id}/module-runs/precompute_mod")
        assert started.status_code == 200, started.text
        [run] = started.json()
        assert (run["module_id"], run["status"]) == ("precompute_mod", "queued")
        assert run["job_id"]

        # Idempotent: a panel can call it on every open.
        again = await c.post(f"/api/v1/event-logs/{log_id}/module-runs/precompute_mod")
        assert again.json()[0]["job_id"] == run["job_id"]

        unknown = await c.post(f"/api/v1/event-logs/{log_id}/module-runs/nope")
        assert unknown.status_code == 404

        # A module with no precompute anywhere in its closure has nothing to wait for.
        # (`modules` lists it with an empty `precompute_deps`.)
        summaries = {m["id"]: m for m in (await c.get(f"/api/v1/modules?log_id={log_id}")).json()}
        assert summaries["precompute_mod"]["precompute_deps"] == ["precompute_mod"]


@pytest.mark.asyncio
async def test_module_runs_refuses_a_log_that_is_still_importing(tmp_path: Path) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import EventLog
    from mate.api.uuid7 import uuid7_str

    async with mods_client(tmp_path, "precompute_mod") as c:
        log_id = uuid7_str()
        async with get_sessionmaker()() as session:
            session.add(
                EventLog(
                    id=log_id,
                    user_id=TEST_USER_ID,
                    name="still importing",
                    source_format="csv",
                    log_model="case_centric",
                    status="importing",
                )
            )
            await session.commit()
        resp = await c.post(f"/api/v1/event-logs/{log_id}/module-runs/precompute_mod")
        assert resp.status_code == 409


# --------------------------------------------------------------------------- #
# MCP: a read computes what is missing, and says which job to wait on
# --------------------------------------------------------------------------- #


def _mcp_ctx() -> Any:
    from types import SimpleNamespace

    from mate.api.auth.dependencies import CurrentUser
    from mate.api.mcp.auth import MCPPrincipal
    from mate.api.mcp.scopes import ALL_SCOPES

    user = CurrentUser(id=TEST_USER_ID, email=None, preferred_username=None, name=None, roles=())
    principal = MCPPrincipal(user=user, token_id="tok", scopes=ALL_SCOPES, auth_type="pat")
    request = SimpleNamespace(scope={"mate_principal": principal})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


async def _grant_mcp_egress_consent() -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import UserSetting
    from mate.api.mcp.consent import MCP_EGRESS_CONSENT_KEY

    async with get_sessionmaker()() as session:
        row = await session.get(UserSetting, (TEST_USER_ID, MCP_EGRESS_CONSENT_KEY))
        if row is None:
            session.add(
                UserSetting(user_id=TEST_USER_ID, key=MCP_EGRESS_CONSENT_KEY, value_json=True)
            )
        else:
            row.value_json = True
        await session.commit()


@pytest.mark.asyncio
async def test_mcp_read_of_an_uncomputed_module_starts_it_and_names_the_job(
    tmp_path: Path,
) -> None:
    from mate.api.mcp.errors import MCPToolError
    from mate.api.mcp.toolsets import analysis

    async with mods_client(tmp_path, "precompute_mod", "eager_mod") as c:
        await _grant_mcp_egress_consent()
        log_id = await import_sample(c)
        ctx = _mcp_ctx()

        # The lazy module has not run: the read starts it and points at the job.
        with pytest.raises(MCPToolError) as err:
            await analysis.get_module_results(ctx, log_id=log_id, module_id="precompute_mod")
        message = str(err.value)
        assert "conflict" in message and "computing" in message and "wait_for_job('" in message
        [job] = await module_jobs(log_id, "precompute_mod")
        assert job.id in message

        # Once computed the same read goes through (the eager module cached a result).
        async def _eager_ready() -> bool:
            return await state(log_id, "eager_mod") == "ready"

        await wait_until(_eager_ready, what="the eager module")
        out = await analysis.get_module_results(ctx, log_id=log_id, module_id="eager_mod")
        assert out["results"]["done"] == {"ok": True}

        # `list_modules` reports where each module stands for the process.
        listed = {m["module_id"]: m for m in await analysis.list_modules(ctx, log_id=log_id)}
        assert listed["eager_mod"]["run_status"] == "ready"
        assert listed["precompute_mod"]["run_status"] in ("queued", "running", "ready")


@pytest.mark.asyncio
async def test_mcp_overview_does_not_start_modules(tmp_path: Path) -> None:
    from mate.api.mcp.toolsets import analysis

    async with mods_client(tmp_path, "precompute_mod") as c:
        await _grant_mcp_egress_consent()
        log_id = await import_sample(c)

        await analysis.get_process_overview(_mcp_ctx(), log_id=log_id)

        await asyncio.sleep(0.3)
        assert await module_jobs(log_id, "precompute_mod") == []  # an overview is read-only


# --------------------------------------------------------------------------- #
# Logs copied from a dataset: shipped results seed the run on first open
# --------------------------------------------------------------------------- #


async def _seeded_copy(
    c: AsyncClient,
    st: dict[str, Any],
    mods: tuple[str, ...],
    curator_config: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Curator warms `mods` on a log, publishes it; a student uses it.

    Returns ``(dataset slug, the student's log id)``. Every module gets a
    ``summary.json`` result next to its (fresh) run row. ``curator_config`` is
    stored as the curator's saved settings for every module before publishing.
    """
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import ModuleConfig

    from .hub_support import STUDENT, be, import_log, publish, results_dir, use, warm

    if curator_config is not None:
        async with get_sessionmaker()() as s:
            for mid in mods:
                row = await s.get(ModuleConfig, (TEST_USER_ID, mid))
                if row is None:
                    s.add(
                        ModuleConfig(
                            user_id=TEST_USER_ID, module_id=mid, config_json=curator_config
                        )
                    )
                else:
                    row.config_json = curator_config
            await s.commit()
    log_id = await import_log(c, st)
    for mid in mods:
        await warm(c, log_id, mid)
        (results_dir(TEST_USER_ID, log_id, mid) / "summary.json").write_text('{"n": 1}')
    ds = await publish(c, st, log_id)
    assert ds["revision"]["canonical_modules"] == sorted(mods)
    r = await use(c, st, STUDENT, ds["slug"])
    assert r.status_code == 201, r.text
    be(st, STUDENT)
    return ds["slug"], r.json()["log"]["id"]


def _spy_submits(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from mate.api.modules import get_module_loader

    loader = get_module_loader()
    calls: list[str] = []
    real = loader.submit_precompute

    async def spy(module_id: str, *a: Any, **kw: Any) -> str:
        calls.append(module_id)
        return await real(module_id, *a, **kw)

    monkeypatch.setattr(loader, "submit_precompute", spy)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mod", "saved_defaults"),
    [("precompute_mod", False), ("eager_mod", False), ("precompute_mod", True)],
)
async def test_seeded_results_become_ready_on_first_open_without_compute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: str, saved_defaults: bool
) -> None:
    """``saved_defaults``: the curator pressed Save on the settings card, which
    stores the full dict incl. defaults. A student on an empty config must still
    get the shipped result (the fingerprint ignores values equal to defaults)."""
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import ModuleConfig
    from mate.api.events import get_event_bus
    from mate.api.modules import get_module_loader

    from .conftest import multi_user_client
    from .hub_support import HUB_USERS, STUDENT

    async with multi_user_client(HUB_USERS, mods=(mod,), tmp_path=tmp_path) as (c, st):
        curator_config: dict[str, Any] | None = None
        if saved_defaults:
            manifest = get_module_loader().loaded[mod].manifest
            monkeypatch.setattr(
                manifest,
                "config_schema",
                {"properties": {"threshold": {"type": "number", "default": 0.5}}},
            )
            curator_config = {"threshold": 0.5}
        try:
            _slug, new_id = await _seeded_copy(c, st, (mod,), curator_config)
        finally:
            async with get_sessionmaker()() as s:  # shared worker DB: don't leak
                row = await s.get(ModuleConfig, (TEST_USER_ID, mod))
                if row is not None:
                    await s.delete(row)
                    await s.commit()
        coordinator = coordinator_or_fail()
        # Nothing happens on use: the module shows idle until opened.
        states = {s.module_id: s.status for s in await coordinator.list_states(STUDENT, new_id)}
        assert states[mod] == "idle"

        calls = _spy_submits(monkeypatch)
        events: list[dict[str, Any]] = []
        async with get_event_bus().subscribe(["module_run.updated"]) as stream:
            result = await coordinator.ensure(STUDENT, new_id, mod)
            env = await asyncio.wait_for(stream.__anext__(), timeout=5)
            events.append(env.payload)
        assert [s.status for s in result] == ["ready"]
        assert calls == []
        assert events[0]["user_id"] == STUDENT and events[0]["status"] == "ready"
        row = await run_row(new_id, mod)
        assert (row.status, row.job_id, row.data_revision) == ("ready", None, 0)
        assert await module_jobs(new_id, mod) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("miss", ["version", "config", "cell_edit", "filter", "missing_files"])
async def test_seed_gate_misses_recompute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, miss: str
) -> None:
    from sqlalchemy import select

    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import HubDatasetRevision, ModuleConfig

    from .conftest import multi_user_client
    from .hub_support import HUB_USERS, STUDENT, get_log, set_log

    mod = "precompute_mod"
    async with multi_user_client(HUB_USERS, mods=(mod,), tmp_path=tmp_path) as (c, st):
        _slug, new_id = await _seeded_copy(c, st, (mod,))
        target = new_id
        rev_id = (await get_log(new_id)).dataset_revision_id
        if miss == "version":
            async with get_sessionmaker()() as s:
                rev = (
                    await s.execute(
                        select(HubDatasetRevision).where(HubDatasetRevision.id == rev_id)
                    )
                ).scalar_one()
                rev.canonical_results = {
                    mod: {**rev.canonical_results[mod], "module_version": "0.0.0-old"}
                }
                await s.commit()
        elif miss == "config":
            async with get_sessionmaker()() as s:
                s.add(ModuleConfig(user_id=STUDENT, module_id=mod, config_json={"x": 2}))
                await s.commit()
        elif miss == "cell_edit":
            r = await c.patch(
                f"/api/v1/event-logs/{new_id}/events/0", json={"field": "resource", "value": "z"}
            )
            assert r.status_code == 200, r.text
            assert (await get_log(new_id)).data_revision == 1
        elif miss == "filter":
            await set_log(
                new_id, active_filter=[{"field": "activity", "op": "equals", "value": "ship"}]
            )
        elif miss == "missing_files":
            dup = await c.post(f"/api/v1/event-logs/{new_id}/duplicate")
            assert dup.status_code == 201, dup.text
            target = dup.json()["id"]
            assert (await get_log(target)).dataset_revision_id == rev_id

        calls = _spy_submits(monkeypatch)
        try:
            result = await coordinator_or_fail().ensure(STUDENT, target, mod)
        finally:
            # The session DB is shared by the tests of this worker: the student's
            # config must not leak into the next seeded-copy test.
            async with get_sessionmaker()() as s:
                row = await s.get(ModuleConfig, (STUDENT, mod))
                if row is not None:
                    await s.delete(row)
                    await s.commit()
        assert [s.status for s in result] == ["queued"]
        assert calls == [mod]


@pytest.mark.asyncio
async def test_filter_commit_on_derived_log_reruns_only_opened_modules(tmp_path: Path) -> None:
    from .conftest import multi_user_client
    from .hub_support import HUB_USERS, STUDENT

    mods = ("eager_mod", "precompute_mod")
    async with multi_user_client(HUB_USERS, mods=mods, tmp_path=tmp_path) as (c, st):
        _slug, new_id = await _seeded_copy(c, st, mods)
        coordinator = coordinator_or_fail()
        await coordinator.ensure(STUDENT, new_id, "precompute_mod")  # the one opened
        assert (await run_row(new_id, "precompute_mod")).status == "ready"

        resp = await c.put(
            f"/api/v1/event-logs/{new_id}/active-filter",
            json={"filter": [{"field": "activity", "op": "equals", "value": "register order"}]},
        )
        assert resp.status_code == 200, resp.text

        async def _rerun() -> bool:
            row = await run_row(new_id, "precompute_mod")
            return row is not None and row.status == "ready" and row.data_revision == 1

        await wait_until(_rerun, what="the opened module to rerun on the filtered data")
        assert len(await module_jobs(new_id, "precompute_mod")) == 1
        assert await module_jobs(new_id, "eager_mod") == []
        assert await run_row(new_id, "eager_mod") is None
