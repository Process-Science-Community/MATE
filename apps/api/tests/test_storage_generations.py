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

import contextlib
import os
import uuid
from collections.abc import AsyncIterator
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

_REPO = Path(__file__).resolve().parents[3]


# --------------------------------------------------------------------------- #
# Fixtures: pods as stores (``moto_endpoint``/``bucket``/``s3_mode`` in conftest).
# --------------------------------------------------------------------------- #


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
                log_model="case_centric",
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
    # B's refused edit is not a write in flight any more: it is a leftover, and B's
    # next hydrate serves the committed generation instead of uncommitted bytes.
    b.hydrate(at(b, rel))
    assert (at(b, rel) / "events.parquet").read_bytes() == b"edit by a"
    assert b.is_local_clean(at(b, rel))


def test_hydrate_during_a_pending_write_keeps_its_base_generation(pods: Pods) -> None:
    """Lost-update guard (04 §3.4.5): a hydrate on pod B while B's edit of gen 1 is
    in flight keeps the edit and does not move B's base generation on to A's gen 2.
    B's persist is then refused instead of publishing gen-1 data over A's commit;
    the refused write is rolled back and B serves A's data."""
    a, b, c = pods.pod("a"), pods.pod("b"), pods.pod("c")
    rel = log_rel(_make_log())
    db = at(b, rel)
    write(at(a, rel), "events.parquet", b"base")
    write(at(a, rel), "cases.parquet", b"cases v1")
    a.persist(at(a, rel))
    b.hydrate(db)

    with pytest.raises(StaleGeneration), b.writing(db):
        write(db, "events.parquet", b"edit by b on gen 1")
        write(at(a, rel), "cases.parquet", b"cases by a")
        assert a.persist(at(a, rel)) == 2
        b.hydrate(db)  # the events-table poll, between B's write and its persist
        assert (db / "events.parquet").read_bytes() == b"edit by b on gen 1"
        assert (db / "cases.parquet").read_bytes() == b"cases by a"  # clean: refreshed
        assert b.local_generation(db) == 1
        b.persist(db)

    c.hydrate(at(c, rel))
    assert (at(c, rel) / "cases.parquet").read_bytes() == b"cases by a"
    assert (at(c, rel) / "events.parquet").read_bytes() == b"base"
    assert b.unpublished(db) == []  # rolled back
    b.hydrate(db)
    assert (db / "events.parquet").read_bytes() == b"base"
    assert b.is_local_clean(db)


def test_failed_persist_rolls_back_the_local_write(pods: Pods) -> None:
    """A write whose persist fails (here the Jobs-track fence) leaves no uncommitted
    file behind on the writer's pod: the next read serves the committed bytes and
    a later persist of that pod cannot republish the failed write."""

    class SupersededError(Exception):
        pass

    def refuse() -> None:
        raise SupersededError

    a = pods.pod("a")
    rel = results_rel(_make_log())
    d = at(a, rel)
    write(d, "dfg.json", b"committed")
    a.persist(d, mode="merge", changed=["dfg.json"])

    with pytest.raises(SupersededError), a.writing(d, ["dfg.json", "new.json"]):
        write(d, "dfg.json", b"superseded run")
        write(d, "new.json", b"superseded run")
        a.persist(d, mode="merge", changed=["dfg.json", "new.json"], fence=refuse)
    assert not (d / "dfg.json").exists()
    assert not (d / "new.json").exists()
    assert a.unpublished(d) == []
    a.hydrate(d)
    assert (d / "dfg.json").read_bytes() == b"committed"
    assert a.is_local_clean(d)


def test_merge_keeps_stale_clean_copies_refreshable(pods: Pods) -> None:
    """B holds a clean copy of x.json from gen 1; A replaces x.json; B then merges
    another key. B's copy of x.json is still known as a (stale) clean copy: it is
    not mistaken for a write of B's, so B's next merge does not republish it over
    A's, and B's next hydrate fetches A's version."""
    a, b = pods.pod("a"), pods.pod("b")
    rel = results_rel(_make_log())
    da, db = at(a, rel), at(b, rel)
    write(da, "x.json", b"x v1")
    a.persist(da, mode="merge", changed=["x.json"])
    b.hydrate(db)
    write(da, "x.json", b"x v2 by a")
    a.persist(da, mode="merge", changed=["x.json"])

    write(db, "y.json", b"y by b")
    b.persist(db, mode="merge", changed=["y.json"])
    assert b.unpublished(db) == []
    write(db, "z.json", b"z by b")
    b.persist(db, mode="merge", changed=["z.json", *b.unpublished(db)])

    a.hydrate(da)
    assert (da / "x.json").read_bytes() == b"x v2 by a"
    b.hydrate(db)
    assert (db / "x.json").read_bytes() == b"x v2 by a"
    assert b.is_local_clean(db)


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


def test_gc_of_a_deleted_users_tombstone_spares_the_users_re_created_keys(pods: Pods) -> None:
    """User deletion tombstones ``users/{u}/``; the same identity logs in again and
    writes new keys under that prefix. GC of the old tombstone deletes only what is
    its own, never the objects of a live key below it."""
    a = pods.pod("a", gc_grace_s=0, tombstone_ttl_s=0)
    user = f"users/{uuid.uuid4().hex[:12]}"
    old = at(a, f"{user}/event_logs/{_make_log()}")
    write(old, "events.parquet", b"before the delete")
    a.persist(old)
    a.tombstone_dir(at(a, user))
    new_rel = f"{user}/event_logs/{_make_log()}"
    write(at(a, new_rel), "events.parquet", b"after the re-login")
    a.persist(at(a, new_rel))
    _make_due(a.rel_key(at(a, user)))
    a.gc_once()
    b = pods.pod("b")
    b.hydrate(at(b, new_rel))
    assert (at(b, new_rel) / "events.parquet").read_bytes() == b"after the re-login"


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


def _put(storage: StorageSettings, key: str, body: bytes) -> None:
    s3.make_client(storage).put_object(Bucket=storage.bucket, Key=key, Body=body)


def test_legacy_layout_dir_is_adopted_on_first_read(pods: Pods) -> None:
    """A dir an S3-mode VM wrote before generations existed (objects mirrored at
    ``{key}{relpath}``, no row) is served after the upgrade: the first read adopts
    it as gen 1 pointing at the legacy objects, a merge keeps its other files, and
    filter variants stay their own keys."""
    a, b = pods.pod("a"), pods.pod("b")
    log_id = _make_log()
    lrel, rrel = log_rel(log_id), results_rel(log_id)
    lkey, rkey = a.rel_key(at(a, lrel)), a.rel_key(at(a, rrel))
    _put(pods.storage, f"{lkey}events.parquet", b"legacy events")
    _put(pods.storage, f"{lkey}ocel/objects.parquet", b"legacy objects")
    _put(pods.storage, f"{lkey}original.csv", b"raw")
    _put(pods.storage, f"{rkey}dfg.json", b"legacy dfg")
    _put(pods.storage, f"{rkey}_v_f1/dfg.json", b"legacy variant")

    a.hydrate(at(a, lrel))
    assert (at(a, lrel) / "events.parquet").read_bytes() == b"legacy events"
    assert (at(a, lrel) / "ocel" / "objects.parquet").read_bytes() == b"legacy objects"
    assert not (at(a, lrel) / "original.csv").exists()  # out of band, on demand
    manifest = a.current_manifest(lkey)
    assert manifest is not None and manifest.gen == 1
    assert manifest.files["events.parquet"].obj == "events.parquet"  # no copy
    assert a.is_local_clean(at(a, lrel))

    # A merge into a legacy result dir that no pod has read yet adopts it first.
    write(at(b, rrel), "stats.json", b"new")
    b.persist(at(b, rrel), mode="merge", changed=["stats.json"])
    a.hydrate(at(a, rrel))
    assert (at(a, rrel) / "dfg.json").read_bytes() == b"legacy dfg"
    assert (at(a, rrel) / "stats.json").read_bytes() == b"new"
    assert not (at(a, rrel) / "_v_f1").exists()  # not part of the parent key
    a.hydrate(at(a, rrel) / "_v_f1")
    assert (at(a, rrel) / "_v_f1" / "dfg.json").read_bytes() == b"legacy variant"


