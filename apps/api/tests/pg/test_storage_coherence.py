"""Storage generations across pods on a real Postgres (04 §3.4, step S6).

Each pod is a ``GenerationStore`` with its own data dir and its own sync engine
(``create_sync_engine`` with a per-pod ``application_name``), so its advisory locks
and lookups run in Postgres sessions of its own, as separate pods' would; the
process-local lock layer is keyed per engine, so exclusion between pods here comes
from Postgres alone. The bucket is moto (``fake_s3``); the network cut is the
``FlakyProxy`` in front of the server.
"""

from __future__ import annotations

import contextlib
import threading
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine

from mate.api.coord.locks import advisory_lock_sync
from mate.api.db.engine import create_sync_engine
from mate.api.db.ha_ids import LockNs
from mate.api.db.resilience import DatabaseUnavailable
from mate.api.storage.config import StorageSettings
from mate.api.storage.generations import (
    GenerationStore,
    StaleGeneration,
    StoragePersistError,
)

from ._db import PgDatabase
from ._proxy import FlakyProxy
from .harness import FakeS3

MakePod = Callable[..., GenerationStore]


@pytest.fixture
def make_pod(tmp_path: Path, pg_db: PgDatabase, fake_s3: FakeS3) -> Iterator[MakePod]:
    storage = StorageSettings(
        mode="s3",
        endpoint_url=fake_s3.endpoint,
        bucket=fake_s3.bucket,
        region="us-east-1",
        access_key="test",
        secret_key="test",
        path_style=True,
        use_ssl=False,
        prefix="mate",
    )
    engines: list[Engine] = []

    def make(name: str, *, port: int | None = None, data: str | None = None) -> GenerationStore:
        eng = create_sync_engine(pg_db.url(port=port), app_name=f"sync:{name}")
        engines.append(eng)
        return GenerationStore(
            data_dir=tmp_path / (data or name),
            storage=storage,
            engine=eng,
            pod=name,
            hydrate_db_deadline_s=0.5,
            lock_timeout_s=5.0,
        )

    yield make
    for eng in engines:
        eng.dispose()


def _hub_dir(pod: GenerationStore, rel: str) -> Path:
    return pod.data_dir / rel


def test_concurrent_merge_persists_from_two_pods_serialise(make_pod: MakePod) -> None:
    """Two pods x 8 threads each add a different result to one dir at once: every
    write lands (no lost update, no spurious StaleGeneration), one generation each."""
    a, b = make_pod("pod-a"), make_pod("pod-b")
    rel = f"datasets/{uuid.uuid4().hex}/r1/results/perf"
    errors: list[BaseException] = []
    start = threading.Barrier(16)

    def writer(pod: GenerationStore, name: str) -> None:
        d = _hub_dir(pod, rel)
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_bytes(name.encode())
        start.wait()
        try:
            pod.persist(d, mode="merge", changed=[name])
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=writer, args=(pod, f"{pod.pod}-{i}.json"))
        for pod in (a, b)
        for i in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    manifest = a.current_manifest(a.rel_key(_hub_dir(a, rel)))
    assert manifest is not None
    assert manifest.gen == 16
    assert len(manifest.files) == 16

    c = make_pod("pod-c")
    c.hydrate(_hub_dir(c, rel))
    assert len(list(_hub_dir(c, rel).glob("pod-*.json"))) == 16


