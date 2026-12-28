"""Overload: many people compute at once and nobody is locked out.

The slot pool and the job queue are tested on their own; the read path (single flight,
"busy") runs the real loader, the real handlers and the real event-log access.
"""

from __future__ import annotations

import asyncio
import functools
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from fastapi import HTTPException, Response

from mate.api.jobs.queue import JobQueue
from mate.api.jobs.slots import FairSlots, PlatformBusyError
from mate.api.modules import event_log_access, reads
from mate.api.modules.event_log_access import EventLogAccess
from mate.api.modules.loader import ModuleLoader
from mate.sdk import Module, route


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0)


# -- slots -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slots_alternate_between_users_and_keep_one_place_for_pages() -> None:
    slots = FairSlots(2, 2, reserved=1)
    order: list[str] = []
    jobs = [await slots.acquire("a", background=True) for _ in range(2)]

    async def wait(user: str, background: bool = False) -> None:
        async with slots.slot(user, background=background):
            order.append(f"{user}{'*' if background else ''}")

    # Jobs fill their two places; a page of the same user still gets in, a third job not.
    page = await slots.acquire("a")
    waiting = [asyncio.create_task(wait(*w)) for w in (("b", True), ("a",), ("a",), ("b",))]
    await _until(lambda: slots.waiting == 4)
    slots.release(page)
    await _until(lambda: len(order) == 3)
    # b has never been served, so b does not queue behind both pages of a.
    assert order == ["b", "a", "a"]
    slots.release(jobs[0])
    await asyncio.gather(*waiting)
    assert order[-1] == "b*"
    slots.release(jobs[1])
    assert (slots.held, slots.waiting) == (0, 0)


@pytest.mark.asyncio
async def test_a_cancelled_wait_gives_its_place_back() -> None:
    slots = FairSlots(1, 1)
    first = await slots.acquire("a")
    queued = asyncio.create_task(slots.acquire("b"))
    granted = asyncio.create_task(slots.acquire("c"))
    await _until(lambda: slots.waiting == 2)
    queued.cancel()
    await asyncio.wait({queued})
    # Cancelled in the same moment in which it is given the place.
    slots.release(first)
    granted.cancel()
    await asyncio.wait({granted})
    assert (slots.held, slots.waiting) == (0, 0)
    await asyncio.wait_for(slots.acquire("d"), 1)


@pytest.mark.asyncio
async def test_the_queue_for_slots_is_bounded_per_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mate.api.jobs.slots.MAX_WAITING_PER_USER", 2)
    slots = FairSlots(1, 1, bounded=True)
    held = await slots.acquire("a")
    queued = [asyncio.create_task(slots.acquire("a")) for _ in range(2)]
    await _until(lambda: slots.waiting == 2)
    with pytest.raises(PlatformBusyError):
        await slots.acquire("a")
    other = asyncio.create_task(slots.acquire("b"))
    await _until(lambda: slots.waiting == 3)
    slots.release(held)
    assert await asyncio.wait_for(other, 1)
    for task in queued:
        task.cancel()


# -- job queue ---------------------------------------------------------------


def _drain(queue: JobQueue, lane: Any = "general") -> list[str]:
    out = []
    while (job := queue.take(lane)) is not None:
        out.append(job.id)
        queue.done(job)
    return out


def test_one_users_backlog_costs_another_user_one_job() -> None:
    queue = JobQueue()
    for i in range(4):
        queue.put(f"a{i}", "a")
    queue.put("b0", "b")
    assert _drain(queue) == ["a0", "b0", "a1", "a2", "a3"]
    # Whoever has nothing running goes before someone who has.
    queue.put("a4", "a")
    running = queue.take("general")
    queue.put("a5", "a")
    queue.put("b1", "b")
    assert running is not None
    assert running.id == "a4"
    assert _drain(queue) == ["b1", "a5"]


def test_priority_orders_the_jobs_of_one_user_only() -> None:
    queue = JobQueue()
    queue.put("a-low", "a")
    queue.put("a-high", "a", priority=5)
    queue.put("b-low", "b")
    queue.put("a-huge", "a", priority=99)
    assert _drain(queue) == ["a-huge", "b-low", "a-high", "a-low"]