def test_legacy_objects_of_a_deleted_log_are_not_adopted(pods: Pods) -> None:
    """Leftover legacy objects of a deleted log never come back as a live key."""
    a = pods.pod("a")
    rel = log_rel(_make_log(deleted=True))
    key = a.rel_key(at(a, rel))
    _put(pods.storage, f"{key}events.parquet", b"deleted log")
    a.hydrate(at(a, rel))
    assert not (at(a, rel) / "events.parquet").exists()
    assert _row(key) is None


# --------------------------------------------------------------------------- #
# The storage.sync entry points the existing callers use (default store, S3 mode)
# --------------------------------------------------------------------------- #


def _evict(d: Path) -> None:
    """What the cache reaper does to a cold dir (eviction.py ``_evict_dir``)."""
    import shutil

    from mate.api.storage import eviction
    from mate.api.storage import sync as storage_sync

    assert eviction._remote_has_copy(d)  # pyright: ignore[reportPrivateUsage]
    shutil.rmtree(d)
    storage_sync.forget(d)


async def test_hub_snapshot_never_takes_the_generation_stamp_as_a_result(
    s3_mode: StorageSettings,
) -> None:
    """S3 mode stamps a result dir (``.mate-gen.json``); a hub revision snapshot
    copies the module's results, not that stamp."""
    from mate.api.hub.storage import result_files
    from mate.api.modules.cache import ResultCache

    cache = ResultCache(_make_log(), "perf", TEST_USER_ID)
    await cache.set("dfg", {"n": 1})
    assert (cache.dir / gens.STAMP_NAME).exists()
    assert [p.name for p in result_files(cache.dir)] == ["dfg.json"]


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


def test_eviction_only_drops_dirs_equal_to_a_committed_generation(
    s3_mode: StorageSettings,
) -> None:
    """The cache reaper deletes a local dir only when a live generation row holds
    exactly what is on disk. Objects under the prefix are not enough: a warm
    legacy dir (objects, no row), a dir with an unpublished write and a dir whose
    variant key has one all stay."""
    from mate.api.config import get_settings
    from mate.api.storage import eviction
    from mate.api.storage import sync as storage_sync

    log_id = _make_log()
    settings = get_settings()
    d = settings.event_logs_dir_for(TEST_USER_ID) / log_id
    key = storage_sync.rel_key(d)
    write(d, "events.parquet", b"warm legacy copy")
    _put(s3_mode, f"{key}events.parquet", b"warm legacy copy")
    assert s3.prefix_nonempty(key)
    assert not eviction._remote_has_copy(d)  # pyright: ignore[reportPrivateUsage]

    storage_sync.hydrate_dir_sync(d)  # adopts: now a committed generation
    assert eviction._remote_has_copy(d)  # pyright: ignore[reportPrivateUsage]
    write(d, "events.parquet", b"local edit, not persisted")
    assert not eviction._remote_has_copy(d)  # pyright: ignore[reportPrivateUsage]

    results = settings.module_results_dir_for(TEST_USER_ID) / log_id / "perf"
    write(results, "dfg.json", b"{}")
    storage_sync.persist_dir_sync(results, mode="merge", changed=["dfg.json"])
    write(results / "_v_f1", "dfg.json", b"{}")
    storage_sync.persist_dir_sync(results / "_v_f1", mode="merge", changed=["dfg.json"])
    assert eviction._remote_has_copy(results)  # pyright: ignore[reportPrivateUsage]
    write(results / "_v_f1", "dfg.json", b'{"unpublished": 1}')
    assert not eviction._remote_has_copy(results)  # pyright: ignore[reportPrivateUsage]


