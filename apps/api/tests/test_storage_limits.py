"""Storage limits per user and the free-space floor (storage/admission.py, free_space.py).

Every way data gets in is listed once in ``_ways_in`` and must be refused with 507 both for
a user who is full and on a server that is, while reading and deleting keep working.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4

import httpx
import pytest
from httpx import AsyncClient, Response

from mate.api.config import get_settings
from mate.api.storage import admission, free_space, quota
from mate.api.storage.config import StorageSettings
from mate.api.storage.free_space import StorageRefusedError
from mate.api.storage.s3 import Usage

from .conftest import act_as, multi_user_client
from .hub_support import card
from .test_module_processing import import_sample, wait_until

FIXTURES = Path(__file__).parent / "fixtures"
CSV = (FIXTURES / "sample.csv").read_bytes()
MOD = "precompute_mod"
ADMIN = ("user", "admin")

pytestmark = pytest.mark.asyncio


class World(NamedTuple):
    client: AsyncClient
    state: dict[str, Any]
    user: str
    log_id: str
    dataset: str
    watch_id: str
    watch_dir: Path


@pytest.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    """A fresh user with one ready log, a dataset to copy and a watched folder with a file."""
    user = str(uuid4())
    async with multi_user_client((user,), mods=(MOD, "sample_mod"), tmp_path=tmp_path) as (
        c,
        state,
    ):
        act_as(state, user, ADMIN)
        log_id = await import_sample(c, name="mine")
        published = await c.post(
            "/api/v1/hub/datasets",
            json={
                "source_log_id": log_id,
                "namespace": f"n{uuid4().hex[:8]}",
                "name": "log",
                **card(),
            },
        )
        assert published.status_code == 201, published.text
        watch_dir = tmp_path / "watched"
        watch_dir.mkdir()
        (watch_dir / "a.csv").write_bytes(CSV)
        watch = await c.post(
            "/api/v1/watched-folders",
            json={"name": "w", "source_path": str(watch_dir), "mode": "manual"},
        )
        assert watch.status_code == 201, watch.text
        from mate.api.services import log_aggregates

        reply = httpx.MockTransport(lambda _r: Response(200, stream=httpx.ByteStream(CSV)))
        monkeypatch.setattr(log_aggregates, "PublicOnlyTransport", lambda: reply)
        yield World(c, state, user, log_id, published.json()["slug"], watch.json()["id"], watch_dir)


def _file(name: str = "x.csv", data: bytes = CSV) -> dict[str, Any]:
    return {"file": (name, data, "application/octet-stream")}


def _ways_in(w: World) -> dict[str, Callable[[], Awaitable[Response]]]:
    c = w.client
    return {
        "stage": lambda: c.post("/api/v1/event-logs/stage", files=_file()),
        "upload": lambda: c.post("/api/v1/event-logs", files=_file()),
        "url": lambda: c.post(
            "/api/v1/event-logs/from-url", json={"url": "https://93.184.216.34/log.csv"}
        ),
        "duplicate": lambda: c.post(f"/api/v1/event-logs/{w.log_id}/duplicate"),
        "reimport": lambda: c.post(f"/api/v1/event-logs/{w.log_id}/reimport"),
        "remap": lambda: c.post(
            f"/api/v1/event-logs/{w.log_id}/remap",
            json={"case_id": "case_id", "activity": "activity", "timestamp": "timestamp"},
        ),
        "dataset": lambda: c.post(f"/api/v1/hub/datasets/{w.dataset}/use", json={"new_copy": True}),
        "module": lambda: c.post("/api/v1/modules/install", files=_file("m.zip", b"PK")),
        "file for a module": lambda: c.post(
            f"/api/v1/modules/sample_mod/attachment?log_id={w.log_id}", files=_file()
        ),
    }


def _log_dirs(user: str) -> set[str]:
    return {p.name for p in get_settings().event_logs_dir_for(user).iterdir()}


async def _assert_reading_and_deleting_work(w: World) -> None:
    c = w.client
    for path in ("", "/events", "/variants", "/activities", "/original"):
        r = await c.get(f"/api/v1/event-logs/{w.log_id}{path}")
        assert r.status_code == 200, f"{path}: {r.text}"
    assert (await c.delete(f"/api/v1/event-logs/{w.log_id}")).status_code == 204


async def test_a_full_account_takes_nothing_in_until_something_is_deleted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _log_dirs(world.user)
    monkeypatch.setattr(get_settings(), "user_storage_quota_bytes", 1)
    for name, call in _ways_in(world).items():
        r = await call()
        assert r.status_code == 507, f"{name}: {r.status_code} {r.text}"
        assert "Your storage is full" in r.json()["detail"], name
    scan = (await world.client.post(f"/api/v1/watched-folders/{world.watch_id}/scan")).json()
    assert (scan["imported"], scan["failed"]) == (0, 1)
    watch = (await world.client.get(f"/api/v1/watched-folders/{world.watch_id}")).json()
    assert "Your storage is full" in watch["last_error"]
    assert _log_dirs(world.user) == before  # nothing left behind

    await _assert_reading_and_deleting_work(world)
    monkeypatch.setattr(get_settings(), "user_storage_quota_bytes", 100_000)
    assert (await world.client.post("/api/v1/event-logs", files=_file())).status_code == 202


async def test_low_disk_space_pauses_writes_but_not_reading_and_deleting(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk = shutil.disk_usage(get_settings().data_dir)
    monkeypatch.setattr(get_settings(), "storage_min_free_bytes", 1024**3)
    monkeypatch.setattr(
        free_space.shutil,
        "disk_usage",
        lambda _path: type(disk)(100 * 1024**3, 100 * 1024**3 - 1024, 1024),
    )
    for name, call in _ways_in(world).items():
        r = await call()
        assert r.status_code == 507, f"{name}: {r.status_code} {r.text}"
        assert "low on disk space" in r.json()["detail"], name
    edit = await world.client.patch(
        f"/api/v1/event-logs/{world.log_id}/events/0", json={"field": "resource", "value": "z"}
    )
    assert edit.status_code == 507, edit.text
    assert (await world.client.get("/api/v1/system/quota")).json()["accepting_data"] is False

    # A calculation fails with the same message instead of filling the disk.
    run = await world.client.post(f"/api/v1/event-logs/{world.log_id}/module-runs/{MOD}")
    assert run.status_code == 200, run.text

    async def _failed() -> bool:
        runs = (await world.client.get(f"/api/v1/event-logs/{world.log_id}/module-runs")).json()
        return any("low on disk space" in (r.get("error") or "") for r in runs)

    await wait_until(_failed, what="the calculation to be refused")
    await _assert_reading_and_deleting_work(world)


async def test_an_import_that_waited_while_the_disk_filled_up_says_so_on_the_log(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mate.api.ingest import dispatch

    async def refuse(_user: str) -> None:
        raise StorageRefusedError("The server is low on disk space.")

    monkeypatch.setattr(dispatch, "ensure_within_limits", refuse)
    created = (await world.client.post("/api/v1/event-logs", files=_file())).json()

    async def _failed() -> bool:
        log = (await world.client.get(f"/api/v1/event-logs/{created['log_id']}")).json()
        return log["status"] == "failed" and log["error"] == "The server is low on disk space."

    await wait_until(_failed, what="the log to show the failed import")


async def test_uploads_that_start_together_share_the_remaining_space(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limits, usage = await admission.usage_of(world.user)
    room = len(CSV) * 2 + 10
    monkeypatch.setattr(get_settings(), "user_storage_quota_bytes", usage.total_bytes + room)
    replies = await asyncio.gather(
        *(world.client.post("/api/v1/event-logs/stage", files=_file()) for _ in range(6))
    )
    assert sorted(r.status_code for r in replies) == [200, 200, 507, 507, 507, 507]


async def test_uploads_that_start_together_share_the_remaining_logs(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "user_max_event_logs", 3)  # one exists
    replies = await asyncio.gather(
        *(world.client.post("/api/v1/event-logs", files=_file()) for _ in range(5))
    )
    assert sorted(r.status_code for r in replies) == [202, 202, 507, 507, 507]
    assert (
        "at most 3 event logs" in next(r for r in replies if r.status_code == 507).json()["detail"]
    )


async def test_a_download_of_unknown_length_stops_at_the_limit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mate.api.services import log_aggregates

    sent = 0

    async def endless() -> AsyncIterator[bytes]:
        nonlocal sent
        while sent < 50 * 1024**2:
            sent += 1024**2
            yield b"a" * 1024**2

    reply = httpx.MockTransport(lambda _r: Response(200, content=endless()))
    monkeypatch.setattr(log_aggregates, "PublicOnlyTransport", lambda: reply)
    _limits, usage = await admission.usage_of(world.user)
    before = _log_dirs(world.user)
    monkeypatch.setattr(get_settings(), "user_storage_quota_bytes", usage.total_bytes + 3 * 1024**2)
    r = await _ways_in(world)["url"]()
    assert r.status_code == 507, r.text
    assert sent < 6 * 1024**2
    assert _log_dirs(world.user) == before


async def test_a_server_that_never_finishes_holds_neither_a_place_nor_files(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mate.api.services import log_aggregates

    async def drip() -> AsyncIterator[bytes]:
        while True:
            yield b"a"
            await asyncio.sleep(0.02)

    reply = httpx.MockTransport(lambda _r: Response(200, content=drip()))
    monkeypatch.setattr(log_aggregates, "PublicOnlyTransport", lambda: reply)
    monkeypatch.setattr(log_aggregates, "_DOWNLOAD_SECONDS", 1)
    monkeypatch.setattr(get_settings(), "max_uploads_per_user", 2)
    before = _log_dirs(world.user)
    async with asyncio.timeout(10):
        replies = await asyncio.gather(*(_ways_in(world)["url"]() for _ in range(3)))
    assert sorted(r.status_code for r in replies) == [400, 400, 429]
    assert _log_dirs(world.user) == before


async def test_a_source_file_that_cannot_be_read_leaves_nothing_behind(world: World) -> None:
    (world.watch_dir / "a.csv").unlink()
    (world.watch_dir / "broken.zip").write_bytes(b"PK\x03\x04 not a zip")
    before = _log_dirs(world.user)
    for _ in range(2):  # a continuous watch tries again on every scan
        r = await world.client.post(f"/api/v1/watched-folders/{world.watch_id}/scan")
        assert r.json()["failed"] == 1, r.text
    assert _log_dirs(world.user) == before


async def test_only_an_admin_sets_limits_and_they_apply_at_once(world: World) -> None:
    c, url = world.client, f"/api/v1/admin/users/{world.user}/storage-limit"
    act_as(world.state, world.user)
    assert (await c.put(url, json={"max_bytes": 0, "max_logs": 0})).status_code == 403
    act_as(world.state, world.user, ADMIN)
    r = await c.put(url, json={"max_bytes": 1, "max_logs": 7})
    assert r.status_code == 200, r.text
    act_as(world.state, world.user)
    mine = (await c.get("/api/v1/system/quota")).json()
    assert (mine["max_bytes"], mine["max_event_logs"], mine["event_logs"]) == (1, 7, 1)
    assert mine["used_bytes"] >= len(CSV)
    assert (await c.post("/api/v1/event-logs", files=_file())).status_code == 507
    act_as(world.state, world.user, ADMIN)
    await c.put(url, json={"max_bytes": 0, "max_logs": None})  # unlimited, default
    detail = (await c.get(f"/api/v1/admin/users/{world.user}")).json()["storage_limit"]
    assert detail == {
        "max_bytes": None,
        "max_logs": None,
        "custom_max_bytes": 0,
        "custom_max_logs": None,
    }
    assert (await c.post("/api/v1/event-logs", files=_file())).status_code == 202


async def test_an_uploaded_module_counts_for_its_uploader(world: World) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import ModuleReview

    module_id = f"up_{uuid4().hex[:8]}"
    async with get_sessionmaker()() as session:
        session.add(
            ModuleReview(module_id=module_id, version="1", content_hash="x", uploader_id=world.user)
        )
        await session.commit()
    folder = get_settings().uploaded_modules_dir / module_id
    folder.mkdir(parents=True)
    (folder / "module.py").write_bytes(b"x" * 5000)
    _limits, usage = await admission.usage_of(world.user)
    assert usage.module_bytes == 5000


async def test_with_s3_the_bucket_counts_not_the_evicted_local_copy(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def usage(prefix: str) -> Usage:
        asked.append(prefix)
        return Usage(used_bytes=10**12, object_count=1)

    monkeypatch.setattr(quota.s3, "usage", usage)
    monkeypatch.setattr(
        quota,
        "get_storage_settings",
        lambda: StorageSettings(mode="s3", bucket="b", prefix="mate"),
    )
    quota.invalidate_usage_cache()
    _limits, measured = await admission.usage_of(world.user)
    quota.invalidate_usage_cache()
    assert asked == [f"mate/users/{world.user}"]
    assert measured.total_bytes >= 10**12


async def test_trying_out_filters_keeps_a_bounded_number_of_results(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mate.api.modules import cache

    monkeypatch.setattr(cache, "MAX_FILTER_VARIANTS", 3)
    for i in range(6):
        await cache.ResultCache(world.log_id, MOD, world.user, variant=f"f{i}").set("r", {"i": i})
    kept = cache.ResultCache(world.log_id, MOD, world.user).dir.glob("_v_*")
    assert len(list(kept)) == 3
    newest = cache.ResultCache(world.log_id, MOD, world.user, variant="f5")
    assert await newest.get("r") == {"i": 5}