def test_imports_have_their_own_lane_and_one_big_one_at_a_time() -> None:
    queue = JobQueue()
    queue.put("slow-module", "a")
    queue.put("big-1", "a", lane="import", big=True)
    queue.put("big-2", "b", lane="import", big=True)
    queue.put("small", "c", lane="import")
    first = queue.take("import")
    second = queue.take("import")
    assert first is not None
    assert second is not None
    assert (first.id, second.id) == ("big-1", "small")
    assert queue.take("import") is None  # big-2 waits for big-1
    queue.done(first)
    assert _drain(queue, "import") == ["big-2"]
    assert _drain(queue) == ["slow-module"]


def test_long_module_jobs_leave_a_worker_for_short_ones() -> None:
    queue = JobQueue()
    queue.put("big-import", "c", lane="import", big=True)
    queue.put("long-1", "a", big=True)
    queue.put("long-2", "b", big=True)
    queue.put("short", "c")
    assert queue.take("import") is not None  # another lane's big job does not count
    first, second = queue.take("general"), queue.take("general")
    assert first is not None
    assert second is not None
    assert (first.id, second.id) == ("long-1", "short")
    assert queue.take("general") is None  # two workers: long-2 waits for long-1
    third = queue.take("general", max_big=2)
    assert third is not None and third.id == "long-2"


def test_a_paused_users_jobs_stay_and_a_cancelled_one_leaves() -> None:
    queue = JobQueue()
    queue.put("a1", "a")
    queue.put("a2", "a")
    queue.put("b1", "b")
    queue.pause("a")
    assert _drain(queue) == ["b1"]
    queue.remove("a1")
    queue.resume("a")
    assert _drain(queue) == ["a2"]


# -- reads -------------------------------------------------------------------


class _Probe(Module):
    id = "overload_probe"

    def __init__(self) -> None:
        self.calls = 0
        self.go_on = asyncio.Event()

    async def _work(self, ctx: Any) -> int:
        async with ctx.event_log as log:
            frame = await log.pandas(columns=["case_id", "nope"])
        assert list(frame.columns) == ["case_id"]
        self.calls += 1
        await self.go_on.wait()
        return len(frame)

    @route.get("/value")
    async def value(self, ctx: Any, n: int = 0) -> dict[str, int]:
        if n < 0:
            raise ValueError("boom")
        return {"rows": await self._work(ctx), "n": n}

    @route.get("/file")
    async def file(self, ctx: Any) -> Response:
        return Response(str(await self._work(ctx)))

    @route.get("/mine")
    async def mine(self, ctx: Any, n: int = 0) -> int:
        """``n`` seconds in a child process of the runtime."""
        self.calls += 1
        return await ctx.run_in_process(time.sleep, n) or n

    @route.post("/change")
    async def change(self, ctx: Any) -> dict[str, int]:
        return {"rows": await self._work(ctx)}


