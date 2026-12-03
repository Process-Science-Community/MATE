"""Storage generations (04-state-storage §3.4, step S6) against moto S3 and the app DB.

``pg_parity``: SQLite in the api lane, Postgres in the pg lane, through the real
``get_sync_engine``. Each "pod" is a ``GenerationStore`` with its own data dir (its
own local cache, stamps and in-process state), all on one database and one bucket,
which is exactly what separate pods share. Cross-engine cases (separate Postgres
sessions per pod, a real network cut) live in ``tests/pg/test_storage_coherence.py``.

The last group drives the ``storage.sync`` entry points the existing callers use
(ResultCache, ingest, log delete, user delete, hub purge, the cache reaper) through
the process default store in S3 mode.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

from mate.api.db.engine import create_sync_engine, get_sync_engine
from mate.api.db.models import EventLog, StorageGeneration
from mate.api.db.resilience import DatabaseUnavailable
from mate.api.modules.event_log_access import file_identity
from mate.api.storage import generations as gens
from mate.api.storage import s3
from mate.api.storage.config import StorageSettings
from mate.api.storage.generations import (
    GenerationStore,
    StaleGeneration,
    StorageKeyDeleted,
)

from .conftest import TEST_USER_ID

pytestmark = pytest.mark.pg_parity


# --------------------------------------------------------------------------- #
# Fixtures: one moto server per module, a bucket per test, pods as stores.
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def moto_endpoint() -> Iterator[str]:
    from moto.server import ThreadedMotoServer

    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    try:
        yield f"http://{host}:{port}"
    finally:
        server.stop()


@pytest.fixture
def bucket(moto_endpoint: str) -> StorageSettings:
    settings = StorageSettings(
        mode="s3",
        endpoint_url=moto_endpoint,
        bucket=f"gen-{uuid.uuid4().hex[:12]}",
        region="us-east-1",
        access_key="test",
        secret_key="test",
        path_style=True,
        use_ssl=False,
        prefix="mate",
    )
    s3.make_client(settings).create_bucket(Bucket=settings.bucket)
    return settings


class Pods:
    def __init__(self, root: Path, storage: StorageSettings) -> None:
        self.root = root
        self.storage = storage

    def pod(self, name: str, **kw: Any) -> GenerationStore:
        return GenerationStore(
            data_dir=self.root / name, storage=self.storage, pod=f"pod-{name}", **kw
        )


@pytest.fixture
def pods(tmp_path: Path, bucket: StorageSettings) -> Pods:
    return Pods(tmp_path, bucket)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _make_log(*, deleted: bool = False) -> str:
    log_id = str(uuid.uuid4())
    with get_sync_engine().begin() as conn:
        conn.execute(
            EventLog.__table__.insert().values(
                id=log_id,
                user_id=TEST_USER_ID,
                name="gen",
                log_model="event",
                status="ready",
                mapping_needs_review=False,
                position=0,
                data_revision=0,
                created_at=_now(),
                deleted_at=_now() if deleted else None,
            )
        )
    return log_id


def _soft_delete(log_id: str) -> None:
    with get_sync_engine().begin() as conn:
        conn.execute(
            update(EventLog.__table__).where(EventLog.id == log_id).values(deleted_at=_now())
        )


def log_rel(log_id: str) -> str:
    return f"users/{TEST_USER_ID}/event_logs/{log_id}"


def results_rel(log_id: str, module: str = "perf") -> str:
    return f"users/{TEST_USER_ID}/module_results/{log_id}/{module}"


def hub_rel() -> str:
    return f"datasets/{uuid.uuid4().hex}/r1/data"


def at(store: GenerationStore, rel: str) -> Path:
    return store.data_dir / rel


def write(d: Path, rel: str, data: bytes) -> None:
    p = d / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def _row(key: str) -> Any:
    with get_sync_engine().connect() as conn:
        return conn.execute(
            select(StorageGeneration.__table__).where(StorageGeneration.key == key)
        ).first()


def _make_due(key: str) -> None:
    """Move the row's GC due time into the past (time passing, as far as GC sees it)."""
    with get_sync_engine().begin() as conn:
        conn.execute(
            update(StorageGeneration.__table__)
            .where(StorageGeneration.key == key)
            .values(gc_after=datetime(2000, 1, 1))
        )


