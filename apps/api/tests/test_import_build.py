"""Building a log from its file: in a process of its own, and never half done.

Everything runs through the real upload route, job queue, child process and parsers.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow.parquet as pq
import pytest
from httpx import AsyncClient
from sqlalchemy import update

from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import EventLog
from mate.api.events.bus import get_event_bus
from mate.api.ingest import dispatch
from mate.api.ingest.aggregation import compute_cases
from mate.api.ingest.storage import log_paths
from mate.api.jobs.supervisor import get_child_supervisor
from mate.sdk.ingest import frame

from .conftest import TEST_USER_ID

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def always_in_child(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispatch, "_THREAD_MAX_BYTES", -1)


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(30):
        while not condition():
            await asyncio.sleep(0.01)


async def _finished(client: AsyncClient, job_id: str) -> dict[str, Any]:
    async with asyncio.timeout(60):
        while True:
            job = (await client.get(f"/api/v1/jobs/{job_id}")).json()
            if job["status"] not in {"queued", "running"}:
                return job
            await asyncio.sleep(0.02)


async def _upload(client: AsyncClient, name: str) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/event-logs", files={"file": (name, (FIXTURES / name).read_bytes())}
    )
    assert response.status_code == 202, response.text
    return response.json()


async def _log(client: AsyncClient, log_id: str) -> dict[str, Any]:
    return (await client.get(f"/api/v1/event-logs/{log_id}")).json()


def _child_pids(job_id: str) -> list[int]:
    return [h.pid for h in get_child_supervisor().snapshot() if h.job_id == job_id]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _contents(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*.parquet"))
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["sample.xes", "sample.csv", "sample_ocel.json"])
async def test_child_and_thread_import_write_the_same_log(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    written = []
    for limit in (dispatch._THREAD_MAX_BYTES, -1):
        monkeypatch.setattr(dispatch, "_THREAD_MAX_BYTES", limit)
        body = await _upload(client, name)
        job = await _finished(client, body["job_id"])
        assert job["status"] == "completed", job
        root = log_paths(body["log_id"], TEST_USER_ID).root
        # Rows sorted: pm4py takes the relations of an OCEL from a set.
        written.append(
            {
                str(p.relative_to(root)): (
                    str(pq.read_schema(p)),
                    sorted(map(repr, pq.read_table(p).to_pylist())),
                )
                for p in sorted(root.rglob("*.parquet"))
            }
        )
    assert written[0]
    assert written[0] == written[1]


@pytest.mark.asyncio
async def test_child_reports_its_stages(client: AsyncClient, always_in_child: None) -> None:
    stages: list[str] = []
    async with get_event_bus().subscribe(["job.progress", "job.completed"]) as events:
        await _upload(client, "sample.xes")
        async with asyncio.timeout(60):
            async for event in events:
                if event.topic == "job.completed":
                    break
                stages.append(event.payload.get("stage"))
    reported = [stage for stage in dict.fromkeys(stages) if stage in dispatch._STAGE_MESSAGES]
    assert reported == ["parsing", "normalizing", "writing"]


@pytest.mark.asyncio
async def test_cancelled_reimport_kills_the_child_and_keeps_the_log(
    client: AsyncClient, always_in_child: None
) -> None:
    body = await _upload(client, "sample.xes")
    await _finished(client, body["job_id"])
    root = log_paths(body["log_id"], TEST_USER_ID).root
    before = _contents(root)

    again = (await client.post(f"/api/v1/event-logs/{body['log_id']}/reimport")).json()
    job_id = again["job_id"]
    await _until(lambda: _child_pids(job_id) != [])
    (pid,) = _child_pids(job_id)
    await client.post(f"/api/v1/jobs/{job_id}/cancel")
    assert (await _finished(client, job_id))["status"] == "cancelled"
    await _until(lambda: not _alive(pid))
    await _until(lambda: not list(root.glob(".import-*")))
    assert _contents(root) == before
    log = await _log(client, body["log_id"])
    assert (log["status"], log["events_count"], log["error"]) == ("ready", 9, None)


@pytest.mark.asyncio
async def test_failed_reimport_keeps_the_files_and_names_the_reason(
    client: AsyncClient, always_in_child: None
) -> None:
    """lxml's error cannot be pickled: its text has to cross the pipe all the same."""
    body = await _upload(client, "sample.xes")
    await _finished(client, body["job_id"])
    root = log_paths(body["log_id"], TEST_USER_ID).root
    before = _contents(root)

    original = next(root.glob("original*"))
    original.write_bytes(original.read_bytes()[:900] + b"<<<")
    again = (await client.post(f"/api/v1/event-logs/{body['log_id']}/reimport")).json()
    job = await _finished(client, again["job_id"])
    assert job["status"] == "failed"
    assert "line" in job["error"] and "pickle" not in job["error"]
    assert _contents(root) == before
    assert not list(root.glob(".import-*"))
    log = await _log(client, body["log_id"])
    assert (log["status"], log["events_count"], log["error"]) == ("ready", 9, None)


