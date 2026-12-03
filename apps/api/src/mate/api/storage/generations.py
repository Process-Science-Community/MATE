"""Storage generations: cross-pod coherence for the S3-backed local cache (04 §3.4).

The unit is a storage dir (a log dir, a module result dir, a hub revision dir, a
staging dir); its key is ``rel_key(dir)``. One ``storage_generations`` row per key
is the only source of truth for "what is the current content of this dir": a
generation number and a manifest ``{"v": 1, "files": {relpath: {"o": obj, "s": size}}}``
whose objects live at ``{key}{obj}`` with ``obj = "o/{relpath}~{objid}"``. Objects
are immutable and never overwritten; a writer uploads fresh objects and then moves
the row on with a compare-and-swap on ``gen``. A root ``original.*`` (the retained
upload) is stored out of band at ``{key}{name}`` and is not part of the manifest.

Each pod keeps a stamp ``{dir}/.mate-gen.json`` (never uploaded) recording the
generation its local copy reflects and, per file, the object it came from plus the
local ``(size, mtime_ns)`` it had when it was written. The stamp tells a reader
which local files are clean copies of a generation (safe to replace or delete) and
which are local writes not yet persisted (never touched by a hydrate).

- ``persist`` (writers): under ``advisory_lock_sync(STORAGE_DIR, key)`` and the
  per-dir in-process lock. ``replace`` publishes the local tree and refuses unless
  the local copy is based on the current generation (``StaleGeneration``);
  ``merge`` adds / removes named files on top of the current manifest (independent
  keys, last writer per file wins). A tombstoned key, or a new key whose log is
  gone, refuses (``StorageKeyDeleted``). S3 or DB failures raise
  ``StoragePersistError``; uploaded but unreferenced objects are left to GC.
- ``hydrate`` (readers): one PK lookup per call (``STORAGE_GEN_CHECK_TTL_MS`` = 0:
  always). Files whose object changed are downloaded to a temp dir and swapped in
  with ``os.replace`` (an open handle keeps the old inode) and a fresh mtime, so
  identity-keyed in-process caches see a new file. A local file that is not a clean
  copy survives only while a write registered on this pod covers it
  (``writing`` / ``begin_write``); the stamp then keeps its base generation, so a
  replace persist of that write is still checked against what it was built on.
  Otherwise it is a leftover and is replaced or removed. A failed registered write
  is rolled back. With the DB down a stamped dir is served as is; an unstamped one
  raises ``DatabaseUnavailable`` (503).
- legacy layout: a key with no row whose prefix holds objects mirrored by a
  pre-generation build (``{key}{relpath}``) is adopted as gen 1 on first read or
  merge, its manifest pointing at those objects.
- ``tombstone_*``: delete = new generation with an empty manifest and
  ``deleted_at``; persist never resurrects it. GC drops the row after
  ``STORAGE_TOMBSTONE_TTL_S``.
- ``gc_once``: deletes objects no manifest references once they are older than
  ``STORAGE_GC_GRACE_S`` (a reader may still be fetching an older manifest).

Every function here is for S3 mode; ``mate.api.storage.sync`` keeps the no-op
local-mode entry points. SQL is SQLAlchemy Core on the sync pool and runs on both
SQLite and Postgres. Timestamps use the DB clock (``db_utcnow``).
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Generator, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Engine, Table, delete, exists, insert, literal, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from mate.api.config import get_settings
from mate.api.coord.locks import LockLost, LockTimeout, advisory_lock_sync
from mate.api.db.dialect import db_utcnow, db_utcnow_plus
from mate.api.db.engine import get_sync_engine
from mate.api.db.ha_ids import LockNs
from mate.api.db.models import EventLog, StorageGeneration
from mate.api.db.resilience import (
    DatabaseUnavailable,
    is_transient_db_error,
    with_db_retry_sync,
)
from mate.api.instance import instance_id
from mate.api.storage import eviction, quota, s3
from mate.api.storage.config import StorageSettings, get_storage_settings, is_s3
from mate.api.uuid7 import uuid7

log = structlog.get_logger(__name__)

# 04 §4.5 names these as settings; until they move into `config.Settings` (S9 /
# the step that owns config.py) they are module constants, overridable per store.
STORAGE_GEN_CHECK_TTL_MS = 0  # hydrate DB check TTL (0 = check on every hydrate)
STORAGE_LOCK_TIMEOUT_S = 60.0  # persist lock wait
STORAGE_GC_GRACE_S = 900  # unreferenced objects younger than this survive GC
STORAGE_TOMBSTONE_TTL_S = 604_800  # tombstone rows live 7 days
HYDRATE_DB_DEADLINE_S = 10.0  # with_db_retry deadline for the hydrate lookup

MANIFEST_VERSION = 1
STAMP_NAME = ".mate-gen.json"
_EXCLUDED_PREFIX = ".mate-"  # the stamp, temp dirs: never part of a manifest
_TMP_PREFIX = ".mate-tmp-"
_OBJ_DIR = "o/"

_T = cast(Table, StorageGeneration.__table__)
_EMPTY_MANIFEST: dict[str, Any] = {"v": MANIFEST_VERSION, "files": {}}


# --------------------------------------------------------------------------- #
# Public types
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FileRef:
    obj: str  # relative to the key: "o/{relpath}~{objid}"
    size: int


@dataclass(frozen=True)
class Manifest:
    gen: int
    files: Mapping[str, FileRef]
    deleted: bool
    v: int = MANIFEST_VERSION


class StaleGeneration(Exception):  # noqa: N818 - name fixed by the 04 §4.3 interface
    """A replace persist whose local copy is not based on the current generation."""

    def __init__(self, key: str, local_gen: int, remote_gen: int) -> None:
        super().__init__(f"{key}: local generation {local_gen}, remote {remote_gen}")
        self.key = key
        self.local_gen = local_gen
        self.remote_gen = remote_gen


class StorageKeyDeleted(Exception):  # noqa: N818 - name fixed by the 04 §4.3 interface
    """The key is tombstoned, or it is new and its log no longer exists."""


class StoragePersistError(Exception):
    """Persist failed (S3, DB, lock); the remote state is unchanged."""


class StorageCacheFull(Exception):  # noqa: N818 - name fixed by the 04 §4.3 interface
    """The local cache has no room for a hydrate (raised by the S9 high-water guard)."""


class UnsupportedManifest(Exception):  # noqa: N818 - descriptive name
    """The row's manifest format is newer than this build understands (rollback)."""


# --------------------------------------------------------------------------- #
# Local helpers: stamp, tree, identity
# --------------------------------------------------------------------------- #


@dataclass
class _StampFile:
    obj: str
    size: int
    mtime_ns: int


@dataclass
class _Stamp:
    key: str
    gen: int
    files: dict[str, _StampFile] = field(default_factory=lambda: {})
    originals: dict[str, tuple[int, int]] = field(default_factory=lambda: {})


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_size, st.st_mtime_ns