def _objects(storage: StorageSettings, key: str) -> set[str]:
    return {o.key[len(key) :] for o in s3.list_objects(key, storage)}


# --------------------------------------------------------------------------- #
# Coherence between pods (04 §3.4.2-3.4.5)
# --------------------------------------------------------------------------- #


def test_cross_pod_read_sees_edit_immediately(pods: Pods) -> None:
    """An edit persisted on pod A is what pod B's very next hydrate returns, although
    B already holds a warm local copy of the previous generation."""
    a, b = pods.pod("a"), pods.pod("b")
    rel = log_rel(_make_log())
    write(at(a, rel), "events.parquet", b"v1")
    write(at(a, rel), "ocel/objects.parquet", b"objects")
    assert a.persist(at(a, rel)) == 1

    b.hydrate(at(b, rel))
    assert (at(b, rel) / "events.parquet").read_bytes() == b"v1"
    assert (at(b, rel) / "ocel" / "objects.parquet").read_bytes() == b"objects"

    write(at(a, rel), "events.parquet", b"v2 edited")
    (at(a, rel) / "ocel" / "objects.parquet").unlink()
    assert a.persist(at(a, rel)) == 2

    b.hydrate(at(b, rel))
    assert (at(b, rel) / "events.parquet").read_bytes() == b"v2 edited"
    assert not (at(b, rel) / "ocel" / "objects.parquet").exists()
    assert b.local_generation(at(b, rel)) == 2
    assert b.is_local_clean(at(b, rel))


def test_stale_pod_replace_persist_raises_stale_generation(pods: Pods) -> None:
    """A whole-dir writer whose copy predates the current generation is refused
    (no lost update), and the remote content stays the newer writer's."""
    a, b, c = pods.pod("a"), pods.pod("b"), pods.pod("c")
    rel = log_rel(_make_log())
    write(at(a, rel), "events.parquet", b"base")
    a.persist(at(a, rel))
    b.hydrate(at(b, rel))

    write(at(a, rel), "events.parquet", b"edit by a")
    assert a.persist(at(a, rel)) == 2
    write(at(b, rel), "events.parquet", b"edit by b on gen 1")
    with pytest.raises(StaleGeneration) as err:
        b.persist(at(b, rel))
    assert (err.value.local_gen, err.value.remote_gen) == (1, 2)

    c.hydrate(at(c, rel))
    assert (at(c, rel) / "events.parquet").read_bytes() == b"edit by a"
    # B's unpersisted edit is a local write: a hydrate never overwrites it.
    b.hydrate(at(b, rel))
    assert (at(b, rel) / "events.parquet").read_bytes() == b"edit by b on gen 1"
    assert not b.is_local_clean(at(b, rel))


def test_merge_persist_keeps_other_pods_keys(pods: Pods) -> None:
    """Two pods each add a result to the same module dir without having seen the
    other's: both survive, and either pod's next hydrate fetches the other's."""
    a, b, c = pods.pod("a"), pods.pod("b"), pods.pod("c")
    rel = results_rel(_make_log())
    write(at(a, rel), "dfg.json", b'{"from":"a"}')
    write(at(b, rel), "stats.json", b'{"from":"b"}')
    assert a.persist(at(a, rel), mode="merge", changed=["dfg.json"]) == 1
    assert b.persist(at(b, rel), mode="merge", changed=["stats.json"]) == 2

    manifest = a.current_manifest(a.rel_key(at(a, rel)))
    assert manifest is not None and set(manifest.files) == {"dfg.json", "stats.json"}
    for pod in (a, b, c):
        pod.hydrate(at(pod, rel))
        assert (at(pod, rel) / "dfg.json").read_bytes() == b'{"from":"a"}'
        assert (at(pod, rel) / "stats.json").read_bytes() == b'{"from":"b"}'