@pytest.mark.asyncio
async def test_an_import_that_never_finished_does_not_stay_importing(client: AsyncClient) -> None:
    """The page used to say "Reading your file" forever: after a file without events, a
    cancel in the queue and a server that went down in the middle."""
    empty = await client.post(
        "/api/v1/event-logs", files={"file": ("e.csv", b"case_id,activity,timestamp\n")}
    )
    await _finished(client, empty.json()["job_id"])
    log = await _log(client, empty.json()["log_id"])
    assert (log["status"], log["error"]) == ("failed", "Source file contained zero events.")

    await client.post("/api/v1/jobs/queue/pause")
    queued = await _upload(client, "sample.csv")
    await client.post(f"/api/v1/jobs/{queued['job_id']}/cancel")
    log = await _log(client, queued["log_id"])
    assert (log["status"], log["error"]) == ("failed", "The job was cancelled.")

    waiting = await _upload(client, "sample.csv")
    async with get_sessionmaker()() as session:
        await session.execute(
            update(EventLog).where(EventLog.id == queued["log_id"]).values(status="importing")
        )
        await dispatch.settle_interrupted_imports(session)
    assert "interrupted" in (await _log(client, queued["log_id"]))["error"]
    # Versions before 2026-12 left the log like this although the import had said why it failed.
    async with get_sessionmaker()() as session:
        await session.execute(
            update(EventLog)
            .where(EventLog.id == empty.json()["log_id"])
            .values(status="importing", error=None)
        )
        await dispatch.settle_interrupted_imports(session)
    log = await _log(client, empty.json()["log_id"])
    assert (log["status"], log["error"]) == ("failed", "Source file contained zero events.")
    # This one is still in the queue and runs on.
    assert (await _log(client, waiting["log_id"]))["status"] == "importing"
    await client.post("/api/v1/jobs/queue/resume")
    await _finished(client, waiting["job_id"])
    assert (await _log(client, waiting["log_id"]))["status"] == "ready"


@pytest.mark.asyncio
async def test_what_a_killed_import_wrote_goes_at_the_next_start(client: AsyncClient) -> None:
    body = await _upload(client, "sample.xes")
    await _finished(client, body["job_id"])
    root = log_paths(body["log_id"], TEST_USER_ID).root
    before = _contents(root)
    (root / ".import-killed").mkdir()
    (root / ".import-killed" / "events.parquet").write_bytes(b"half")
    assert dispatch.sweep_import_staging() == 1
    assert _contents(root) == before