def _read_stamp(local_dir: Path, key: str) -> _Stamp | None:
    """The dir's stamp, or None (absent, unreadable, or written for another key)."""
    try:
        raw = json.loads((local_dir / STAMP_NAME).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("key") != key:
        return None
    try:
        files = {
            str(rel): _StampFile(str(f["o"]), int(f["s"]), int(f["m"]))
            for rel, f in dict(raw.get("files") or {}).items()
        }
        originals = {
            str(name): (int(o["s"]), int(o["m"]))
            for name, o in dict(raw.get("originals") or {}).items()
        }
        return _Stamp(key=key, gen=int(raw["gen"]), files=files, originals=originals)
    except (KeyError, TypeError, ValueError):
        return None


def _write_stamp(local_dir: Path, stamp: _Stamp) -> None:
    """Atomic (tmp + ``os.replace``)."""
    body = {
        "key": stamp.key,
        "gen": stamp.gen,
        "files": {r: {"o": f.obj, "s": f.size, "m": f.mtime_ns} for r, f in stamp.files.items()},
        "originals": {n: {"s": s, "m": m} for n, (s, m) in stamp.originals.items()},
    }
    local_dir.mkdir(parents=True, exist_ok=True)
    tmp = local_dir / f"{_TMP_PREFIX}stamp-{uuid.uuid4().hex}"
    tmp.write_text(json.dumps(body, separators=(",", ":")))
    os.replace(tmp, local_dir / STAMP_NAME)


def _is_original_name(name: str) -> bool:
    return name.startswith("original.")


def _local_files(local_dir: Path) -> dict[str, Path]:
    """The dir's manifest-eligible files: everything except names starting with
    ``.mate-`` (stamp, temp dirs), a root ``original.*``, and subdirectories that
    carry their own stamp (a nested key persists itself)."""
    out: dict[str, Path] = {}
    if not local_dir.is_dir():
        return out
    for root, dirs, files in os.walk(local_dir):
        here = Path(root)
        at_root = here == local_dir
        dirs[:] = [
            d
            for d in dirs
            if not d.startswith(_EXCLUDED_PREFIX) and not (here / d / STAMP_NAME).exists()
        ]
        for name in files:
            if name.startswith(_EXCLUDED_PREFIX) or (at_root and _is_original_name(name)):
                continue
            path = here / name
            out[path.relative_to(local_dir).as_posix()] = path
    return out


def _local_originals(local_dir: Path) -> list[Path]:
    if not local_dir.is_dir():
        return []
    return sorted(p for p in local_dir.glob("original.*") if p.is_file())


def _check_rel(rel: str) -> str:
    parts = rel.split("/")
    if not rel or rel.startswith("/") or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"invalid storage relpath {rel!r}")
    if parts[0].startswith(_EXCLUDED_PREFIX) or (len(parts) == 1 and _is_original_name(rel)):
        raise ValueError(f"{rel!r} is not a manifest file")
    return rel


def _new_obj(rel: str) -> str:
    return f"{_OBJ_DIR}{rel}~{uuid7().hex}"


def _manifest_json(files: Mapping[str, FileRef]) -> dict[str, Any]:
    return {
        "v": MANIFEST_VERSION,
        "files": {r: {"o": f.obj, "s": f.size} for r, f in sorted(files.items())},
    }


def _parse_manifest(gen: int, raw: Any, deleted: bool) -> Manifest:
    data: dict[str, Any] = raw if isinstance(raw, dict) else json.loads(str(raw))
    v = int(data.get("v", 1))
    if v > MANIFEST_VERSION:
        raise UnsupportedManifest(f"manifest v{v} > supported v{MANIFEST_VERSION}")
    files = {
        str(rel): FileRef(str(f["o"]), int(f["s"]))
        for rel, f in dict(data.get("files") or {}).items()
    }
    return Manifest(gen=gen, files=files, deleted=deleted, v=v)


def _owner(rel: str) -> tuple[str | None, str | None]:
    """``(user_id, log_id)`` for a data-dir-relative key path (no storage prefix)."""
    parts = [p for p in rel.split("/") if p]

    def _id(value: str) -> str | None:
        return value if len(value) <= 36 else None

    if len(parts) >= 4 and parts[0] == "users" and parts[2] in ("event_logs", "module_results"):
        return _id(parts[1]), _id(parts[3])
    if len(parts) >= 2 and parts[0] in ("users", "staging"):
        return _id(parts[1]), None
    return None, None


def _remove_empty_parents(path: Path, stop: Path) -> None:
    parent = path.parent
    while parent != stop and stop in parent.parents:
        try:
            parent.rmdir()
        except OSError:
            return
        parent = parent.parent


# --------------------------------------------------------------------------- #
# The store
# --------------------------------------------------------------------------- #


@dataclass
class _Row:
    gen: int
    manifest: Manifest
    deleted: bool