def test_clear_not_resurrected_by_stale_pod_merge(pods: Pods) -> None:
    """After A clears a result dir, a set from pod B (whose local copy still holds the
    cleared results) publishes only B's new key; B's stale copies are dropped."""
    a, b = pods.pod("a"), pods.pod("b")
    rel = results_rel(_make_log())
    for name in ("x.json", "y.json"):
        write(at(a, rel), name, name.encode())
    a.persist(at(a, rel), mode="merge", changed=["x.json", "y.json"])
    b.hydrate(at(b, rel))
    assert (at(b, rel) / "x.json").exists()

    a.persist(at(a, rel), mode="merge", deleted=["x.json", "y.json"])
    assert not (at(a, rel) / "x.json").exists()

    write(at(b, rel), "z.json", b"z")
    b.persist(at(b, rel), mode="merge", changed=["z.json"])
    manifest = b.current_manifest(b.rel_key(at(b, rel)))
    assert manifest is not None and set(manifest.files) == {"z.json"}
    b.hydrate(at(b, rel))
    assert sorted(p.name for p in at(b, rel).iterdir() if p.is_file()) == [
        gens.STAMP_NAME,
        "z.json",
    ]


def test_tombstoned_key_refuses_persist(pods: Pods) -> None:
    """A deleted dir is never resurrected by a pod that still has it: persist refuses
    in either mode and that pod's next hydrate wipes its copy."""
    a, b = pods.pod("a"), pods.pod("b")
    rel = log_rel(_make_log())
    write(at(a, rel), "events.parquet", b"data")
    write(at(a, rel), "original.csv", b"a,b")
    a.persist(at(a, rel))
    b.hydrate(at(b, rel))
    key = a.rel_key(at(a, rel))

    a.tombstone_dir(at(a, rel))
    assert not at(a, rel).exists()
    assert _objects(pods.storage, key) == set()
    row = _row(key)
    assert row.deleted_at is not None and row.manifest == {"v": 1, "files": {}}

    write(at(b, rel), "events.parquet", b"stale writer")
    with pytest.raises(StorageKeyDeleted):
        b.persist(at(b, rel))
    with pytest.raises(StorageKeyDeleted):
        b.persist(at(b, rel), mode="merge", changed=["events.parquet"])
    assert _row(key).deleted_at is not None
    b.hydrate(at(b, rel))
    assert not at(b, rel).exists()


def test_persist_for_missing_log_refused(pods: Pods) -> None:
    """The first persist of a log-owned key needs a live log row: a writer for a log
    that never existed or was deleted creates no key and uploads nothing visible."""
    a = pods.pod("a")
    for log_id, rel in [
        (missing := str(uuid.uuid4()), log_rel(missing)),
        (gone := _make_log(deleted=True), results_rel(gone)),
    ]:
        write(at(a, rel), "events.parquet", b"orphan")
        with pytest.raises(StorageKeyDeleted):
            a.persist(at(a, rel))
        assert _row(a.rel_key(at(a, rel))) is None, log_id

    live = log_rel(_make_log())
    write(at(a, live), "events.parquet", b"ok")
    assert a.persist(at(a, live)) == 1