@pytest.fixture
def probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """`ask(user, handler, **params)` on the real loader with one slot, over one log."""
    from unittest.mock import MagicMock

    from mate.api.config import get_settings
    from mate.api.events.bus import EventBus
    from mate.api.jobs.runtime import JobRuntime

    settings = get_settings().model_copy(
        update={"module_process_pool_size": 1, "max_offloads_per_user": 1}
    )
    runtime = JobRuntime(settings=settings, bus=EventBus())
    runtime._light = FairSlots(1, 1, bounded=True)
    loader = ModuleLoader(
        modules_dir=tmp_path, bus=MagicMock(), runtime=runtime, registry=MagicMock()
    )
    module = _Probe()
    events = tmp_path / "events.parquet"
    pd.DataFrame({"case_id": ["1", "1", "2"], "other": [1, 2, 3]}).to_parquet(events)
    paths = SimpleNamespace(root=tmp_path, events=events, cases=tmp_path / "cases.parquet")
    monkeypatch.setattr(event_log_access, "log_paths", lambda _log, _user: paths)
    workdirs: list[Path] = []

    async def ask(user: str, handler: str, gone: Any = None, **params: Any) -> Any:
        shared = handler != "change"
        ticket = runtime.compute_ticket(user, patience=None if shared else 0.01)
        workdir = tmp_path / f"work-{len(workdirs)}"
        workdir.mkdir()
        workdirs.append(workdir)
        ctx: Any = SimpleNamespace(
            log_id="log",
            module_id=module.id,
            user_id=user,
            event_log=EventLogAccess("log", "owner", ticket=ticket),
            cache=SimpleNamespace(dir="results", revision=1),
            config=SimpleNamespace(value={}),
            is_admin=False,
            workdir=workdir,
            run_in_process=functools.partial(runtime.run_offloaded_for, ticket, None),
        )
        return await loader._answer(
            getattr(module, handler), ctx, ticket, params, shared=shared, gone=gone
        )

    def idle() -> bool:
        pools = (runtime._heavy, runtime._light)
        return (
            not any(p.held or p.waiting for p in pools)
            and not loader.reads._flights
            and not any(w.exists() for w in workdirs)
        )

    return SimpleNamespace(
        ask=ask,
        module=module,
        loader=loader,
        runtime=runtime,
        idle=idle,
        light=runtime._light,
        events=events,
    )


@pytest.mark.asyncio
async def test_the_same_question_is_computed_once_per_user(probe: Any) -> None:
    same = [asyncio.create_task(probe.ask("a", "value", n=1)) for _ in range(3)]
    other_question = asyncio.create_task(probe.ask("a", "value", n=2))
    other_user = asyncio.create_task(probe.ask("b", "value", n=1))
    await _until(lambda: probe.module.calls == 1 and probe.light.waiting == 1)
    probe.module.go_on.set()
    assert await asyncio.gather(*same) == [{"rows": 3, "n": 1}] * 3
    assert (await other_question)["n"] == 2
    # b waited for a's computation and then ran the handler with b's own context.
    assert (await other_user)["n"] == 1
    assert probe.module.calls == 3
    await _until(probe.idle)


@pytest.mark.asyncio
async def test_a_response_object_is_not_shared(probe: Any) -> None:
    both = [asyncio.create_task(probe.ask("a", "file")) for _ in range(2)]
    await _until(lambda: probe.module.calls == 1)
    probe.module.go_on.set()
    first, second = await asyncio.gather(*both)
    assert first is not second
    assert first.body == second.body == b"3"


@pytest.mark.asyncio
async def test_busy_is_said_in_time_and_the_next_try_joins(
    probe: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reads, "PATIENCE_S", 0.01)
    running = asyncio.create_task(probe.ask("a", "value"))
    await _until(lambda: probe.module.calls == 1)
    with pytest.raises(HTTPException) as busy:
        await probe.ask("b", "value", n=1)
    assert busy.value.status_code == 503
    assert busy.value.headers == {"Retry-After": "5"}
    assert probe.light.waiting == 1  # b's computation kept its place

    again = asyncio.create_task(probe.ask("b", "value", n=1))
    probe.module.go_on.set()
    assert (await again)["n"] == 1
    assert (await running)["n"] == 0  # a running one is waited for, however long
    assert probe.module.calls == 2
    await _until(probe.idle)


@pytest.mark.asyncio
async def test_a_client_that_leaves_and_an_error_free_the_slot(
    probe: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reads, "ABANDONED_AFTER_S", 0)
    running = asyncio.create_task(probe.ask("a", "value"))
    await _until(lambda: probe.module.calls == 1)
    queued = asyncio.create_task(probe.ask("b", "value"))
    waiting = asyncio.create_task(probe.ask("b", "value", n=7))
    await _until(lambda: probe.light.waiting == 1)
    for gone in (running, queued, waiting):
        gone.cancel()
    await asyncio.wait({running, queued, waiting})
    await _until(lambda: probe.light.waiting == 0)  # nobody wants b's any more
    assert probe.light.held == 1  # a's goes on, its result will be cached
    probe.module.go_on.set()
    await _until(probe.idle)

    with pytest.raises(ValueError, match="boom"):
        await probe.ask("a", "value", n=-1)
    await _until(probe.idle)