def test_packed_rows_equal_a_frame_of_dicts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Columns that start late, end early, change type or hold integers beyond 64 bit
    have to come out as pandas infers them from the rows themselves."""
    monkeypatch.setattr(frame, "_CHUNK", 3)
    rows: list[dict[str, Any]] = []
    for i in range(10):
        row: dict[str, Any] = {"case_id": f"c{i}", "n": i, "f": i / 3, "b": i % 2 == 0}
        if i >= 4:
            row["late"] = i
        if i < 2:
            row["early"] = "x"
        row["mixed"] = i if i < 5 else str(i)
        row["huge"] = 2**70 if i == 7 else i
        if i % 4:
            row["holes"] = True
        rows.append(row)
    packed = frame.RowFrame()
    for row in rows:
        packed.add(row)
    pd.testing.assert_frame_equal(packed.to_frame(), pd.DataFrame(rows))
    pd.testing.assert_frame_equal(frame.RowFrame().to_frame(), pd.DataFrame([]))


def test_cases_of_interleaved_events() -> None:
    """The editor and unsorted sources hand over cases whose events are not contiguous."""
    at = pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-05"], utc=True)
    cases = compute_cases(
        pd.DataFrame(
            {"case_id": ["b", "a", "b", "a"], "activity": ["x", "x", "y", "y"], "timestamp": at}
        )
    ).set_index("case_id")
    assert list(cases.index) == ["b", "a"]
    assert cases["event_count"].tolist() == [2, 2]
    assert cases["case_duration_seconds"].tolist() == [2 * 86400, 3 * 86400]
    assert cases["first_activity"].tolist() == ["x", "x"]
    assert cases["last_activity"].tolist() == ["y", "y"]
    assert cases["variant_id"].nunique() == 1


@pytest.fixture
def held_build(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[threading.Event, threading.Event]]:
    """An import that has started reading (first event) and goes on when told (second)."""
    started, go_on = threading.Event(), threading.Event()
    build = dispatch.build_log

    def _held(*args: Any) -> Any:
        started.set()
        go_on.wait(30)
        return build(*args)

    monkeypatch.setattr(dispatch, "build_log", _held)
    yield started, go_on
    go_on.set()


@pytest.mark.asyncio
async def test_of_two_reimports_at_once_one_runs(client: AsyncClient) -> None:
    log = await _upload(client, "sample.csv")
    await _finished(client, log["job_id"])
    url = f"/api/v1/event-logs/{log['log_id']}"
    answers = await asyncio.gather(*(client.post(f"{url}/reimport") for _ in range(4)))
    assert sorted(r.status_code for r in answers) == [202, 409, 409, 409]
    started = next(r.json() for r in answers if r.status_code == 202)
    assert (await _finished(client, started["job_id"]))["status"] == "completed"
    assert (await client.get(url)).json()["status"] == "ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("by_folder", [False, True])
async def test_a_deleted_log_leaves_no_files_whatever_an_import_was_doing(
    client: AsyncClient, held_build: tuple[threading.Event, threading.Event], by_folder: bool
) -> None:
    from mate.api.config import get_settings
    from mate.api.jobs import get_job_runtime

    started, go_on = held_build
    folder = (await client.post("/api/v1/folders", json={"name": "f"})).json()["id"]
    log = await _upload(client, "sample.csv")
    log_id, url = log["log_id"], f"/api/v1/event-logs/{log['log_id']}"
    assert (await client.patch(url, json={"folder_id": folder})).status_code == 200
    root = log_paths(log_id, TEST_USER_ID).root
    results = get_settings().module_results_dir_for(TEST_USER_ID) / log_id
    results.mkdir(parents=True, exist_ok=True)
    (results / "kpis.json").write_text("{}")
    await _until(started.is_set)

    gone = await client.delete(f"/api/v1/folders/{folder}" if by_folder else url)
    assert gone.is_success, gone.text
    go_on.set()
    await _finished(client, log["job_id"])
    # An import that was queued a moment too late.
    late = await get_job_runtime().submit(
        type_=dispatch.IMPORT_JOB_TYPE,
        user_id=TEST_USER_ID,
        title="late",
        payload={
            "log_id": log_id,
            "source_format": "csv",
            "original_path": str(FIXTURES / "sample.csv"),
        },
    )
    assert (await _finished(client, late))["status"] == "cancelled"
    assert not root.exists()
    assert not results.exists()
    async with get_sessionmaker()() as session:
        row = await session.get(EventLog, log_id)
        assert row is not None and row.deleted_at is not None and row.status != "ready"


@pytest.mark.asyncio
async def test_an_edit_that_waited_while_a_reimport_began_is_refused(client: AsyncClient) -> None:
    from mate.api.modules.event_editing import log_write_lock

    log = await _upload(client, "sample.csv")
    await _finished(client, log["job_id"])
    url = f"/api/v1/event-logs/{log['log_id']}"
    events = log_paths(log["log_id"], TEST_USER_ID).events
    before = events.read_bytes()
    lock = await log_write_lock(log["log_id"])
    async with lock:
        edit = asyncio.create_task(
            client.patch(f"{url}/events/0", json={"field": "activity", "value": "other"})
        )
        await _until(lambda: bool(lock._waiters))  # pyright: ignore[reportPrivateUsage]
        async with get_sessionmaker()() as session:
            await session.execute(
                update(EventLog).where(EventLog.id == log["log_id"]).values(status="importing")
            )
            await session.commit()
    assert (await edit).status_code == 409
    assert events.read_bytes() == before


@pytest.mark.asyncio
async def test_a_copy_of_a_log_that_changed_meanwhile_is_refused(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mate.api.services import log_aggregates

    log = await _upload(client, "sample.csv")
    await _finished(client, log["job_id"])
    logs = log_paths(log["log_id"], TEST_USER_ID).root.parent
    before = set(logs.iterdir())
    copytree = log_aggregates.shutil.copytree
    loop = asyncio.get_running_loop()

    async def _changed() -> None:
        async with get_sessionmaker()() as session:
            await session.execute(
                update(EventLog)
                .where(EventLog.id == log["log_id"])
                .values(data_revision=EventLog.data_revision + 1)
            )
            await session.commit()

    def _slow_copy(*args: Any, **kwargs: Any) -> Any:
        copied = copytree(*args, **kwargs)
        asyncio.run_coroutine_threadsafe(_changed(), loop).result(10)
        return copied

    monkeypatch.setattr(log_aggregates.shutil, "copytree", _slow_copy)
    r = await client.post(f"/api/v1/event-logs/{log['log_id']}/duplicate")
    assert r.status_code == 409, r.text
    assert set(logs.iterdir()) == before