def test_fence_refusal_aborts_persist_without_trace(pods: Pods) -> None:
    """The Jobs-track fence (04 §4.4) runs after the upload and before the commit: a
    superseded run's write leaves the generation, the bucket and the local stamp as
    they were, and the fresh objects are removed at once rather than waiting for GC."""

    class SupersededError(Exception):
        pass

    def refuse() -> None:
        raise SupersededError

    a = pods.pod("a")
    rel = results_rel(_make_log())
    d = at(a, rel)
    write(d, "dfg.json", b"current")
    a.persist(d, mode="merge", changed=["dfg.json"])
    key = a.rel_key(d)
    before = _objects(pods.storage, key)

    write(d, "dfg.json", b"from a superseded run")
    with pytest.raises(SupersededError):
        a.persist(d, mode="merge", changed=["dfg.json"], fence=refuse)
    manifest = a.current_manifest(key)
    assert manifest is not None and manifest.gen == 1
    assert _objects(pods.storage, key) == before
    assert a.local_generation(d) == 1


def test_hydrate_swaps_files_atomically_and_changes_identity(pods: Pods) -> None:
    """A reader that has the file open keeps reading the old generation's bytes; the
    path then names a new file with a new identity, so identity-keyed caches
    (``file_identity``, inode) cannot serve the old content for it."""
    a, b = pods.pod("a"), pods.pod("b")
    rel = hub_rel()
    write(at(a, rel), "events.parquet", b"AAAA")
    a.persist(at(a, rel))
    b.hydrate(at(b, rel))
    path = at(b, rel) / "events.parquet"
    before, ino = file_identity(path), os.stat(path).st_ino

    write(at(a, rel), "events.parquet", b"BBBB")  # same size
    a.persist(at(a, rel))
    with path.open("rb") as held:
        b.hydrate(at(b, rel))
        assert held.read() == b"AAAA"
    assert path.read_bytes() == b"BBBB"
    assert file_identity(path) != before
    assert os.stat(path).st_ino != ino
    assert not [p for p in at(b, rel).iterdir() if p.name.startswith(".mate-tmp-")]


def test_gc_deletes_only_unreferenced_objects_past_grace(pods: Pods) -> None:
    """GC removes objects no manifest references once they are older than the grace
    period; referenced objects, the out-of-band original and young garbage stay."""
    a = pods.pod("a", gc_grace_s=0)
    rel = hub_rel()
    d = at(a, rel)
    key = a.rel_key(d)
    write(d, "events.parquet", b"v1")
    write(d, "original.csv", b"raw")
    a.persist(d)
    write(d, "events.parquet", b"v2!")
    a.persist(d)
    s3.make_client(pods.storage).put_object(
        Bucket=pods.storage.bucket, Key=f"{key}o/crashed-writer~1", Body=b"x"
    )
    current = a.current_manifest(key)
    assert current is not None
    live = current.files["events.parquet"].obj
    assert len(_objects(pods.storage, key)) == 4  # v1, v2, orphan, original

    a.gc_grace_s = 3600  # everything is younger than the grace period
    assert a.gc_once() == 0
    assert len(_objects(pods.storage, key)) == 4
    assert _row(key).gc_after is not None  # still due once the garbage ages

    _make_due(key)  # an hour passes for the row
    a.gc_grace_s = 0
    assert a.gc_once() == 2
    assert _objects(pods.storage, key) == {live, "original.csv"}
    assert _row(key).gc_after is None

    b = pods.pod("b")
    b.hydrate(at(b, rel))
    assert (at(b, rel) / "events.parquet").read_bytes() == b"v2!"


def test_gc_drops_expired_tombstone_once_its_prefix_is_empty(pods: Pods) -> None:
    """An expired tombstone stays while anything is left under its prefix (here an
    object a stale writer uploaded after the delete, still inside the grace period)
    and goes once GC has emptied the prefix."""
    a = pods.pod("a", gc_grace_s=3600, tombstone_ttl_s=0)
    rel = hub_rel()
    d = at(a, rel)
    key = a.rel_key(d)
    write(d, "events.parquet", b"v1")
    a.persist(d)
    a.tombstone_dir(d)
    s3.make_client(pods.storage).put_object(
        Bucket=pods.storage.bucket, Key=f"{key}o/late-upload~1", Body=b"x"
    )
    assert a.gc_once() == 0
    assert _objects(pods.storage, key) == {"o/late-upload~1"}
    assert _row(key) is not None

    _make_due(key)
    a.gc_grace_s = 0
    assert a.gc_once() == 1
    assert _objects(pods.storage, key) == set()
    assert _row(key) is None