@pytest.mark.asyncio
async def test_a_closed_tab_is_noticed_and_its_miner_makes_way(
    probe: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server does not cancel a request whose client is gone. The same user's next model
    must not wait for the miner they left, which may need half an hour."""
    monkeypatch.setattr(reads, "CLIENT_CHECK_S", 0.01)
    monkeypatch.setattr(reads, "ABANDONED_AFTER_S", 0.01)
    closed = False

    async def gone() -> bool:
        return closed

    left = asyncio.create_task(probe.ask("a", "mine", gone, n=600))
    await _until(lambda: probe.runtime._heavy.held == 1)
    closed = True
    with pytest.raises(reads.ClientGoneError):
        await left
    assert probe.runtime._heavy.held == 1  # its result will be cached

    async with asyncio.timeout(60):
        assert await probe.ask("a", "mine", n=0) == 0
    await _until(probe.idle)


@pytest.mark.asyncio
async def test_a_miner_nobody_waits_for_ends(probe: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reads, "ABANDONED_AFTER_S", 0.01)
    monkeypatch.setattr(reads, "UNATTENDED_CHILD_S", 0.05)
    left = asyncio.create_task(probe.ask("a", "mine", n=600))
    await _until(lambda: probe.runtime._heavy.held == 1)
    left.cancel()
    async with asyncio.timeout(60):
        while not probe.idle():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_log_of_someone_else_is_not_found(probe: Any) -> None:
    """Its files are looked for among the caller's own: a 404, not a server error."""
    probe.events.unlink()
    with pytest.raises(HTTPException) as missing:
        await probe.ask("b", "value")
    assert missing.value.status_code == 404
    await _until(probe.idle)


@pytest.mark.asyncio
async def test_a_write_is_turned_away_instead_of_running_unattended(probe: Any) -> None:
    running = asyncio.create_task(probe.ask("a", "value"))
    await _until(lambda: probe.module.calls == 1)
    with pytest.raises(HTTPException) as busy:
        await probe.ask("b", "change")
    assert busy.value.status_code == 503
    assert probe.light.waiting == 0  # and nothing of it is left to run later
    probe.module.go_on.set()
    await running
    assert probe.module.calls == 1
    await _until(probe.idle)


@pytest.mark.asyncio
async def test_a_page_reloaded_after_a_change_does_not_get_the_earlier_answer(probe: Any) -> None:
    before = asyncio.create_task(probe.ask("a", "value"))
    await _until(lambda: probe.module.calls == 1)
    probe.loader.reads.changed("a")  # what every POST and every finished job does
    after = asyncio.create_task(probe.ask("a", "value"))
    await _until(lambda: probe.light.waiting == 1)
    probe.module.go_on.set()
    await asyncio.gather(before, after)
    assert probe.module.calls == 2


@pytest.mark.asyncio
async def test_a_handler_never_waits_for_itself(probe: Any) -> None:
    """Whole-log reads of several logs and child processes of one handler use one place,
    also when the user may hold only one."""
    ticket = probe.runtime.compute_ticket("a", patience=1)

    async def spawn(*_args: Any) -> str:
        assert probe.runtime._heavy.held == 1
        return "child"

    probe.runtime._spawn_offload = spawn
    async with asyncio.timeout(5):
        await ticket.admit(heavy=False)
        async with ticket.child_process():
            pass
        for _ in range(2):
            async with EventLogAccess("log", "owner", ticket=ticket) as log:
                await log.pandas()
            assert await probe.runtime.run_offloaded_for(ticket, None, len, []) == "child"
        both = [probe.runtime.run_offloaded_for(ticket, None, len, []) for _ in range(2)]
        assert await asyncio.gather(*both) == ["child", "child"]
    ticket.close()
    assert probe.runtime._heavy.held == probe.light.held == 0