async def test_result_cache_first_sets_from_two_pods_both_land(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """Two pods compute different results of one module for a log that has no
    results yet: both first ``ResultCache.set`` calls land (merge mode; replace
    refused the second for not having seen the first), and ``delete`` of a key
    reaches the other pod."""
    from mate.api.config import get_settings
    from mate.api.modules.cache import ResultCache

    log_id = _make_log()
    cache = ResultCache(log_id, "perf", TEST_USER_ID)
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    od = other.data_dir / cache.dir.relative_to(get_settings().data_dir)
    write(od, "stats.json", b'{"from": "other"}')
    other.persist(od, mode="merge", changed=["stats.json"])

    await cache.set("dfg", {"from": "this pod"})
    assert await cache.get("stats") == {"from": "other"}
    other.hydrate(od)
    assert (od / "dfg.json").exists()

    await cache.delete("stats")
    other.hydrate(od)
    assert not (od / "stats.json").exists()
    assert (od / "dfg.json").exists()


async def test_result_cache_exists_on_a_cold_pod_sees_what_another_pod_published(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """``ResultCache.exists`` answers for the published state, not for the local dir.

    A module checks ``exists`` before recomputing; a plain local file check on a
    pod whose cache dir is cold (or was reaped) said False, so it recomputed and
    republished a result another pod had already published. It must also follow
    the other pod's delete and a clear, and see a filter variant (``_v_*``, a key
    of its own) independently of the module root."""
    from mate.api.config import get_settings
    from mate.api.modules.cache import ResultCache

    log_id = _make_log()
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    rel = Path(results_rel(log_id))
    od = other.data_dir / rel
    write(od, "stats.json", b'{"from": "other"}')
    write(od, "__ai_guidance.json", b'{"g": 1}')
    other.persist(od, mode="merge", changed=["stats.json", "__ai_guidance.json"])
    write(od / "_v_f1", "dfg.json", b'{"filtered": true}')
    other.persist(od / "_v_f1", mode="merge", changed=["dfg.json"])

    cache = ResultCache(log_id, "perf", TEST_USER_ID)
    assert cache.dir == get_settings().data_dir / rel
    assert not (cache.dir / "stats.json").exists()  # cold: nothing local yet
    assert await cache.exists("stats") is True
    assert await cache.exists("dfg") is False  # only the variant has it

    variant = ResultCache(log_id, "perf", TEST_USER_ID, variant="f1")
    assert await variant.exists("dfg") is True
    assert await variant.exists("stats") is False

    _evict(cache.dir)  # the reaper took the local copy: still published
    assert await cache.exists("stats") is True

    other.hydrate(od)
    other.persist(od, mode="merge", deleted=["stats.json"])
    assert await cache.exists("stats") is False  # no stale local copy served
    assert await cache.exists("__ai_guidance") is True

    cache.clear(keep_reserved=True)
    _evict(cache.dir)
    assert await cache.exists("__ai_guidance") is True
    assert await variant.exists("dfg") is False  # clear empties the variant keys too
    other.hydrate(od / "_v_f1")
    assert not (od / "_v_f1" / "dfg.json").exists()


async def test_result_cache_exists_in_local_mode_is_a_plain_file_check(tmp_path: Path) -> None:
    """Local mode has no generations: ``exists`` reads the dir and writes nothing
    into it (no ``.mate-gen.json`` stamp, which S3-only code would then trust)."""
    from mate.api.modules.cache import ResultCache
    from mate.api.storage.config import is_s3

    assert not is_s3()
    cache = ResultCache("log-local", "perf", TEST_USER_ID, root=tmp_path)
    assert await cache.exists("dfg") is False
    (cache.dir / "dfg.json").write_text("{}")
    assert await cache.exists("dfg") is True
    assert sorted(p.name for p in cache.dir.iterdir()) == ["dfg.json"]
    assert not (cache.dir / gens.STAMP_NAME).exists()


async def test_migration_to_local_pulls_generation_and_legacy_dirs(
    s3_mode: StorageSettings,
) -> None:
    """``migration to_local`` lists every dir with a live generation (and legacy
    dirs without one) and pulls each through the generation store: real file names
    with the current bytes and the retained original, never the raw ``o/`` objects
    or a superseded generation; it verifies the result against the manifest."""
    import shutil

    from mate.api.config import get_settings
    from mate.api.storage import migration
    from mate.api.storage import sync as storage_sync

    settings = get_settings()
    log_id, legacy_id = _make_log(), _make_log()
    d = settings.event_logs_dir_for(TEST_USER_ID) / log_id
    write(d, "events.parquet", b"v1")
    write(d, "stale.parquet", b"dropped in v2")
    write(d, "original.csv", b"raw")
    await storage_sync.persist_log(TEST_USER_ID, log_id)
    write(d, "events.parquet", b"v2 current")
    (d / "stale.parquet").unlink()
    await storage_sync.persist_log(TEST_USER_ID, log_id)
    legacy = settings.event_logs_dir_for(TEST_USER_ID) / legacy_id
    _put(s3_mode, f"{storage_sync.rel_key(legacy)}events.parquet", b"legacy")

    dirs = migration._s3_cache_dirs()  # pyright: ignore[reportPrivateUsage]
    assert d.resolve() in dirs and legacy.resolve() in dirs
    for target in (d, legacy):
        shutil.rmtree(target, ignore_errors=True)
        assert migration._pull_one(target) is True  # pyright: ignore[reportPrivateUsage]
    assert (d / "events.parquet").read_bytes() == b"v2 current"
    assert (d / "original.csv").read_bytes() == b"raw"
    assert not (d / "stale.parquet").exists()
    assert not (d / "o").exists()
    assert (legacy / "events.parquet").read_bytes() == b"legacy"


def _seed_edit_log(log_id: str) -> Path:
    """A persisted case-centric log dir (events + cases) on the default store."""
    import pandas as pd

    from mate.api.ingest.aggregation import compute_cases
    from mate.api.ingest.storage import log_paths
    from mate.api.storage import sync as storage_sync

    paths = log_paths(log_id, TEST_USER_ID)
    paths.root.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(
        {
            "case_id": ["c1", "c1", "c2"],
            "activity": ["a", "b", "a"],
            "timestamp": pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"]),
        }
    )
    df.to_parquet(paths.events, index=False)
    compute_cases(df).to_parquet(paths.cases, index=False)
    storage_sync.persist_dir_sync(paths.root)
    return paths.root


def _edit_specs() -> list[Any]:
    from mate.api.schemas.event_log_data import ColumnSpec

    return [
        ColumnSpec(name="case_id", label="Case", role="case_id", type="string", nullable=False),
        ColumnSpec(
            name="activity", label="Activity", role="activity", type="string", nullable=False
        ),
        ColumnSpec(
            name="timestamp", label="Time", role="timestamp", type="datetime", nullable=False
        ),
    ]


def _racing_pod_edit(other: GenerationStore, root: Path, activity: str) -> None:
    """Another pod rewrites the log (row 2's activity) and publishes it."""
    import pandas as pd

    d = other.data_dir / root.relative_to(gens.default_store().data_dir)
    other.hydrate(d)
    df = pd.read_parquet(d / "events.parquet")
    df.at[2, "activity"] = activity
    df.to_parquet(d / "events.parquet", index=False)
    other.persist(d)


def _activities(root: Path) -> list[str]:
    import pandas as pd

    from mate.api.storage import sync as storage_sync

    storage_sync.hydrate_dir_sync(root)
    return [str(v) for v in pd.read_parquet(root / "events.parquet")["activity"]]


def _data_revision(log_id: str) -> int:
    with get_sync_engine().connect() as conn:
        return int(
            conn.execute(select(EventLog.data_revision).where(EventLog.id == log_id)).scalar_one()
        )


async def test_cell_edit_holds_log_data_lock_across_hydrate_rewrite_persist(
    s3_mode: StorageSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A whole-log writer on another pod that takes ``LOG_DATA`` (04 §3.4.3) cannot
    get in between an edit's hydrate and its persist; it runs after the edit, on
    top of it, and both changes are kept."""
    from mate.api.coord.locks import LockTimeout, advisory_lock_sync
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.ha_ids import LockNs
    from mate.api.modules import event_editing

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    blocked: list[bool] = []
    rewrite = event_editing._rewrite_with_edits  # pyright: ignore[reportPrivateUsage]

    def rewrite_then_race(*args: Any) -> Any:
        out = rewrite(*args)
        try:
            with advisory_lock_sync(LockNs.LOG_DATA, log_id, timeout=0):
                _racing_pod_edit(other, root, "raced")
        except LockTimeout:
            blocked.append(True)
        return out

    monkeypatch.setattr(event_editing, "_rewrite_with_edits", rewrite_then_race)
    async with get_sessionmaker()() as session:
        await event_editing.apply_cell_edit(
            log_id, 0, "activity", "edited", _edit_specs(), session, TEST_USER_ID
        )
    monkeypatch.undo()
    assert blocked == [True]
    with advisory_lock_sync(LockNs.LOG_DATA, log_id, timeout=0):
        _racing_pod_edit(other, root, "after the edit")
    assert _activities(root) == ["edited", "b", "after the edit"]


async def test_cell_edit_racing_an_unlocked_writer_is_refused_and_rolled_back(
    s3_mode: StorageSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A whole-log write that bypassed ``LOG_DATA`` and committed between an edit's
    hydrate and its persist (plus this pod's events-table poll in that window) is
    never overwritten: the edit fails with ``StaleGeneration`` (409 ``log_changed``),
    the DB commit (counters, data_revision, audit) does not happen, and this pod's
    unpublished rewrite is rolled back, so it serves the other pod's data."""
    from mate.api.db.engine import get_sessionmaker
    from mate.api.modules import event_editing
    from mate.api.storage import sync as storage_sync

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    rewrite = event_editing._rewrite_with_edits  # pyright: ignore[reportPrivateUsage]

    def rewrite_then_race(*args: Any) -> Any:
        out = rewrite(*args)
        _racing_pod_edit(other, root, "raced")
        storage_sync.hydrate_dir_sync(root)  # the events-table poll on this pod
        return out

    monkeypatch.setattr(event_editing, "_rewrite_with_edits", rewrite_then_race)
    revision = _data_revision(log_id)
    async with get_sessionmaker()() as session:
        with pytest.raises(StaleGeneration):
            await event_editing.apply_cell_edit(
                log_id, 0, "activity", "edited", _edit_specs(), session, TEST_USER_ID
            )
    monkeypatch.undo()
    assert _data_revision(log_id) == revision
    assert gens.default_store().unpublished(root) == []
    assert _activities(root) == ["a", "b", "raced"]

    async with get_sessionmaker()() as session:
        await event_editing.apply_cell_edit(
            log_id, 0, "activity", "edited", _edit_specs(), session, TEST_USER_ID
        )
    assert _data_revision(log_id) == revision + 1
    other.hydrate(other.data_dir / root.relative_to(gens.default_store().data_dir))
    assert _activities(root) == ["edited", "b", "raced"]


async def _break_session_connection(session: Any) -> None:
    """Kill the session's DB connection under it (a failover between a persist and
    the commit): Postgres terminates its backend, SQLite closes the handle."""
    from sqlalchemy import text

    conn = await session.connection()
    if conn.dialect.name == "postgresql":
        pid = (await conn.execute(text("select pg_backend_pid()"))).scalar_one()
        with get_sync_engine().connect() as admin:
            admin.execute(text("select pg_terminate_backend(:pid)"), {"pid": pid})
    else:
        raw = await conn.get_raw_connection()
        await raw.driver_connection.close()  # pyright: ignore[reportOptionalMemberAccess]


def _audit_rows(log_id: str) -> int:
    from sqlalchemy import func

    from mate.api.db.models import EventEdit

    with get_sync_engine().connect() as conn:
        return int(
            conn.execute(
                select(func.count()).select_from(EventEdit).where(EventEdit.log_id == log_id)
            ).scalar_one()
        )


async def test_cell_edit_record_follows_its_published_generation_through_a_db_fault(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """The request's DB connection dies after the edit's generation is published:
    the counters, data_revision and audit row are still recorded (fresh session),
    exactly once, so the DB never stays behind the data other pods read."""
    import pandas as pd

    from mate.api.db.engine import get_sessionmaker
    from mate.api.modules import event_editing

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    revision = _data_revision(log_id)
    session = get_sessionmaker()()
    try:
        await _break_session_connection(session)
        await event_editing.apply_cell_edit(
            log_id, 0, "activity", "edited", _edit_specs(), session, TEST_USER_ID
        )
    finally:
        with contextlib.suppress(Exception):
            await session.close()
    assert _data_revision(log_id) == revision + 1
    assert _audit_rows(log_id) == 1
    od = other.data_dir / root.relative_to(gens.default_store().data_dir)
    other.hydrate(od)
    assert pd.read_parquet(od / "events.parquet")["activity"].iloc[0] == "edited"


async def test_cell_edit_record_commits_with_its_generation_or_not_at_all(
    s3_mode: StorageSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The DB connection dies after the edit's record was written and before the
    commit (Postgres: backend terminated; SQLite: handle closed). The record is in
    the generation's own transaction, so neither lands: other pods keep reading
    the old data, data_revision and the audit trail did not move, the edit fails
    and this pod's rewrite is rolled back. The next edit then lands in full."""
    import pandas as pd
    from sqlalchemy import text

    from mate.api.db.engine import get_sessionmaker
    from mate.api.modules import event_editing

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    store = gens.default_store()
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    od = other.data_dir / root.relative_to(store.data_dir)
    revision = _data_revision(log_id)
    gen = _row(store.rel_key(root)).gen
    record = event_editing._record_edit_sync  # pyright: ignore[reportPrivateUsage]

    def dies_before_commit(conn: Any, *args: Any) -> None:
        record(conn, *args)
        if conn.dialect.name == "postgresql":
            pid = conn.execute(text("select pg_backend_pid()")).scalar_one()
            with get_sync_engine().connect() as admin:
                admin.execute(text("select pg_terminate_backend(:pid)"), {"pid": pid})
        else:
            conn.connection.driver_connection.close()

    monkeypatch.setattr(event_editing, "_record_edit_sync", dies_before_commit)
    async with get_sessionmaker()() as session:
        with pytest.raises(Exception):  # noqa: B017 - whatever the dead connection raises
            await event_editing.apply_cell_edit(
                log_id, 0, "activity", "edited", _edit_specs(), session, TEST_USER_ID
            )
    monkeypatch.undo()
    assert _row(store.rel_key(root)).gen == gen
    assert _data_revision(log_id) == revision
    assert _audit_rows(log_id) == 0
    other.hydrate(od)
    assert pd.read_parquet(od / "events.parquet")["activity"].iloc[0] == "a"
    store.hydrate(root)
    assert _activities(root)[0] == "a"

    async with get_sessionmaker()() as session:
        await event_editing.apply_cell_edit(
            log_id, 0, "activity", "edited", _edit_specs(), session, TEST_USER_ID
        )
    assert _data_revision(log_id) == revision + 1
    assert _audit_rows(log_id) == 1
    other.hydrate(od)
    assert pd.read_parquet(od / "events.parquet")["activity"].iloc[0] == "edited"


async def test_cancelled_cell_edit_still_records_the_generation_it_published(
    s3_mode: StorageSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel (client gone, lost ``LOG_DATA`` lock) that lands while the edit's
    persist runs in its thread: the persist and the DB record finish, then the
    cancel surfaces. Published data and data_revision stay in step."""
    import asyncio
    import threading

    from mate.api.db.engine import get_sessionmaker
    from mate.api.modules import event_editing

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    revision = _data_revision(log_id)
    entered, gate = threading.Event(), threading.Event()
    persist = GenerationStore._persist_locked  # pyright: ignore[reportPrivateUsage]

    def gated(self: GenerationStore, *args: Any, **kwargs: Any) -> int:
        entered.set()
        gate.wait()
        return persist(self, *args, **kwargs)

    monkeypatch.setattr(GenerationStore, "_persist_locked", gated)
    async with get_sessionmaker()() as session:
        task = asyncio.create_task(
            event_editing.apply_cell_edit(
                log_id, 0, "activity", "edited", _edit_specs(), session, TEST_USER_ID
            )
        )
        await asyncio.to_thread(entered.wait)
        task.cancel()
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    monkeypatch.undo()
    assert _data_revision(log_id) == revision + 1
    assert _audit_rows(log_id) == 1
    assert _activities(root)[0] == "edited"


async def test_cancelled_writer_rollback_waits_for_its_persist_still_running(
    s3_mode: StorageSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A whole-dir writer (``local_write_async``) cancelled while its replace
    persist waits for the dir lock in a worker thread: the rollback waits for that
    persist instead of removing the files it is about to publish (which would
    commit a generation without them)."""
    import asyncio
    import threading

    from mate.api.coord.locks import advisory_lock_sync
    from mate.api.db.ha_ids import LockNs
    from mate.api.storage import sync as storage_sync

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    store = gens.default_store()
    key = store.rel_key(root)
    started, settled = threading.Event(), threading.Event()
    real_persist = GenerationStore._persist  # pyright: ignore[reportPrivateUsage]
    real_end = GenerationStore.end_write

    def persist(self: GenerationStore, *args: Any, **kwargs: Any) -> int:
        started.set()
        return real_persist(self, *args, **kwargs)

    class _Waits(threading.Condition):
        def wait_for(self, predicate: Any, timeout: float | None = None) -> Any:
            if not predicate():
                settled.set()  # the rollback is waiting for the persist
            return super().wait_for(predicate, timeout)

    def end_write(self: GenerationStore, token: int, *, ok: bool) -> None:
        try:
            real_end(self, token, ok=ok)
        finally:
            settled.set()  # ... or it is done

    monkeypatch.setattr(GenerationStore, "_persist", persist)
    monkeypatch.setattr(GenerationStore, "end_write", end_write)
    monkeypatch.setattr(store, "_inflight_done", _Waits(store._state_lock))  # pyright: ignore[reportPrivateUsage]

    async def writer() -> None:
        async with storage_sync.local_write_async(root):
            write(root, "events.parquet", b"v2 of the import")
            await storage_sync.persist_dir(root)

    with contextlib.ExitStack() as held:
        held.enter_context(advisory_lock_sync(LockNs.STORAGE_DIR, key, timeout=5))
        task = asyncio.create_task(writer())
        await asyncio.to_thread(started.wait)
        task.cancel()
        await asyncio.to_thread(settled.wait)
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.undo()
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    od = other.data_dir / root.relative_to(store.data_dir)
    other.hydrate(od)
    assert (od / "events.parquet").read_bytes() == b"v2 of the import"
    assert (root / "events.parquet").read_bytes() == b"v2 of the import"
    assert store.unpublished(root) == []


async def test_module_run_direct_writes_survive_same_pod_hydrates_and_are_published(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """PROTOCOL.md §7 for in-process handlers: while a module run (the loader's
    ``_invoke_handler``) holds its ``ctx.cache.dir``, files it writes there directly
    survive a hydrate of that dir by another request on this pod; a ``cache.set``
    publishes them with its key, and what is still unpublished when the run ends
    is published then."""
    import types

    from mate.api.config import get_settings
    from mate.api.modules.cache import ResultCache
    from mate.api.modules.loader import ModuleLoader

    log_id = _make_log()
    cache = ResultCache(log_id, "perf", TEST_USER_ID)
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    od = other.data_dir / cache.dir.relative_to(get_settings().data_dir)
    write(od, "seed.json", b'{"seeded": true}')
    other.persist(od, mode="merge", changed=["seed.json"])

    async def handler(ctx: Any) -> bool:
        (ctx.cache.dir / "model.bin").write_bytes(b"model")
        # Another request on this pod reads the same module's cache meanwhile.
        assert await ResultCache(log_id, "perf", TEST_USER_ID).get("seed") == {"seeded": True}
        survived = (ctx.cache.dir / "model.bin").read_bytes() == b"model"
        await ctx.cache.set("meta", {"artifact": "model.bin"})
        # The set published the direct write with its key (not only the run's end).
        other.hydrate(od)
        assert (od / "model.bin").read_bytes() == b"model"
        (ctx.cache.dir / "late.bin").write_bytes(b"after the set")
        await ResultCache(log_id, "perf", TEST_USER_ID).get("seed")
        return survived and (ctx.cache.dir / "late.bin").exists()

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    ctx = types.SimpleNamespace(cache=cache, workdir=workdir, module_id="perf")
    loader = object.__new__(ModuleLoader)
    assert await loader._invoke_handler(handler, ctx) is True  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    other.hydrate(od)
    assert (od / "model.bin").read_bytes() == b"model"
    assert (od / "meta.json").exists()
    assert (od / "late.bin").read_bytes() == b"after the set"


@contextlib.asynccontextmanager
async def _conformance_client(tmp_path: Path) -> AsyncIterator[Any]:
    """The app with the real ``conformance`` module loaded (in_process, no venv)."""
    import shutil

    from httpx import ASGITransport, AsyncClient

    from mate.api import config as cfg
    from mate.api.main import create_app

    from .conftest import (
        _override_current_user_for_tests,  # pyright: ignore[reportPrivateUsage]
        _seed_module_installs_for_test_user,  # pyright: ignore[reportPrivateUsage]
    )

    shutil.copytree(
        _REPO / "modules" / "conformance",
        tmp_path / "modules" / "conformance",
        ignore=shutil.ignore_patterns(".venv", "__pycache__", "*.pyc", ".dist"),
    )
    prev = os.environ.get("MODULES_DIR")
    os.environ["MODULES_DIR"] = str(tmp_path / "modules")
    cfg.get_settings.cache_clear()
    try:
        app = create_app()
        _override_current_user_for_tests(app)
        async with (
            AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c,
            app.router.lifespan_context(app),
        ):
            await _seed_module_installs_for_test_user()
            yield c
    finally:
        if prev is None:
            os.environ.pop("MODULES_DIR", None)
        else:
            os.environ["MODULES_DIR"] = prev
        cfg.get_settings.cache_clear()


async def test_local_only_log_sidecar_survives_log_reads_and_gets_published(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """A module sidecar only this pod has (written before sidecars were published,
    e.g. by the previous release) is never dropped by a read of the log and is
    published by the first log read outside a module run."""
    from mate.api.storage import sync as storage_sync

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    write(root, "concept_drift_explainer_docs/2024-01-01_notes.txt", b"local only")
    store = gens.default_store()
    store.forget(root)
    store.hydrate(root)
    with pytest.raises(RuntimeError), store.writing(root):
        raise RuntimeError("a whole-log write that fails")
    storage_sync.hydrate_log_sync(root)
    assert (root / "concept_drift_explainer_docs" / "2024-01-01_notes.txt").exists()
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    od = other.data_dir / root.relative_to(store.data_dir)
    other.hydrate(od)
    other.hydrate_sidecars(od)
    got = od / "concept_drift_explainer_docs" / "2024-01-01_notes.txt"
    assert got.read_bytes() == b"local only"


async def test_conformance_reference_model_is_a_published_log_sidecar(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """A reference BPMN uploaded through the real conformance route lives in the
    log dir (``conformance_models/``, a module sidecar). In S3 mode it survives this
    pod's later reads of the log (a fresh generation check), a cell edit (whole-log
    replace) and a rolled-back whole-log write, and another pod sees it - and its
    deletion - through its own read of the log."""
    import shutil

    from mate.api.db.engine import get_sessionmaker
    from mate.api.modules import event_editing

    bpmn = (
        _REPO / "modules" / "conformance" / "tests" / "fixtures" / "reference.bpmn"
    ).read_bytes()
    log_id = _make_log()
    root = _seed_edit_log(log_id)
    store = gens.default_store()
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    od = other.data_dir / root.relative_to(store.data_dir)

    async with _conformance_client(tmp_path) as c:
        up = await c.post(
            f"/api/v1/modules/conformance/model?log_id={log_id}",
            files={"file": ("reference.bpmn", bpmn, "application/xml")},
        )
        assert up.status_code == 200, up.text

        async def listed() -> list[str]:
            store.forget(root)  # the generation-check short-circuit expired
            resp = await c.get(f"/api/v1/modules/conformance/models?log_id={log_id}")
            assert resp.status_code == 200, resp.text
            return [m["name"] for m in resp.json()["models"]]

        assert await listed() == ["reference.bpmn"]
        # A platform read of the log outside any module run (events table, export).
        store.forget(root)
        store.hydrate(root)
        assert (root / "conformance_models" / "reference.bpmn").read_bytes() == bpmn
        async with get_sessionmaker()() as session:
            await event_editing.apply_cell_edit(
                log_id, 0, "activity", "edited", _edit_specs(), session, TEST_USER_ID
            )
        with pytest.raises(RuntimeError), store.writing(root):
            write(root, "events.parquet", b"a whole-log write that fails")
            raise RuntimeError("import failed")
        assert await listed() == ["reference.bpmn"]
        assert (root / "conformance_models" / "reference.bpmn").read_bytes() == bpmn
        # A cold pod-local copy: reading the log brings the sidecar back.
        shutil.rmtree(root / "conformance_models")
        assert await listed() == ["reference.bpmn"]

        other.hydrate(od)
        other.hydrate_sidecars(od)
        assert (od / "conformance_models" / "reference.bpmn").read_bytes() == bpmn
        assert "reference.bpmn" in (od / "conformance_models" / "_index.json").read_text()

        gone = await c.delete(f"/api/v1/modules/conformance/model/reference.bpmn?log_id={log_id}")
        assert gone.status_code == 200, gone.text
        other.hydrate_sidecars(od)
        assert not (od / "conformance_models" / "reference.bpmn").exists()
        assert await listed() == []


class _LogAccess:
    """A context's ``event_log`` as ``module_run_storage`` reads it: the log dir."""

    def __init__(self, root: Path) -> None:
        self._root = root

    @property
    def log_root(self) -> Path:
        return self._root


async def _run_module(module_id: str, log_id: str, root: Path, tmp_path: Path, handler: Any) -> Any:
    """``handler`` as the loader runs an in-process module handler (``_invoke_handler``)."""
    import types

    from mate.api.modules.cache import ResultCache
    from mate.api.modules.loader import ModuleLoader

    workdir = tmp_path / f"w-{uuid.uuid4().hex}"
    workdir.mkdir()
    ctx = types.SimpleNamespace(
        cache=ResultCache(log_id, module_id, TEST_USER_ID),
        event_log=_LogAccess(root),
        workdir=workdir,
        module_id=module_id,
    )
    loader = object.__new__(ModuleLoader)
    return await loader._invoke_handler(handler, ctx)  # pyright: ignore[reportPrivateUsage, reportArgumentType]


async def _first(*events: Any) -> None:
    """Wait until any of ``events`` (asyncio.Event) is set."""
    import asyncio

    waits = [asyncio.ensure_future(e.wait()) for e in events]
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waits:
            w.cancel()


async def test_calls_of_one_module_on_one_scope_run_one_at_a_time(
    s3_mode: StorageSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two calls of one module on one log (real ``_invoke_handler``): the second
    waits until the first ended, so the first - a read that ends while the second
    would be half-way through a direct write - publishes nothing of it; the
    second's file is on every pod when it returns (its ack)."""
    import asyncio

    from mate.api.config import get_settings
    from mate.api.modules import cache as cache_mod

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    probe = cache_mod.ResultCache(log_id, "perf", TEST_USER_ID)
    od = other.data_dir / probe.dir.relative_to(get_settings().data_dir)
    write(od, "seed.json", b'{"seeded": true}')
    other.persist(od, mode="merge", changed=["seed.json"])
    opened, close, half, resume, waiting = (asyncio.Event() for _ in range(5))
    real_lock = cache_mod._scope_lock  # pyright: ignore[reportPrivateUsage]

    def lock(scope: Any) -> Any:
        if scope in cache_mod._locks().locks:  # pyright: ignore[reportPrivateUsage]
            waiting.set()  # a second call of the scope queues up
        return real_lock(scope)

    monkeypatch.setattr(cache_mod, "_scope_lock", lock)

    def remote() -> dict[str, bytes]:
        other.hydrate(od)
        return {p.name: p.read_bytes() for p in od.iterdir() if p.name.endswith(".bin")}

    async def reader(ctx: Any) -> Any:
        opened.set()
        await close.wait()
        return await ctx.cache.get("seed")

    async def writer(ctx: Any) -> str:
        with (ctx.cache.dir / "big.bin").open("wb") as f:
            f.write(b"first half|")
            f.flush()
            half.set()
            await resume.wait()
            f.write(b"second half")
        return "written"

    r = asyncio.create_task(_run_module("perf", log_id, root, tmp_path, reader))
    await opened.wait()
    w = asyncio.create_task(_run_module("perf", log_id, root, tmp_path, writer))
    await _first(waiting, half)
    close.set()
    assert await r == {"seeded": True}
    assert remote() == {}  # the read published no half-written file
    resume.set()
    assert await w == "written"
    assert remote() == {"big.bin": b"first half|second half"}


async def test_a_job_whose_scope_is_busy_never_holds_a_worker_slot(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """worker_concurrency=2, real JobRuntime and real ``_invoke_handler``: a job of
    perf on L runs; a second job of perf on L is queued; an unrelated job (other
    module, other log) completes while the first still holds (perf, L). The second
    then runs once the first is done."""
    import asyncio

    from mate.api.config import get_settings
    from mate.api.events.bus import EventBus
    from mate.api.jobs.runtime import JobRuntime

    log_l, log_o = _make_log(), _make_log()
    root_l, root_o = _seed_edit_log(log_l), _seed_edit_log(log_o)
    settings = get_settings().model_copy(update={"worker_concurrency": 2})
    rt = JobRuntime(settings=settings, bus=EventBus())
    opened, close, second_ran, other_ran = (asyncio.Event() for _ in range(4))

    async def first(ctx: Any) -> None:
        opened.set()
        await close.wait()

    async def second(ctx: Any) -> None:
        second_ran.set()

    async def unrelated(ctx: Any) -> None:
        other_ran.set()

    def job(module_id: str, root: Path, fn: Any) -> Any:
        async def handler(handle: Any) -> None:
            log_id = handle.payload["log_id"]
            await _run_module(module_id, log_id, root, tmp_path, fn)

        return handler

    rt.register("test.first", job("perf", root_l, first))
    rt.register("test.second", job("perf", root_l, second))
    rt.register("test.unrelated", job("discovery", root_o, unrelated))
    try:
        await rt.start()
        await rt.submit(
            type_="test.first",
            user_id=TEST_USER_ID,
            title="first",
            module_id="perf",
            payload={"log_id": log_l},
        )
        await asyncio.wait_for(opened.wait(), timeout=30)  # hang guard only
        await rt.submit(
            type_="test.second",
            user_id=TEST_USER_ID,
            title="second",
            module_id="perf",
            payload={"log_id": log_l},
        )
        await rt.submit(
            type_="test.unrelated",
            user_id=TEST_USER_ID,
            title="unrelated",
            module_id="discovery",
            payload={"log_id": log_o},
        )
        await asyncio.wait_for(other_ran.wait(), timeout=30)  # hang guard only
        assert not second_ran.is_set()  # (perf, L) is still held by the first job
        close.set()
        await asyncio.wait_for(second_ran.wait(), timeout=30)  # hang guard only
    finally:
        close.set()
        await rt.stop()


async def test_a_job_whose_scope_got_busy_after_its_claim_gives_the_claim_back(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """One worker slot, real JobRuntime and real ``_invoke_handler``: a job of perf on
    L is claimed, then a route call of perf on L takes the scope before the job's
    module call starts. The job does not wait in the slot (nor on its execution
    timeout): it is queued again (``deferrals`` +1, ``job.queued`` requeued), the
    slot runs an unrelated job meanwhile, and the job runs once the route ended -
    one execution, two claims."""
    import asyncio

    from mate.api.config import get_settings
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job
    from mate.api.events.bus import EventBus
    from mate.api.jobs.runtime import JobRuntime

    log_l, log_o = _make_log(), _make_log()
    root_l, root_o = _seed_edit_log(log_l), _seed_edit_log(log_o)
    settings = get_settings().model_copy(update={"worker_concurrency": 1})
    bus = EventBus()
    rt = JobRuntime(settings=settings, bus=bus)
    claimed, go, route_in, route_out, ran, other_ran = (asyncio.Event() for _ in range(6))
    runs: list[str] = []

    async def body(ctx: Any) -> None:
        runs.append("job")
        ran.set()

    async def job_handler(handle: Any) -> None:
        claimed.set()
        await go.wait()  # the route takes the scope between claim and module call
        await _run_module("perf", handle.payload["log_id"], root_l, tmp_path, body)

    async def route(ctx: Any) -> None:
        route_in.set()
        await route_out.wait()

    async def unrelated(handle: Any) -> None:
        async def fn(ctx: Any) -> None:
            other_ran.set()

        await _run_module("discovery", handle.payload["log_id"], root_o, tmp_path, fn)

    async def row(job_id: str) -> Any:
        async with get_sessionmaker()() as session:
            return (await session.execute(select(Job).where(Job.id == job_id))).scalar_one()

    rt.register("test.job", job_handler)
    rt.register("test.unrelated", unrelated)
    route_task: asyncio.Task[Any] | None = None
    try:
        async with bus.subscribe(("job.queued", "job.completed")) as events:
            await rt.start()
            job_id = await rt.submit(
                type_="test.job",
                user_id=TEST_USER_ID,
                title="job",
                module_id="perf",
                payload={"log_id": log_l},
            )
            await asyncio.wait_for(claimed.wait(), timeout=30)  # hang guard only
            route_task = asyncio.create_task(_run_module("perf", log_l, root_l, tmp_path, route))
            await asyncio.wait_for(route_in.wait(), timeout=30)  # hang guard only
            go.set()
            requeued = None
            while requeued is None:
                env = await asyncio.wait_for(events.queue.get(), timeout=30)
                if env.topic == "job.queued" and env.payload["id"] == job_id:
                    requeued = env.payload if env.payload.get("requeued") else None
            assert requeued["user_id"] == TEST_USER_ID
            assert requeued["reason"] == "scope_busy"
            r = await row(job_id)
            assert (r.status, r.worker_id, r.attempt, r.deferrals) == ("queued", None, 1, 1)
            assert r.run_after is not None and r.deadline_at is None
            assert not ran.is_set()
            # The one slot is free: an unrelated job runs while the route holds (perf, L).
            await rt.submit(
                type_="test.unrelated",
                user_id=TEST_USER_ID,
                title="unrelated",
                module_id="discovery",
                payload={"log_id": log_o},
            )
            await asyncio.wait_for(other_ran.wait(), timeout=30)  # hang guard only
            assert not ran.is_set()
            route_out.set()
            await route_task
            while True:  # the terminal write is committed before job.completed
                env = await asyncio.wait_for(events.queue.get(), timeout=30)
                if env.topic == "job.completed" and env.payload["id"] == job_id:
                    break
        r = await row(job_id)
        assert (r.status, r.attempt, r.deferrals, runs) == ("completed", 2, 1, ["job"])
    finally:
        go.set()
        route_out.set()
        if route_task is not None:
            await asyncio.gather(route_task, return_exceptions=True)
        await rt.stop()


async def test_a_read_never_fails_on_publish_and_a_write_that_cannot_publish_fails(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """A call that wrote nothing persists nothing, so it succeeds even when its
    key can no longer be written; a call that wrote a file and cannot publish it
    fails instead of acknowledging data other pods never see."""
    from mate.api.config import get_settings
    from mate.api.modules.cache import ResultCache

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    d = ResultCache(log_id, "perf", TEST_USER_ID).dir
    od = other.data_dir / d.relative_to(get_settings().data_dir)
    write(od, "seed.json", b"{}")
    other.persist(od, mode="merge", changed=["seed.json"])
    other.tombstone_dir(od)  # the key is gone: any persist to it now fails

    async def read(ctx: Any) -> str:
        return "read"

    async def doomed_writer(ctx: Any) -> str:
        (ctx.cache.dir / "doomed.bin").write_bytes(b"never published")
        return "written"

    assert await _run_module("perf", log_id, root, tmp_path, read) == "read"
    with pytest.raises(gens.StorageKeyDeleted):
        await _run_module("perf", log_id, root, tmp_path, doomed_writer)


async def test_a_failed_call_never_publishes_its_bytes_over_a_good_generation(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """A call writes model.bin and succeeds; the next call of the module rewrites
    it, then fails: every pod keeps the good bytes, and this pod's next read
    restores them."""
    from mate.api.config import get_settings
    from mate.api.modules.cache import ResultCache
    from mate.api.storage import sync as storage_sync

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    d = ResultCache(log_id, "perf", TEST_USER_ID).dir
    od = other.data_dir / d.relative_to(get_settings().data_dir)

    async def good(ctx: Any) -> str:
        (ctx.cache.dir / "model.bin").write_bytes(b"the trained model")
        return "trained"

    async def broken(ctx: Any) -> str:
        (ctx.cache.dir / "model.bin").write_bytes(b"trunc")
        raise RuntimeError("the retrain crashed half-way")

    assert await _run_module("perf", log_id, root, tmp_path, good) == "trained"
    with pytest.raises(RuntimeError):
        await _run_module("perf", log_id, root, tmp_path, broken)
    other.hydrate(od)
    assert (od / "model.bin").read_bytes() == b"the trained model"
    storage_sync.hydrate_dir_sync(d)
    assert (d / "model.bin").read_bytes() == b"the trained model"


async def test_a_call_re_entering_its_own_scope_does_not_wait_for_itself(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """Module code that, inside a call, runs another handler of the same module on
    the same log (same call chain, fresh context) does not queue behind the call
    it runs in; what the inner handler writes is published with the outer call."""
    import asyncio

    from mate.api.config import get_settings
    from mate.api.modules.cache import ResultCache

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    od = other.data_dir / ResultCache(log_id, "perf", TEST_USER_ID).dir.relative_to(
        get_settings().data_dir
    )

    async def inner(ctx: Any) -> str:
        (ctx.cache.dir / "inner.bin").write_bytes(b"inner")
        return "inner"

    async def outer(ctx: Any) -> str:
        return await _run_module("perf", log_id, root, tmp_path, inner)

    run = _run_module("perf", log_id, root, tmp_path, outer)
    assert await asyncio.wait_for(run, timeout=30) == "inner"  # hang guard only
    other.hydrate(od)
    assert (od / "inner.bin").read_bytes() == b"inner"


async def test_an_event_handler_waiting_on_one_log_never_stalls_its_other_logs(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """A plain ``@on_event`` handler (real ``_bind_event`` runner, real bus, real
    ``_invoke_handler``) whose call on log L1 waits for a running call of its
    module on L1: its events on L2 are handled meanwhile, and L1's events are
    handled in order once the scope is free."""
    import asyncio
    import types

    from mate.api.events import EventBus
    from mate.api.modules.cache import ResultCache
    from mate.api.modules.loader import ModuleLoader

    l1, l2 = _make_log(), _make_log()
    roots = {l1: _seed_edit_log(l1), l2: _seed_edit_log(l2)}
    seen: list[tuple[str, int]] = []
    l2_done, opened, close = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class _Perf:
        async def on_tick(self, ctx: Any, payload: dict[str, Any]) -> None:
            seen.append((payload["log_id"], payload["n"]))
            if payload["log_id"] == l2:
                l2_done.set()

    perf = types.SimpleNamespace(id="perf", instance=_Perf())
    loader = object.__new__(ModuleLoader)
    loader.bus = EventBus()
    loader.loaded = {"perf": perf}  # pyright: ignore[reportAttributeAccessIssue]
    loader._event_subscribers = {}  # pyright: ignore[reportPrivateUsage]
    loader._precompute_subscribers = {}  # pyright: ignore[reportPrivateUsage]
    loader._precompute_job_specs = {}  # pyright: ignore[reportPrivateUsage]
    loader._sub_event_tasks = []  # pyright: ignore[reportPrivateUsage]

    async def owns(_user_id: str, _module_id: str) -> bool:
        return True

    async def make_context(module_id: str, log_id: str, user_id: str) -> Any:
        workdir = tmp_path / f"w-{uuid.uuid4().hex}"
        workdir.mkdir()
        return types.SimpleNamespace(
            cache=ResultCache(log_id, module_id, user_id),
            event_log=_LogAccess(roots[log_id]),
            workdir=workdir,
            module_id=module_id,
        )

    loader._user_owns = owns  # type: ignore[method-assign]
    loader._make_context = make_context  # type: ignore[method-assign]

    async def long_call(ctx: Any) -> str:
        opened.set()
        await close.wait()
        return "done"

    held = asyncio.create_task(_run_module("perf", l1, roots[l1], tmp_path, long_call))
    await opened.wait()
    sub = types.SimpleNamespace(topic="perf.tick")
    loader._bind_event(perf, perf.instance.on_tick, sub)  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    try:
        while loader.bus.subscriber_count == 0:
            await asyncio.sleep(0)  # the runner subscribes on its first step
        for log_id, n in ((l1, 1), (l1, 2), (l2, 1)):
            payload = {"user_id": TEST_USER_ID, "log_id": log_id, "n": n}
            await loader.bus.publish("perf.tick", payload)
        await asyncio.wait_for(l2_done.wait(), timeout=30)  # hang guard only
        assert seen == [(l2, 1)]  # L1's events wait for the running call on L1
        close.set()
        assert await held == "done"
        while len(seen) < 3:
            await asyncio.sleep(0)
        assert seen == [(l2, 1), (l1, 1), (l1, 2)]
    finally:
        close.set()
        for task in loader._sub_event_tasks:  # pyright: ignore[reportPrivateUsage]
            task.cancel()


async def test_ai_guidance_never_waits_behind_a_running_call_of_its_module(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """The AI paths read a module's results through ``guidance_payload`` (real
    conformance module, real ``build_payload``; for a subprocess module, the
    bridge's ``module_run_storage``): they are not runs, so a call of conformance
    on the log that is still running does not hold them up."""
    import asyncio
    import types

    from fastapi import HTTPException

    from mate.api.modules.cache import ResultCache, module_run_storage, read_only_module_call
    from mate.api.routes import ai_guidance

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    opened, close = asyncio.Event(), asyncio.Event()

    async def long_check(ctx: Any) -> str:
        opened.set()
        await close.wait()
        return "checked"

    async with _conformance_client(tmp_path):
        held = asyncio.create_task(_run_module("conformance", log_id, root, tmp_path, long_check))
        await opened.wait()
        try:
            guidance = ai_guidance.build_payload(
                "conformance", log_id, TEST_USER_ID, restrict_event_log=True
            )
            # 409 (nothing computed yet) or the data wall: what matters is that it returns.
            with contextlib.suppress(HTTPException, PermissionError):
                await asyncio.wait_for(guidance, timeout=30)  # hang guard only

            # A subprocess module's guidance goes through the bridge's own
            # ``module_run_storage`` (``call_handler``): exempt there too.
            async def bridged() -> str:
                ctx = types.SimpleNamespace(
                    cache=ResultCache(log_id, "conformance", TEST_USER_ID),
                    event_log=_LogAccess(root),
                    module_id="conformance",
                )
                with read_only_module_call():
                    async with module_run_storage(ctx):
                        return "payload"

            assert await asyncio.wait_for(bridged(), timeout=30) == "payload"  # hang guard
        finally:
            close.set()
        assert await held == "checked"


async def test_a_sidecar_file_deleted_during_a_run_stays_deleted_through_a_read(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """A module deletes a published file of its log sidecar (conformance's
    ``delete_model``) and, before its run ends, another request on this pod reads
    the log: the read does not fetch the file back, and the run publishes the
    deletion, so other pods see it gone."""
    import asyncio

    from mate.api.storage import sync as storage_sync

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    store = gens.default_store()
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    od = other.data_dir / root.relative_to(store.data_dir)
    write(od, "conformance_models/reference.bpmn", b"<bpmn/>")
    other.persist(od / "conformance_models", mode="merge", changed=["reference.bpmn"])
    storage_sync.hydrate_log_sync(root)
    model = root / "conformance_models" / "reference.bpmn"
    assert model.read_bytes() == b"<bpmn/>"

    async def delete_model(ctx: Any) -> bool:
        model.unlink()
        await asyncio.to_thread(storage_sync.hydrate_log_sync, root)  # a concurrent read
        return model.exists()

    assert await _run_module("conformance", log_id, root, tmp_path, delete_model) is False
    other.hydrate_sidecars(od)
    assert not (od / "conformance_models" / "reference.bpmn").exists()
    storage_sync.hydrate_log_sync(root)
    assert not model.exists()


async def test_a_run_cancelled_while_it_registers_leaves_no_write_in_flight(
    s3_mode: StorageSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A module call cancelled (client gone) while ``module_run_storage`` registers
    its run in a worker thread: once the cancel surfaces, the registration is
    undone, so the result dir is not held as a write in flight forever (a file
    left there is a leftover again, not a write some run will publish) and the
    next call of the module on that scope gets in."""
    import asyncio
    import threading
    import types

    from mate.api.modules.cache import ResultCache, module_run_storage

    store = gens.default_store()
    cache = ResultCache(_make_log(), "perf", TEST_USER_ID)
    entered, release = threading.Event(), threading.Event()
    begin = store.begin_run

    def slow_begin(*args: Any, **kwargs: Any) -> int:
        token = begin(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=30)
        return token

    monkeypatch.setattr(store, "begin_run", slow_begin)

    async def call() -> None:
        async with module_run_storage(types.SimpleNamespace(cache=cache, module_id="perf")):
            raise AssertionError("the call body never runs")

    task = asyncio.create_task(call())
    assert await asyncio.to_thread(entered.wait, 30)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.undo()
    (cache.dir / "stray.bin").write_bytes(b"left by a crashed write")
    assert store.unpublished(cache.dir) == ["stray.bin"]

    async def next_call() -> str:
        async with module_run_storage(types.SimpleNamespace(cache=cache, module_id="perf")):
            return "in"

    assert await asyncio.wait_for(next_call(), timeout=30) == "in"  # hang guard only


async def test_runs_of_different_modules_on_one_log_never_hold_each_others_sidecars(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """A module call covers its own log sidecars only: a conformance call that ends
    while concept_drift_explainer is half-way through writing a doc neither waits
    for it nor publishes the half doc; the doc is on every pod once its own call
    returns. ``complexity_v2_*`` belongs to ``complexity_v2``, not to
    ``complexity``. A log read then brings every sidecar in with one indexed query."""
    import asyncio

    from sqlalchemy import event

    from mate.api.storage import sync as storage_sync

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    store = gens.default_store()
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    od = other.data_dir / root.relative_to(store.data_dir)
    half, resume = asyncio.Event(), asyncio.Event()
    doc = root / "concept_drift_explainer_docs" / "2024-01-01_notes.txt"

    async def upload_doc(ctx: Any) -> str:
        doc.parent.mkdir(parents=True, exist_ok=True)
        with doc.open("wb") as f:
            f.write(b"first half|")
            f.flush()
            half.set()
            await resume.wait()
            f.write(b"second half")
        return "uploaded"

    async def check(ctx: Any) -> str:
        return "checked"

    uploading = asyncio.create_task(
        _run_module("concept_drift_explainer", log_id, root, tmp_path, upload_doc)
    )
    await half.wait()
    run = _run_module("conformance", log_id, root, tmp_path, check)
    assert await asyncio.wait_for(run, timeout=30) == "checked"  # hang guard only
    other.hydrate_sidecars(od)
    assert not (od / "concept_drift_explainer_docs").exists()
    resume.set()
    assert await uploading == "uploaded"
    other.hydrate_sidecars(od)
    got = od / "concept_drift_explainer_docs" / "2024-01-01_notes.txt"
    assert got.read_bytes() == b"first half|second half"

    ids = {"complexity", "complexity_v2"}
    longer = store.begin_run(root, sidecars_of="complexity_v2", module_ids=ids)
    short = store.begin_run(root, sidecars_of="complexity", module_ids=ids)
    write(root, "complexity_v2_cache/grid.json", b"{}")
    store.end_run(short, publish=True)
    other.hydrate_sidecars(od)
    assert not (od / "complexity_v2_cache").exists()
    store.end_run(longer, publish=True)
    other.hydrate_sidecars(od)
    assert (od / "complexity_v2_cache" / "grid.json").read_bytes() == b"{}"

    statements: list[str] = []

    def seen(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    engine = store.engine
    event.listen(engine, "before_cursor_execute", seen)
    try:
        storage_sync.hydrate_log_sync(root)
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    sidecar_reads = [s for s in statements if "storage_generations" in s]
    # The log's own row, then every sidecar row at once (on the log_id index).
    assert len(sidecar_reads) == 2, statements
    assert "log_id" in sidecar_reads[1]


async def test_a_run_that_ended_before_its_cache_set_still_publishes_the_key(
    s3_mode: StorageSettings, tmp_path: Path
) -> None:
    """A ``cache.set`` that took its run's token just before the run ended (a task
    the handler left running) publishes its key all the same."""
    from mate.api.config import get_settings
    from mate.api.modules.cache import ResultCache

    store = gens.default_store()
    cache = ResultCache(_make_log(), "perf", TEST_USER_ID)
    other = GenerationStore(data_dir=tmp_path / "other", storage=s3_mode, pod="pod-other")
    od = other.data_dir / cache.dir.relative_to(get_settings().data_dir)
    token = store.begin_run(cache.dir)
    cache.run_token = token
    store.end_run(token, publish=True)
    await cache.set("late", {"after": "the run"})
    other.hydrate(od)
    assert (od / "late.json").exists()


async def test_local_mode_cell_edit_does_no_db_work_beyond_its_record() -> None:
    """Local mode: a cell edit runs the record it always did (counters + audit rows)
    and nothing else - no idempotency lookup on ``event_edits`` (unpruned, it grows
    with every edit), no storage generation reads."""
    from sqlalchemy import event

    from mate.api.db.engine import get_engine, get_sessionmaker
    from mate.api.modules import event_editing
    from mate.api.storage import sync as storage_sync

    log_id = _make_log()
    root = _seed_edit_log(log_id)
    statements: list[str] = []

    def seen(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(" ".join(statement.split()).lower())

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", seen)
    try:
        async with get_sessionmaker()() as session:
            await event_editing.apply_cell_edit(
                log_id, 0, "activity", "edited", _edit_specs(), session, TEST_USER_ID
            )
        storage_sync.hydrate_log_sync(root)
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    assert _activities(root)[0] == "edited"
    assert not [s for s in statements if s.startswith("select") and "event_edits" in s]
    # Exactly what a1cd269 ran: the counters, then the audit row.
    assert [" ".join(s.split()[:3]) for s in statements] == [
        "update process_logs set",
        "insert into event_edits",
    ], statements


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


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (StaleGeneration("k/", 1, 2), 409, "log_changed"),
        (s3.StorageError("bucket unreachable"), 503, "storage_unavailable"),
        (gens.StoragePersistError("k/: LockTimeout"), 503, "storage_unavailable"),
        (gens.StorageCacheFull("no room"), 503, "cache_full"),
        (StorageKeyDeleted("k/"), 404, "log_deleted"),
    ],
    ids=["stale", "s3", "persist", "cache-full", "key-deleted"],
)
async def test_storage_errors_map_to_http_status(error: Exception, status: int, code: str) -> None:
    """The app ``create_app`` builds answers a raced whole-log write with 409
    ``log_changed`` (reload and retry) and a storage outage with 503 + Retry-After,
    instead of a 500."""
    from httpx import ASGITransport, AsyncClient

    from mate.api.main import create_app

    app = create_app()

    async def boom() -> None:
        raise error

    app.add_api_route("/__test/storage-error", boom)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        resp = await c.get("/__test/storage-error")
    assert resp.status_code == status, resp.text
    assert resp.json()["code"] == code
    assert ("retry-after" in resp.headers) == (status == 503)