def test_db_outage_serves_stamped_local_and_fails_persist(
    make_pod: MakePod, pg_proxy: FlakyProxy
) -> None:
    """Failover window (04 §3.14): a pod cut off from Postgres serves its stamped copy,
    refuses a cold dir with DatabaseUnavailable and fails a persist loudly without
    changing the remote state; after the cut it catches up with the newer writer."""
    a = make_pod("pod-a")
    b = make_pod("pod-b", port=pg_proxy.port)
    rel = f"datasets/{uuid.uuid4().hex}/r1/data"
    da, db = _hub_dir(a, rel), _hub_dir(b, rel)
    da.mkdir(parents=True)
    (da / "events.parquet").write_bytes(b"v1")
    a.persist(da)
    b.hydrate(db)

    with pg_proxy.outage():
        b.hydrate(db)
        assert (db / "events.parquet").read_bytes() == b"v1"
        cold = make_pod("pod-b2", port=pg_proxy.port)
        with pytest.raises(DatabaseUnavailable):
            cold.hydrate(_hub_dir(cold, rel))
        with pytest.raises(StoragePersistError), b.writing(db):
            (db / "events.parquet").write_bytes(b"b during outage")
            b.persist(db)
        (da / "events.parquet").write_bytes(b"v2 by a")
        assert a.persist(da) == 2

    # B's failed write was rolled back: B and a fresh pod read A's acknowledged one.
    b.hydrate(db)
    assert (db / "events.parquet").read_bytes() == b"v2 by a"
    manifest = b.current_manifest(b.rel_key(db))
    assert manifest is not None and manifest.gen == 2
    c = make_pod("pod-c")
    c.hydrate(_hub_dir(c, rel))
    assert (_hub_dir(c, rel) / "events.parquet").read_bytes() == b"v2 by a"


def _increment(pod: GenerationStore, d: Path, *, lock_key: str | None) -> bool:
    """One whole-dir edit as event_editing does it: (LOG_DATA,) hydrate, read the
    base generation, rewrite inside a registered write, replace persist on that
    base. False when the persist was refused as stale (the write is rolled back)."""
    lock = (
        advisory_lock_sync(LockNs.LOG_DATA, lock_key, timeout=30.0, engine=pod.engine)
        if lock_key is not None
        else contextlib.nullcontext()
    )
    with lock:
        pod.hydrate(d)
        base = pod.local_generation(d)
        try:
            with pod.writing(d):
                n = int((d / "counter").read_text())
                (d / "counter").write_text(str(n + 1))
                pod.persist(d, base_gen=base)
        except StaleGeneration:
            return False
    return True


@pytest.mark.parametrize("locked", [True, False], ids=["log-data-lock", "no-lock"])
def test_concurrent_whole_dir_edits_from_two_pods_lose_no_update(
    make_pod: MakePod, locked: bool
) -> None:
    """Two pods (separate Postgres sessions) increment one counter file with
    whole-dir replace writes while a reader thread per pod keeps hydrating (the
    events-table poll). With the LOG_DATA lock every edit lands; without it some
    are refused as stale, but none is lost: the final value is exactly the number
    of acknowledged edits and the generation moved once per acknowledged edit."""
    a, b = make_pod("pod-a"), make_pod("pod-b")
    rel = f"datasets/{uuid.uuid4().hex}/r1/data"
    da = _hub_dir(a, rel)
    da.mkdir(parents=True)
    (da / "counter").write_text("0")
    a.persist(da)
    lock_key = rel if locked else None
    acked: list[bool] = []
    errors: list[BaseException] = []
    done = threading.Event()
    # Same-pod writers are serialised by event_editing's per-log asyncio lock (and
    # LOG_DATA): without the cross-pod lock there is one writer per pod.
    per_pod, rounds = (3, 3) if locked else (1, 9)
    start = threading.Barrier(2 * per_pod + 2)

    def writer(pod: GenerationStore) -> None:
        start.wait()
        try:
            for _ in range(rounds):
                acked.append(_increment(pod, _hub_dir(pod, rel), lock_key=lock_key))
        except BaseException as exc:
            errors.append(exc)

    def poller(pod: GenerationStore) -> None:
        start.wait()
        try:
            while not done.is_set():
                pod.hydrate(_hub_dir(pod, rel))
        except BaseException as exc:
            errors.append(exc)

    writers = [threading.Thread(target=writer, args=(p,)) for p in (a, b) for _ in range(per_pod)]
    pollers = [threading.Thread(target=poller, args=(p,)) for p in (a, b)]
    for t in writers + pollers:
        t.start()
    for t in writers:
        t.join()
    done.set()
    for t in pollers:
        t.join()
    assert errors == []
    ok = sum(acked)
    if locked:
        assert ok == 18
    c = make_pod("pod-c")
    dc = _hub_dir(c, rel)
    c.hydrate(dc)
    assert int((dc / "counter").read_text()) == ok
    manifest = c.current_manifest(c.rel_key(dc))
    assert manifest is not None and manifest.gen == 1 + ok