class GenerationStore:
    """Generation-managed storage for one process ("pod").

    Production uses one per process (:func:`default_store`), resolving the data
    dir, S3 settings, sync engine and instance id from the environment on every
    call. Tests build several with explicit values to act as several pods (each
    with its own data dir, stamps and in-process caches) in one process.
    """

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        storage: StorageSettings | None = None,
        engine: Engine | None = None,
        pod: str | None = None,
        gen_check_ttl_ms: int = STORAGE_GEN_CHECK_TTL_MS,
        lock_timeout_s: float = STORAGE_LOCK_TIMEOUT_S,
        gc_grace_s: float = STORAGE_GC_GRACE_S,
        tombstone_ttl_s: float = STORAGE_TOMBSTONE_TTL_S,
        hydrate_db_deadline_s: float = HYDRATE_DB_DEADLINE_S,
    ) -> None:
        self._data_dir = data_dir
        self._storage = storage
        self._engine = engine
        self._pod = pod
        self.gen_check_ttl_ms = gen_check_ttl_ms
        self.lock_timeout_s = lock_timeout_s
        self.gc_grace_s = gc_grace_s
        self.tombstone_ttl_s = tombstone_ttl_s
        self.hydrate_db_deadline_s = hydrate_db_deadline_s
        self._validated: dict[str, tuple[int, float]] = {}
        self._dir_locks: dict[str, threading.RLock] = {}
        self._state_lock = threading.Lock()
        # Local writes in flight on this pod: token -> (resolved dir, relpaths or
        # None = the whole dir). A hydrate keeps an unstamped local file only while
        # one of these covers it; anything else is replaced / removed per manifest.
        self._pending: dict[int, tuple[Path, frozenset[str] | None]] = {}
        self._pending_seq = itertools.count()
        # Keys with no row whose prefix held no legacy (pre-generation) objects.
        # Nothing writes the legacy layout any more, so the answer is final.
        self._no_legacy: set[str] = set()

    # -- resolution --------------------------------------------------------

    @property
    def data_dir(self) -> Path:
        return (self._data_dir or get_settings().data_dir).resolve()

    @property
    def storage(self) -> StorageSettings:
        return self._storage or get_storage_settings()

    @property
    def engine(self) -> Engine:
        return self._engine if self._engine is not None else get_sync_engine()

    @property
    def pod(self) -> str:
        return self._pod or instance_id()

    def _rel(self, local_dir: Path) -> str:
        return local_dir.resolve().relative_to(self.data_dir).as_posix()

    def rel_key(self, local_dir: Path) -> str:
        """The S3 key prefix (and ``storage_generations.key``) of ``local_dir``."""
        prefix = self.storage.prefix.strip("/")
        rel = self._rel(local_dir)
        base = f"{prefix}/{rel}" if prefix else rel
        return base.rstrip("/") + "/"

    def _local_dir_for(self, key: str) -> Path:
        prefix = self.storage.prefix.strip("/")
        rel = key[len(prefix) + 1 :] if prefix else key
        return self.data_dir / rel.rstrip("/")

    def _owner_of(self, local_dir: Path) -> tuple[str | None, str | None]:
        return _owner(self._rel(local_dir))

    @contextlib.contextmanager
    def _dir_lock(self, key: str) -> Generator[None]:
        with self._state_lock:
            lock = self._dir_locks.setdefault(key, threading.RLock())
        with lock:
            yield

    def _set_validated(self, key: str, gen: int) -> None:
        with self._state_lock:
            self._validated[key] = (gen, time.monotonic())

    def forget(self, local_dir: Path) -> None:
        """Drop the hydrate short-circuit for ``local_dir`` (after a local eviction).

        A dir outside the data dir has no key and nothing to forget.
        """
        try:
            key = self.rel_key(local_dir)
        except ValueError:
            return
        with self._state_lock:
            for k in [k for k in self._validated if k.startswith(key)]:
                del self._validated[k]

    # -- local writes in flight ----------------------------------------------

    def begin_write(self, local_dir: Path, rels: Iterable[str] | None = None) -> int:
        """Register a local write into ``local_dir`` (``rels``, or the whole dir)
        that a persist will publish. Until :meth:`end_write`, a hydrate on this pod
        keeps the written files and does not move the dir's base generation on."""
        scope = None if rels is None else frozenset(_check_rel(r) for r in rels)
        with self._state_lock:
            token = next(self._pending_seq)
            self._pending[token] = (local_dir.resolve(), scope)
        return token

    def end_write(self, token: int, *, ok: bool) -> None:
        """End a registered write. ``ok=False`` (the write or its persist failed)
        rolls the local write back: its unpersisted files are removed, so the next
        hydrate serves the current generation instead of uncommitted bytes."""
        with self._state_lock:
            entry = self._pending.get(token)
        if entry is None:
            return
        local_dir, scope = entry
        key = self.rel_key(local_dir)
        with self._dir_lock(key):
            with self._state_lock:
                del self._pending[token]
            if not ok:
                self._rollback(local_dir, key, scope)

    @contextlib.contextmanager
    def writing(
        self, local_dir: Path, rels: Iterable[str] | None = None, *, rollback: bool = True
    ) -> Generator[None]:
        """:meth:`begin_write` .. :meth:`end_write` around the block; ``rollback=False``
        never removes files when the block raises (a module run: its direct writes
        stay for the next run to publish, or for a hydrate to replace)."""
        token = self.begin_write(local_dir, rels)
        ok = False
        try:
            yield
            ok = True
        finally:
            self.end_write(token, ok=ok or not rollback)

    def unpublished(self, local_dir: Path, *, include_dir_writes: bool = False) -> list[str]:
        """Local files of ``local_dir`` that are not clean copies of a generation
        and that no write in flight on this pod covers (files a writer put there
        directly, to be published by its next persist). ``include_dir_writes``:
        only writes registered for named files count as in flight; files covered
        by a whole-dir registration (a module run that may write there directly)
        are reported, so a persist can publish them."""
        key = self.rel_key(local_dir)
        with self._dir_lock(key):
            stamp = _read_stamp(local_dir, key)
            known = stamp.files if stamp else {}
            out: list[str] = []
            for rel, path in _local_files(local_dir).items():
                k = known.get(rel)
                if k is not None and _identity(path) == (k.size, k.mtime_ns):
                    continue
                if not self._is_pending(path, named_only=include_dir_writes):
                    out.append(rel)
            return sorted(out)

    def _is_pending(self, path: Path, *, named_only: bool = False) -> bool:
        path = path.resolve()
        with self._state_lock:
            entries = list(self._pending.values())
        for d, scope in entries:
            if d != path and d not in path.parents:
                continue
            if named_only and scope is None:
                continue
            if scope is None or path.relative_to(d).as_posix() in scope:
                return True
        return False

    def _rollback(self, local_dir: Path, key: str, scope: frozenset[str] | None) -> None:
        stamp = _read_stamp(local_dir, key)
        known = stamp.files if stamp else {}
        rels = scope if scope is not None else frozenset(_local_files(local_dir))
        dropped = 0
        for rel in rels:
            path = local_dir / rel
            ident = _identity(path)
            if ident is None:
                continue
            k = known.get(rel)
            if k is not None and (k.size, k.mtime_ns) == ident:
                continue  # a clean copy: nothing of the failed write in it
            if self._is_pending(path):
                continue  # another writer's file on this pod
            path.unlink()
            _remove_empty_parents(path, local_dir)
            dropped += 1
        if dropped:
            log.info("storage.local_write_rolled_back", key=key, files=dropped)

    # -- DB ----------------------------------------------------------------

    def _read_row(self, key: str) -> _Row | None:
        with self.engine.connect() as conn:
            r = conn.execute(
                select(_T.c.gen, _T.c.manifest, _T.c.deleted_at).where(_T.c.key == key)
            ).first()
        if r is None:
            return None
        deleted = r.deleted_at is not None
        return _Row(
            gen=int(r.gen),
            manifest=_parse_manifest(int(r.gen), r.manifest, deleted),
            deleted=deleted,
        )

    def keys_under(self, prefix: str) -> dict[str, bool]:
        """Every generation key starting with ``prefix`` -> whether it is tombstoned."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(_T.c.key, _T.c.deleted_at).where(
                    _T.c.key.startswith(prefix, autoescape=True)
                )
            ).all()
        return {str(r.key): r.deleted_at is not None for r in rows}

    def local_dir_for(self, key: str) -> Path:
        """The local dir of a generation key (inverse of :meth:`rel_key`)."""
        return self._local_dir_for(key)

    def current_manifest(self, key: str) -> Manifest | None:
        row = self._read_row(key)
        return None if row is None else row.manifest

    def _log_alive(self, log_id: str) -> bool:
        with self.engine.connect() as conn:
            return (
                conn.execute(
                    select(EventLog.id).where(EventLog.id == log_id, EventLog.deleted_at.is_(None))
                ).first()
                is not None
            )

    def _cas(
        self,
        key: str,
        row: _Row | None,
        files: Mapping[str, FileRef],
        owner: tuple[str | None, str | None],
    ) -> int:
        """Move the row from ``row.gen`` to ``row.gen + 1`` (or insert gen 1)."""
        manifest = _manifest_json(files)
        try:
            with self.engine.begin() as conn:
                now = db_utcnow(conn)
                later = db_utcnow_plus(conn, self.gc_grace_s)
                if row is None:
                    user_id, log_id = owner
                    if log_id is None:
                        conn.execute(
                            insert(_T).values(
                                key=key,
                                gen=1,
                                manifest=manifest,
                                user_id=user_id,
                                log_id=None,
                                deleted_at=None,
                                gc_after=later,
                                updated_at=now,
                                updated_by=self.pod,
                            )
                        )
                        return 1
                    # Only for a live log: a writer of a deleted log never creates its key.
                    alive = exists().where(EventLog.id == log_id, EventLog.deleted_at.is_(None))
                    values = select(
                        literal(key, _T.c.key.type),
                        literal(1, _T.c.gen.type),
                        literal(manifest, _T.c.manifest.type),
                        literal(user_id, _T.c.user_id.type),
                        literal(log_id, _T.c.log_id.type),
                        later,
                        now,
                        literal(self.pod, _T.c.updated_by.type),
                    ).where(alive)
                    cols = [
                        "key",
                        "gen",
                        "manifest",
                        "user_id",
                        "log_id",
                        "gc_after",
                        "updated_at",
                        "updated_by",
                    ]
                    # RETURNING, not rowcount: psycopg reports -1 for INSERT ... SELECT.
                    stmt = insert(_T).from_select(cols, values).returning(_T.c.gen)
                    if conn.execute(stmt).first() is None:
                        raise StorageKeyDeleted(f"{key}: log {log_id} does not exist")
                    return 1
                res = conn.execute(
                    update(_T)
                    .where(_T.c.key == key, _T.c.gen == row.gen, _T.c.deleted_at.is_(None))
                    .values(
                        gen=row.gen + 1,
                        manifest=manifest,
                        gc_after=later,
                        updated_at=now,
                        updated_by=self.pod,
                    )
                    .returning(_T.c.gen)
                )
                moved = res.first()
                if moved is not None:
                    return int(moved.gen)
        except IntegrityError:
            pass  # a concurrent first insert that bypassed the lock
        # Lost the CAS: only a writer that bypassed the lock (or lost it) gets here.
        now_row = self._read_row(key)
        if now_row is not None and now_row.deleted:
            raise StorageKeyDeleted(key)
        raise StaleGeneration(key, row.gen if row else 0, now_row.gen if now_row else 0)

    # -- persist -------------------------------------------------------------

    def persist(
        self,
        local_dir: Path,
        *,
        mode: Literal["replace", "merge"] = "replace",
        changed: Iterable[str] | None = None,
        deleted: Iterable[str] | None = None,
        base_gen: int | None = None,
        fence: Callable[[], None] | None = None,
        drop: Callable[[str], bool] | None = None,
    ) -> int:
        """Publish ``local_dir`` (``replace``) or named changes to it (``merge``).

        Returns the generation the dir now has. ``fence`` runs inside the lock right
        before the CAS; whatever it raises aborts the persist unchanged. ``drop``
        (merge only) also deletes every file of the current manifest it accepts,
        decided under the lock (a clear that cannot miss a concurrent writer's key).
        """
        if mode not in ("replace", "merge"):
            raise ValueError(f"unknown persist mode {mode!r}")
        if mode == "replace" and not local_dir.is_dir():
            return 0  # nothing written here (unchanged no-op)
        key = self.rel_key(local_dir)
        changed_set = {_check_rel(r) for r in (changed or ())}
        deleted_set = {_check_rel(r) for r in (deleted or ())}
        try:
            with (
                advisory_lock_sync(
                    LockNs.STORAGE_DIR, key, timeout=self.lock_timeout_s, engine=self.engine
                ) as handle,
                self._dir_lock(key),
            ):

                def before_commit() -> None:
                    if fence is not None:
                        fence()
                    handle.check()

                gen = self._persist_locked(
                    local_dir, key, mode, changed_set, deleted_set, base_gen, before_commit, drop
                )
        except (LockTimeout, LockLost) as exc:
            raise StoragePersistError(f"{key}: {type(exc).__name__}: {exc}") from exc
        except (s3.StorageError, SQLAlchemyError, DatabaseUnavailable, OSError) as exc:
            raise StoragePersistError(f"{key}: {type(exc).__name__}: {exc}") from exc
        eviction.touch(local_dir)
        return gen

    def _persist_locked(
        self,
        local_dir: Path,
        key: str,
        mode: str,
        changed: set[str],
        deleted: set[str],
        base_gen: int | None,
        before_commit: Callable[[], None],
        drop: Callable[[str], bool] | None = None,
    ) -> int:
        row = self._read_row(key)
        if row is None and mode == "merge":
            # A merge adds to what the dir holds: a pre-generation dir must be
            # adopted first, or its other files would vanish from the manifest.
            row = self._adopt_locked(local_dir, key)
        if row is not None and row.deleted:
            raise StorageKeyDeleted(key)
        remote_gen = row.gen if row else 0
        remote: Mapping[str, FileRef] = row.manifest.files if row else {}
        if drop is not None:
            deleted = deleted | {r for r in remote if drop(r)}
        stamp = _read_stamp(local_dir, key)
        new_files: dict[str, FileRef] = {}
        stamp_files: dict[str, _StampFile] = {}
        uploads: list[tuple[Path, str, str, tuple[int, int]]] = []  # path, rel, obj, ident

        def _upload(rel: str, path: Path, ident: tuple[int, int]) -> None:
            obj = _new_obj(rel)
            uploads.append((path, rel, obj, ident))
            new_files[rel] = FileRef(obj, ident[0])

        if mode == "replace":
            local_gen = base_gen if base_gen is not None else (stamp.gen if stamp else 0)
            if local_gen != remote_gen:
                raise StaleGeneration(key, local_gen, remote_gen)
            for rel, path in _local_files(local_dir).items():
                ident = _identity(path)
                if ident is None:
                    continue  # vanished while walking
                known = stamp.files.get(rel) if stamp else None
                ref = remote.get(rel)
                if known is not None and (known.size, known.mtime_ns) == ident:
                    if ref is None or ref.obj != known.obj:
                        # An untouched copy of an object the current generation no
                        # longer has: publishing it would revert a newer write.
                        raise StaleGeneration(key, local_gen, remote_gen)
                    new_files[rel] = ref
                    stamp_files[rel] = known
                else:
                    _upload(rel, path, ident)
        else:
            new_files.update({r: f for r, f in remote.items() if r not in deleted})
            if stamp:
                # Clean copies keep their entry even when the generation has a newer
                # object for them: the stamp then records the old object and the next
                # hydrate fetches the new one. (Dropping the entry would turn the
                # stale copy into an unknown local file.)
                stamp_files.update({r: f for r, f in stamp.files.items() if r in new_files})
            for rel in sorted(changed - deleted):
                path = local_dir / rel
                ident = _identity(path)
                if ident is None:  # removed locally meanwhile: a removal, not an upload
                    new_files.pop(rel, None)
                    stamp_files.pop(rel, None)
                    continue
                _upload(rel, path, ident)

        originals = self._pending_originals(local_dir, stamp) if mode == "replace" else []
        fresh = [f"{key}{obj}" for _p, _rel, obj, _ident in uploads]
        try:
            s3.upload_files(
                [(p, f"{key}{obj}") for p, _rel, obj, _ident in uploads]
                + [(p, f"{key}{p.name}") for p, _ident in originals],
                self.storage,
            )
            for path, rel, obj, ident in uploads:
                if _identity(path) != ident:
                    raise StoragePersistError(f"{key}: {rel} changed while it was uploaded")
                stamp_files[rel] = _StampFile(obj, ident[0], ident[1])
            before_commit()
            if row is not None and dict(remote) == new_files:
                gen = remote_gen  # nothing changed: no new generation
            elif row is None and mode == "merge" and not new_files:
                return 0  # nothing to publish and nothing published before
            else:
                gen = self._cas(key, row, new_files, self._owner_of(local_dir))
        except (
            StaleGeneration,
            StorageKeyDeleted,
            StoragePersistError,
            s3.StorageError,
            LockLost,
        ) as exc:
            # Certainly not committed: nobody references the fresh objects. (On a DB
            # error the commit may have happened; GC decides those later.)
            self._discard(fresh, exc)
            raise
        except Exception as exc:
            if not isinstance(exc, SQLAlchemyError | DatabaseUnavailable):
                self._discard(fresh, exc)  # a fence refusal, a bug: before the CAS
            raise

        # Reconcile local to the new manifest: removed files and clean copies of
        # files another pod removed go; unknown local files (unpersisted writes of
        # another writer on this pod) stay.
        if stamp is not None:
            gone = {r: f for r, f in stamp.files.items() if r not in new_files}
            self._drop_clean(local_dir, stamp, gone)
        for rel in deleted:
            target = local_dir / rel
            with contextlib.suppress(FileNotFoundError):
                target.unlink()
                _remove_empty_parents(target, local_dir)
        new_originals = dict(stamp.originals) if stamp else {}
        new_originals.update({p.name: ident for p, ident in originals})
        _write_stamp(
            local_dir,
            _Stamp(
                key=key,
                gen=gen,
                files={r: f for r, f in stamp_files.items() if r in new_files},
                originals=new_originals,
            ),
        )
        self._set_validated(key, gen)
        log.info(
            "storage.persist",
            key=key,
            mode=mode,
            gen=gen,
            uploaded=len(uploads),
            files=len(new_files),
        )
        return gen

    def _discard(self, keys: list[str], cause: BaseException) -> None:
        try:
            s3.delete_keys(keys, self.storage)
        except s3.StorageError as exc:
            log.warning("storage.discard_failed", objects=len(keys), error=str(exc))
        log.info("storage.persist_aborted", objects=len(keys), cause=type(cause).__name__)

    def _pending_originals(
        self, local_dir: Path, stamp: _Stamp | None
    ) -> list[tuple[Path, tuple[int, int]]]:
        out: list[tuple[Path, tuple[int, int]]] = []
        for path in _local_originals(local_dir):
            ident = _identity(path)
            if ident is not None and (stamp is None or stamp.originals.get(path.name) != ident):
                out.append((path, ident))
        return out

    def persist_original(self, local_dir: Path) -> None:
        """Upload the dir's root ``original.*`` to ``{key}original.{ext}`` (once)."""
        key = self.rel_key(local_dir)
        try:
            with self._dir_lock(key):
                stamp = _read_stamp(local_dir, key)
                pending = self._pending_originals(local_dir, stamp)
                if not pending:
                    return
                s3.upload_files([(p, f"{key}{p.name}") for p, _ in pending], self.storage)
                stamp = _read_stamp(local_dir, key) or _Stamp(key=key, gen=0)
                stamp.originals.update({p.name: ident for p, ident in pending})
                _write_stamp(local_dir, stamp)
        except (s3.StorageError, OSError) as exc:
            raise StoragePersistError(f"{key}: {type(exc).__name__}: {exc}") from exc

    # -- legacy (pre-generation) layout ---------------------------------------

    def _legacy_files(self, key: str) -> dict[str, FileRef]:
        """Objects a pre-generation build mirrored at ``{key}{relpath}``.

        Skipped: the generation layout's own ``o/`` objects, the out-of-band root
        ``original.*``, ``.mate-*`` names and ``_v_*`` subdirs (filter variants are
        nested keys of their own, adopted when they are read).
        """
        files: dict[str, FileRef] = {}
        for o in s3.list_objects(key, self.storage):
            rel = o.key[len(key) :]
            if rel.startswith(_OBJ_DIR) or any(p.startswith("_v_") for p in rel.split("/")[:-1]):
                continue
            try:
                _check_rel(rel)
            except ValueError:
                continue
            files[rel] = FileRef(rel, int(o.size))
        return files

    def _adopt_locked(self, local_dir: Path, key: str) -> _Row | None:
        """Adopt a key that has objects in the legacy layout but no row as gen 1,
        its manifest pointing at the legacy objects (no copy). Caller holds the
        STORAGE_DIR lock and the dir lock; the insert is the CAS (``row is None``)
        with the live-log guard, so a deleted log's leftovers are never adopted."""
        with self._state_lock:
            if key in self._no_legacy:
                return None
        files = self._legacy_files(key)
        if not files:
            with self._state_lock:
                self._no_legacy.add(key)
            return None
        try:
            self._cas(key, None, files, self._owner_of(local_dir))
        except StorageKeyDeleted:
            return None
        except StaleGeneration:
            pass  # adopted (or written) by another pod meanwhile: read theirs
        log.info("storage.legacy_adopted", key=key, files=len(files))
        return self._read_row(key)

    def _adopt(self, local_dir: Path, key: str) -> _Row | None:
        with self._state_lock:
            if key in self._no_legacy:
                return None
        try:
            with (
                advisory_lock_sync(
                    LockNs.STORAGE_DIR, key, timeout=self.lock_timeout_s, engine=self.engine
                ),
                self._dir_lock(key),
            ):
                return self._read_row(key) or self._adopt_locked(local_dir, key)
        except (s3.StorageError, LockTimeout, LockLost, SQLAlchemyError, DatabaseUnavailable):
            # Never fail a read of a dir this pod may be writing over a legacy probe.
            log.warning("storage.legacy_probe_failed", key=key, exc_info=True)
            return None

    # -- hydrate -------------------------------------------------------------

    def hydrate(self, local_dir: Path, *, include_original: bool = False) -> None:
        """Bring ``local_dir`` to the current generation (generation-checked)."""
        key = self.rel_key(local_dir)
        if include_original:
            self.hydrate_original(local_dir)
        with self._state_lock:
            hit = self._validated.get(key)
        if hit is not None and (time.monotonic() - hit[1]) * 1000 < self.gen_check_ttl_ms:
            return
        try:
            row = with_db_retry_sync(
                lambda: self._read_row(key),
                op="storage.hydrate",
                deadline_s=self.hydrate_db_deadline_s,
            )
        except Exception as exc:
            if not is_transient_db_error(exc):
                raise
            if (local_dir / STAMP_NAME).exists():
                log.warning("storage.hydrate_stale_served", key=key, error=type(exc).__name__)
                return
            raise DatabaseUnavailable(f"storage generation lookup failed for {key}") from exc
        if row is None:
            stamp = _read_stamp(local_dir, key)
            if stamp is None or stamp.gen == 0:
                row = self._adopt(local_dir, key)
        for attempt in (1, 2):
            try:
                self._apply(local_dir, key, row)
                return
            except s3.StorageError as exc:
                # An object GC'd under a slow reader (only after the grace period):
                # re-read the row once and retry against the newer manifest.
                if attempt == 2:
                    if (local_dir / STAMP_NAME).exists():
                        log.warning("storage.hydrate_stale_served", key=key, error=str(exc))
                        return
                    raise
                row = self._read_row(key)

    def _apply(self, local_dir: Path, key: str, row: _Row | None) -> None:
        with self._dir_lock(key):
            stamp = _read_stamp(local_dir, key)
            if row is not None and stamp is not None and stamp.gen > row.gen:
                # This pod persisted after our lookup: the row we hold is older than
                # the local copy. Look again instead of rolling the dir back.
                row = self._read_row(key)
            if row is None:
                if stamp is not None and stamp.gen > 0:
                    # Persisted once, now gone remotely (purged): drop the clean copies.
                    self._drop_clean(local_dir, stamp, stamp.files)
                    _write_stamp(local_dir, _Stamp(key=key, gen=0, originals=stamp.originals))
                return
            if row.deleted:
                self._wipe(local_dir)
                self._set_validated(key, row.gen)
                return
            self._sync_to(local_dir, key, row, stamp)
            self._set_validated(key, row.gen)
        eviction.touch(local_dir)

    def _drop_clean(self, local_dir: Path, stamp: _Stamp, files: Mapping[str, _StampFile]) -> None:
        for rel, known in files.items():
            path = local_dir / rel
            if _identity(path) == (known.size, known.mtime_ns):
                path.unlink()
                _remove_empty_parents(path, local_dir)

    @staticmethod
    def _wipe(local_dir: Path) -> None:
        shutil.rmtree(local_dir, ignore_errors=True)

    def _sync_to(self, local_dir: Path, key: str, row: _Row, stamp: _Stamp | None) -> None:
        """Make ``local_dir`` the row's generation.

        A local file that is not a clean copy (not in the stamp, or changed since) is
        kept only while a write on this pod covers it (:meth:`begin_write`); then the
        stamp keeps its old generation, so a replace persist built on that write is
        still checked against the generation the write started from. Without a
        pending write such a file is a leftover (a failed or crashed persist) and is
        replaced or removed like any stale copy.
        """
        known = stamp.files if stamp else {}
        base = stamp.gen if stamp else 0
        keep: dict[str, _StampFile] = {}
        fetch: list[tuple[str, FileRef]] = []
        drop: list[str] = []
        pending = False
        for rel, ref in row.manifest.files.items():
            path = local_dir / rel
            ident = _identity(path)
            k = known.get(rel)
            if ident is None:
                fetch.append((rel, ref))
            elif k is None or (k.size, k.mtime_ns) != ident:
                if self._is_pending(path):
                    pending = True  # a local write about to be persisted
                    continue
                fetch.append((rel, ref))
            elif k.obj == ref.obj:
                keep[rel] = k
            else:
                fetch.append((rel, ref))
        for rel, path in _local_files(local_dir).items():
            if rel in row.manifest.files:
                continue
            k = known.get(rel)
            clean = k is not None and _identity(path) == (k.size, k.mtime_ns)
            if not clean and self._is_pending(path):
                pending = True
                continue
            drop.append(rel)
        gen = base if pending else row.gen
        if not fetch and not drop and gen == base and keep == known:
            return  # warm and current (or held at its base by a pending write)
        if fetch:
            keep.update(self._download(local_dir, key, fetch))
        for rel in drop:
            path = local_dir / rel
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
                _remove_empty_parents(path, local_dir)
        _write_stamp(
            local_dir,
            _Stamp(key=key, gen=gen, files=keep, originals=stamp.originals if stamp else {}),
        )
        log.info(
            "storage.hydrate",
            key=key,
            gen=row.gen,
            base=gen,
            fetched=len(fetch),
            dropped=len(drop),
        )

    def _download(
        self, local_dir: Path, key: str, fetch: list[tuple[str, FileRef]]
    ) -> dict[str, _StampFile]:
        tmp = local_dir / f"{_TMP_PREFIX}{uuid.uuid4().hex}"
        out: dict[str, _StampFile] = {}
        try:
            s3.download_files(
                [(f"{key}{ref.obj}", tmp / rel, ref.size) for rel, ref in fetch], self.storage
            )
            for rel, ref in fetch:
                dest = local_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(tmp / rel, dest)  # an open handle keeps the old inode
                t = time.time_ns()
                os.utime(dest, ns=(t, t))  # a new (ino, mtime_ns) for identity caches
                ident = _identity(dest)
                assert ident is not None
                out[rel] = _StampFile(ref.obj, ident[0], ident[1])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return out

    def hydrate_original(self, local_dir: Path) -> None:
        """Fetch the dir's retained ``original.*`` if it is not local (best effort)."""
        if _local_originals(local_dir):
            return
        key = self.rel_key(local_dir)
        try:
            local_dir.mkdir(parents=True, exist_ok=True)
            n = s3.download_prefix(
                key,
                local_dir,
                self.storage,
                skip=lambda rel: "/" in rel or not _is_original_name(rel),
            )
            log.info("storage.hydrate_original", dir=str(local_dir), key=key, objects=n)
        except s3.StorageError as exc:
            log.error("storage.hydrate_original_failed", dir=str(local_dir), error=str(exc))

    # -- cleanliness -----------------------------------------------------------

    def local_generation(self, local_dir: Path) -> int | None:
        stamp = _read_stamp(local_dir, self.rel_key(local_dir))
        return None if stamp is None else stamp.gen

    def is_local_clean(self, local_dir: Path) -> bool:
        """True iff the local copy equals the current generation exactly (safe to
        evict). Any doubt (no stamp, DB unreachable, local writes) answers False."""
        key = self.rel_key(local_dir)
        stamp = _read_stamp(local_dir, key)
        if stamp is None:
            return False
        try:
            row = self._read_row(key)
        except Exception:
            log.warning("storage.clean_check_failed", key=key, exc_info=True)
            return False
        if row is None or row.deleted or row.gen != stamp.gen:
            return False
        if {r: f.obj for r, f in stamp.files.items()} != {
            r: f.obj for r, f in row.manifest.files.items()
        }:
            return False
        local = _local_files(local_dir)
        if set(local) != set(stamp.files):
            return False
        return all(
            _identity(p) == (stamp.files[r].size, stamp.files[r].mtime_ns) for r, p in local.items()
        )

    def evictable(self, local_dir: Path) -> bool:
        """True iff deleting ``local_dir`` loses nothing: it and every nested key
        under it (a result dir's ``_v_*`` variants) equal their committed generation."""
        if not self.is_local_clean(local_dir):
            return False
        for root, dirs, _files in os.walk(local_dir):
            here = Path(root)
            dirs[:] = [d for d in dirs if not d.startswith(_EXCLUDED_PREFIX)]
            if here != local_dir and (here / STAMP_NAME).exists() and not self.is_local_clean(here):
                return False
        return True

    def clear_tree(self, local_dir: Path, *, keep: Callable[[str], bool] | None = None) -> None:
        """Merge-delete every file of ``local_dir``'s key (except those ``keep``
        accepts) and every file of each live key under it. Keys stay writable; a
        concurrent writer's new file either lands before the clear or survives it."""
        key = self.rel_key(local_dir)
        try:
            with self.engine.connect() as conn:
                below = [
                    str(k)
                    for k in conn.execute(
                        select(_T.c.key).where(
                            _T.c.key.startswith(key, autoescape=True),
                            _T.c.key != key,
                            _T.c.deleted_at.is_(None),
                        )
                    ).scalars()
                ]
        except (SQLAlchemyError, DatabaseUnavailable) as exc:
            raise StoragePersistError(f"{key}: {type(exc).__name__}: {exc}") from exc

        def own(rel: str) -> bool:
            return keep is None or not keep(rel)

        self.persist(local_dir, mode="merge", drop=own)
        for k in below:
            self.persist(self._local_dir_for(k), mode="merge", drop=lambda _r: True)

    # -- delete ----------------------------------------------------------------

    def _tombstone_where(self, conn: Any, where: Any) -> None:
        now = db_utcnow(conn)
        conn.execute(
            update(_T)
            .where(where, _T.c.deleted_at.is_(None))
            .values(
                gen=_T.c.gen + 1,
                manifest=_EMPTY_MANIFEST,
                deleted_at=now,
                gc_after=now,
                updated_at=now,
                updated_by=self.pod,
            )
        )

    def _ensure_tombstone(self, key: str, owner: tuple[str | None, str | None]) -> None:
        """Tombstone ``key`` and every key under it; insert a tombstone if it has no row."""
        for attempt in (1, 2):
            try:
                with self.engine.begin() as conn:
                    self._tombstone_where(conn, _T.c.key.startswith(key, autoescape=True))
                    if conn.execute(select(_T.c.key).where(_T.c.key == key)).first() is None:
                        now = db_utcnow(conn)
                        conn.execute(
                            insert(_T).values(
                                key=key,
                                gen=1,
                                manifest=_EMPTY_MANIFEST,
                                user_id=owner[0],
                                log_id=owner[1],
                                deleted_at=now,
                                gc_after=now,
                                updated_at=now,
                                updated_by=self.pod,
                            )
                        )
                return
            except IntegrityError:
                if attempt == 2:
                    raise

    def _forget_prefix(self, key: str) -> None:
        with self._state_lock:
            for k in [k for k in self._validated if k.startswith(key)]:
                del self._validated[k]

    def _delete_remote_prefix(self, key: str) -> None:
        try:
            s3.delete_prefix(key, self.storage)
        except s3.StorageError as exc:
            # The rows are tombstoned already; GC removes what is left.
            log.warning("storage.delete_prefix_failed", key=key, error=str(exc))
        quota.invalidate_usage_cache()

    def tombstone_dir(self, local_dir: Path) -> None:
        key = self.rel_key(local_dir)
        try:
            with (
                advisory_lock_sync(
                    LockNs.STORAGE_DIR, key, timeout=self.lock_timeout_s, engine=self.engine
                ),
                self._dir_lock(key),
            ):
                self._ensure_tombstone(key, self._owner_of(local_dir))
                self._delete_remote_prefix(key)
                self._wipe(local_dir)
                self._forget_prefix(key)
        except (LockTimeout, LockLost, SQLAlchemyError, DatabaseUnavailable) as exc:
            raise StoragePersistError(f"{key}: {type(exc).__name__}: {exc}") from exc
        log.info("storage.tombstone", key=key)

    def tombstone_log(self, user_id: str, log_id: str) -> None:
        """Tombstone a log's dir and every module result key of the log."""
        log_dir = self.data_dir / "users" / user_id / "event_logs" / log_id
        results = self.data_dir / "users" / user_id / "module_results" / log_id
        try:
            with self.engine.begin() as conn:
                self._tombstone_where(conn, _T.c.log_id == log_id)
            self._ensure_tombstone(self.rel_key(log_dir), (user_id, log_id))
        except (SQLAlchemyError, DatabaseUnavailable) as exc:
            raise StoragePersistError(f"log {log_id}: {type(exc).__name__}: {exc}") from exc
        for d in (log_dir, results):
            key = self.rel_key(d)
            self._delete_remote_prefix(key)
            self._wipe(d)
            self._forget_prefix(key)
        log.info("storage.tombstone_log", log_id=log_id)

    def tombstone_user(self, user_id: str) -> None:
        """Tombstone every key of a user (index on ``user_id``) and drop the user's
        prefixes (``users/{u}/``, ``staging/{u}/``) remotely and locally."""
        try:
            with self.engine.begin() as conn:
                self._tombstone_where(conn, _T.c.user_id == user_id)
        except (SQLAlchemyError, DatabaseUnavailable) as exc:
            raise StoragePersistError(f"user {user_id}: {type(exc).__name__}: {exc}") from exc
        for d in (self.data_dir / "users" / user_id, self.data_dir / "staging" / user_id):
            key = self.rel_key(d)
            self._delete_remote_prefix(key)
            self._wipe(d)
            self._forget_prefix(key)
        log.info("storage.tombstone_user", user_id=user_id)

    def clear_remote(self, local_dir: Path) -> None:
        """Empty the manifest of ``local_dir``'s key and every live key under it.

        Keys stay alive and local files stay in place (they become unpersisted local
        writes, so the next replace persist publishes what the caller kept). Each
        key is cleared under its own STORAGE_DIR lock.
        """
        key = self.rel_key(local_dir)
        try:
            with self.engine.connect() as conn:
                keys = [
                    str(k)
                    for k in conn.execute(
                        select(_T.c.key).where(
                            _T.c.key.startswith(key, autoescape=True), _T.c.deleted_at.is_(None)
                        )
                    ).scalars()
                ]
            for k in keys:
                sub = self._local_dir_for(k)
                with (
                    advisory_lock_sync(
                        LockNs.STORAGE_DIR, k, timeout=self.lock_timeout_s, engine=self.engine
                    ),
                    self._dir_lock(k),
                ):
                    row = self._read_row(k)
                    if row is None or row.deleted:
                        continue
                    gen = self._cas(k, row, {}, self._owner_of(sub))
                    stamp = _read_stamp(sub, k)
                    if sub.is_dir():
                        originals = stamp.originals if stamp else {}
                        _write_stamp(sub, _Stamp(k, gen, originals=originals))
                    self._set_validated(k, gen)
        except (LockTimeout, LockLost, SQLAlchemyError, DatabaseUnavailable) as exc:
            raise StoragePersistError(f"{key}: {type(exc).__name__}: {exc}") from exc
        log.info("storage.clear_remote", key=key, keys=len(keys))

    def delete_remote(self, local_dir: Path) -> None:
        """What ``sync.delete_dir_remote_sync`` means for its callers.

        A dir of a live log is cleared (its key stays writable); no caller does that
        any more since ``ResultCache.clear`` uses :meth:`clear_tree`, but a clear is
        the safe reading of it. Anything else (a deleted log or user, a hub
        revision) is a real delete: tombstone it.
        """
        _user_id, log_id = self._owner_of(local_dir)
        if log_id is not None and self._log_alive(log_id):
            self.clear_remote(local_dir)
        else:
            self.tombstone_dir(local_dir)

    # -- GC --------------------------------------------------------------------

    def gc_once(self, limit: int = 200) -> int:
        """One GC pass over rows due for it. Returns the number of objects deleted."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(_T.c.key, _T.c.gen, _T.c.manifest, _T.c.deleted_at)
                .where(_T.c.gc_after <= db_utcnow(conn))
                .order_by(_T.c.gc_after)
                .limit(limit)
            ).all()
        cutoff = datetime.now(UTC).timestamp() - self.gc_grace_s
        removed = 0
        for r in rows:
            key, gen, deleted_at = str(r.key), int(r.gen), r.deleted_at
            manifest = _parse_manifest(gen, r.manifest, deleted_at is not None)
            referenced = {f"{key}{f.obj}" for f in manifest.files.values()}
            # A live key's originals sit outside o/ and are never garbage; a
            # tombstone's whole prefix is.
            scan = key if deleted_at is not None else f"{key}{_OBJ_DIR}"
            objects = s3.list_objects(scan, self.storage)
            doomed = [
                o.key
                for o in objects
                if o.key not in referenced
                and o.last_modified is not None
                and o.last_modified < cutoff
            ]
            removed += s3.delete_keys(doomed, self.storage)
            young = sum(1 for o in objects if o.key not in referenced) - len(doomed)
            with self.engine.begin() as conn:
                this = (_T.c.key == key) & (_T.c.gen == gen)
                if deleted_at is not None:
                    if young == 0:
                        # Prefix confirmed empty: drop the tombstone once it expired.
                        expired = _T.c.deleted_at <= db_utcnow_plus(conn, -self.tombstone_ttl_s)
                        if conn.execute(
                            delete(_T).where(this, expired).returning(_T.c.key)
                        ).first():
                            continue
                    nxt: Any = (
                        db_utcnow_plus(conn, self.gc_grace_s)
                        if young
                        else deleted_at + timedelta(seconds=self.tombstone_ttl_s)
                    )
                else:
                    nxt = db_utcnow_plus(conn, self.gc_grace_s) if young else None
                # gen moved on meanwhile: leave the row to the next pass.
                conn.execute(update(_T).where(this).values(gc_after=nxt))
        if removed:
            log.info("storage.gc", rows=len(rows), objects_deleted=removed)
        return removed


# --------------------------------------------------------------------------- #
# HTTP mapping (04 §3.4.3, §4.6)
# --------------------------------------------------------------------------- #


async def _log_changed_handler(request: Request, exc: Exception) -> JSONResponse:
    log.info("storage.log_changed", path=request.url.path, error=str(exc))
    return JSONResponse(
        status_code=409,
        content={
            "detail": "The log was changed elsewhere; reload and try again.",
            "code": "log_changed",
        },
    )


async def _key_deleted_handler(request: Request, exc: Exception) -> JSONResponse:
    # 04 §3.14: a writer of a deleted log/user ("log deleted"); the resource is gone.
    log.info("storage.key_deleted", path=request.url.path, error=str(exc))
    return JSONResponse(
        status_code=404,
        content={"detail": "The log was deleted.", "code": "log_deleted"},
    )


async def _cache_full_handler(request: Request, exc: Exception) -> JSONResponse:
    log.warning("storage.cache_full", path=request.url.path, error=str(exc))
    return JSONResponse(
        status_code=503,
        content={"detail": "Local cache is full, retry shortly.", "code": "cache_full"},
        headers={"Retry-After": "10"},  # 04 §4.6
    )


async def _storage_unavailable_handler(request: Request, exc: Exception) -> JSONResponse:
    log.warning("storage.unavailable", path=request.url.path, error=f"{type(exc).__name__}: {exc}")
    return JSONResponse(
        status_code=503,
        content={
            "detail": "Storage temporarily unavailable, retry shortly.",
            "code": "storage_unavailable",
        },
        headers={"Retry-After": str(get_settings().db_retry_after_s)},
    )


def install_storage_error_handlers(app: FastAPI) -> None:
    """04 §4.6: ``StaleGeneration`` is ``409 log_changed`` (a whole-log write raced
    another); ``StorageCacheFull`` is ``503 cache_full`` + ``Retry-After: 10``; S3 and
    persist failures are ``503 storage_unavailable`` + ``Retry-After``;
    ``StorageKeyDeleted`` (the log or user is gone) is ``404 log_deleted``."""
    app.add_exception_handler(StaleGeneration, _log_changed_handler)
    app.add_exception_handler(StorageKeyDeleted, _key_deleted_handler)
    app.add_exception_handler(StorageCacheFull, _cache_full_handler)
    for exc_type in (s3.StorageError, StoragePersistError):
        app.add_exception_handler(exc_type, _storage_unavailable_handler)


# --------------------------------------------------------------------------- #
# Process default + module-level API (04 §4.3)
# --------------------------------------------------------------------------- #

_default = GenerationStore()


def default_store() -> GenerationStore:
    """This process's store (settings, sync pool and instance id resolved per call)."""
    return _default


def current_manifest(key: str) -> Manifest | None:
    return _default.current_manifest(key)


def local_generation(local_dir: Path) -> int | None:
    return _default.local_generation(local_dir)


def is_local_clean(local_dir: Path) -> bool:
    return _default.is_local_clean(local_dir)


def evictable(local_dir: Path) -> bool:
    return _default.evictable(local_dir)


def tombstone_dir_sync(local_dir: Path) -> None:
    if is_s3():
        _default.tombstone_dir(local_dir)


def tombstone_log_sync(user_id: str, log_id: str) -> None:
    if is_s3():
        _default.tombstone_log(user_id, log_id)


def tombstone_user_sync(user_id: str) -> None:
    if is_s3():
        _default.tombstone_user(user_id)


async def gc_once(limit: int = 200) -> int:
    if not is_s3():
        return 0
    return await asyncio.to_thread(_default.gc_once, limit)