def test_hydrate_serves_stamped_local_when_db_down(pods: Pods) -> None:
    """With the database unreachable a pod keeps serving its stamped local copy; a dir
    it never had raises ``DatabaseUnavailable`` (503) instead of serving nothing."""
    a, b = pods.pod("a"), pods.pod("b")
    rel = hub_rel()
    write(at(a, rel), "events.parquet", b"v1")
    a.persist(at(a, rel))
    b.hydrate(at(b, rel))

    dead = create_sync_engine("postgresql+asyncpg://mate:x@127.0.0.1:1/mate")
    try:
        b_down = GenerationStore(
            data_dir=b.data_dir, storage=pods.storage, engine=dead, hydrate_db_deadline_s=0.3
        )
        b_down.hydrate(at(b, rel))
        assert (at(b, rel) / "events.parquet").read_bytes() == b"v1"

        cold = GenerationStore(
            data_dir=pods.root / "cold",
            storage=pods.storage,
            engine=dead,
            hydrate_db_deadline_s=0.3,
        )
        with pytest.raises(DatabaseUnavailable):
            cold.hydrate(at(cold, rel))
        assert not (at(cold, rel) / "events.parquet").exists()
    finally:
        dead.dispose()


# --------------------------------------------------------------------------- #
# The storage.sync entry points the existing callers use (default store, S3 mode)
# --------------------------------------------------------------------------- #


@pytest.fixture
def s3_mode(bucket: StorageSettings, monkeypatch: pytest.MonkeyPatch) -> Iterator[StorageSettings]:
    from mate.api import config
    from mate.api.storage import config as storage_config

    env = {
        "STORAGE_MODE": "s3",
        "STORAGE_S3_ENDPOINT": bucket.endpoint_url or "",
        "STORAGE_S3_BUCKET": bucket.bucket or "",
        "STORAGE_S3_ACCESS_KEY": "test",
        "STORAGE_S3_SECRET_KEY": "test",
        "STORAGE_S3_REGION": "us-east-1",
        "STORAGE_S3_USE_SSL": "false",
        "STORAGE_S3_PREFIX": "mate",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    config.get_settings.cache_clear()
    storage_config.invalidate()
    yield bucket
    monkeypatch.undo()
    config.get_settings.cache_clear()
    storage_config.invalidate()


def _evict(d: Path) -> None:
    """What the cache reaper does to a cold dir (eviction.py ``_evict_dir``)."""
    import shutil

    from mate.api.storage import eviction
    from mate.api.storage import sync as storage_sync

    assert eviction._remote_has_copy(d)  # pyright: ignore[reportPrivateUsage]
    shutil.rmtree(d)
    storage_sync.forget(d)


async def test_result_cache_set_get_clear_in_s3_mode(s3_mode: StorageSettings) -> None:
    """ResultCache (cache.py set -> persist, get -> hydrate, clear -> delete_dir_remote
    + persist of the kept ``__*`` entries) round-trips through S3, and a recompute
    after a clear can write again (a clear is not a tombstone while the log lives)."""
    from mate.api.modules.cache import ResultCache

    log_id = _make_log()
    cache = ResultCache(log_id, "perf", TEST_USER_ID)
    await cache.set("dfg", {"n": 1})
    await cache.set("__ai_guidance", {"g": 1})
    _evict(cache.dir)
    assert await cache.get("dfg") == {"n": 1}

    cache.clear(keep_reserved=True)
    _evict(cache.dir)
    assert await cache.get("dfg") is None
    assert await cache.get("__ai_guidance") == {"g": 1}

    await cache.set("dfg", {"n": 2})
    cache.clear()
    await cache.set("stats", {"s": 1})
    _evict(cache.dir)
    assert await cache.get("dfg") is None
    assert await cache.get("__ai_guidance") is None
    assert await cache.get("stats") == {"s": 1}


async def test_log_callers_persist_hydrate_original_and_delete_in_s3_mode(
    s3_mode: StorageSettings,
) -> None:
    """The log-dir path: import/duplicate ``persist_log`` uploads data plus the
    retained original; a cold read (``hydrate_log``) skips the original until
    ``hydrate_original``; log delete (``delete_log`` + results ``delete_dir_remote``)
    tombstones both and a late writer of the deleted log is refused."""
    from mate.api.config import get_settings
    from mate.api.storage import sync as storage_sync

    log_id = _make_log()
    settings = get_settings()
    d = settings.event_logs_dir_for(TEST_USER_ID) / log_id
    results = settings.module_results_dir_for(TEST_USER_ID) / log_id / "perf"
    write(d, "events.parquet", b"events")
    write(d, "original.csv", b"raw,upload")
    write(results, "dfg.json", b"{}")
    assert await storage_sync.persist_log(TEST_USER_ID, log_id) == 1
    await storage_sync.persist_dir(results)
    key = storage_sync.rel_key(d)
    assert "original.csv" in _objects(s3_mode, key)

    _evict(d)
    await storage_sync.hydrate_log(TEST_USER_ID, log_id)
    assert (d / "events.parquet").read_bytes() == b"events"
    assert not (d / "original.csv").exists()
    await storage_sync.hydrate_original(TEST_USER_ID, log_id)
    assert (d / "original.csv").read_bytes() == b"raw,upload"

    _soft_delete(log_id)
    await storage_sync.delete_log(TEST_USER_ID, log_id)
    await storage_sync.delete_dir_remote(results.parent)
    for k in (key, storage_sync.rel_key(results)):
        assert _row(k).deleted_at is not None
        assert _objects(s3_mode, k) == set()
    write(results, "dfg.json", b"{}")
    with pytest.raises(StorageKeyDeleted):
        await storage_sync.persist_dir(results)


async def test_parent_dir_delete_tombstones_every_key_below(s3_mode: StorageSettings) -> None:
    """User deletion and hub purge delete a parent dir (``delete_dir_remote`` on
    ``users/{u}/`` or ``datasets/{id}/r{n}/``): every generation key under it is
    tombstoned, so no pod can serve or rewrite any of it."""
    from mate.api.config import get_settings
    from mate.api.storage import sync as storage_sync

    rev = get_settings().datasets_dir / uuid.uuid4().hex / "r1"
    for sub in ("data", "results/perf"):
        write(rev / sub, "x.parquet", b"x")
        storage_sync.persist_dir_sync(rev / sub)
    storage_sync.delete_dir_remote_sync(rev)
    for sub in ("data", "results/perf"):
        assert _row(storage_sync.rel_key(rev / sub)).deleted_at is not None
    assert _objects(s3_mode, storage_sync.rel_key(rev)) == set()
    write(rev / "data", "x.parquet", b"late")
    with pytest.raises(StorageKeyDeleted):
        storage_sync.persist_dir_sync(rev / "data")


def test_local_mode_is_a_no_op(tmp_path: Path) -> None:
    """Without S3 every entry point keeps today's behaviour: nothing written to the
    DB, no stamp, persist returns 0."""
    from mate.api.config import get_settings
    from mate.api.storage import sync as storage_sync

    d = get_settings().datasets_dir / uuid.uuid4().hex / "r1" / "data"
    write(d, "x.parquet", b"x")
    assert storage_sync.persist_dir_sync(d) == 0
    storage_sync.hydrate_dir_sync(d, include_original=True)
    storage_sync.delete_dir_remote_sync(d)
    assert (d / "x.parquet").read_bytes() == b"x"
    assert not (d / gens.STAMP_NAME).exists()
    assert _row(storage_sync.rel_key(d)) is None
