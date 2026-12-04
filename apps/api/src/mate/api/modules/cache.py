"""Per-(user_id, log_id, module_id) result cache (§5.5).

Stores under ``data/users/{user_id}/module_results/{log_id}/{module_id}/{key}.{ext}``.
We serialise dicts/lists/scalars to JSON; pandas DataFrames to Parquet; bytes
verbatim. Module authors decide what to cache; the SDK only mediates the
filesystem layout.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
import json
import shutil
import weakref
from collections.abc import AsyncGenerator, Awaitable, Generator
from pathlib import Path
from typing import Any

from mate.api.config import get_settings
from mate.api.jobs import admission
from mate.api.path_segments import safe_segment
from mate.api.storage import eviction
from mate.api.storage import sync as storage_sync
from mate.api.storage.config import is_s3

_EXTS = ("json", "parquet", "bin")


async def to_completion[T](aw: Awaitable[T]) -> T:
    """Await ``aw`` even through a cancel of the caller (a client disconnect, a
    lost lock); the cancel is re-raised once it finished."""
    task = asyncio.ensure_future(aw)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.done():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return result


def _is_variant(rel: str) -> bool:
    return rel.startswith("_v_")


def _is_reserved(rel: str) -> bool:
    """A platform ``__*`` entry at the namespace root (kept by ``clear(keep_reserved)``)."""
    return "/" not in rel and rel.startswith("__")


class ResultCache:
    def __init__(
        self,
        log_id: str,
        module_id: str,
        user_id: str,
        root: Path | None = None,
        variant: str | None = None,
    ) -> None:
        base = root or get_settings().module_results_dir_for(user_id)
        self.log_id = log_id
        self.module_id = module_id
        self.dir = base / safe_segment(log_id, "log id") / safe_segment(module_id, "module id")
        # ``variant`` isolates an ephemeral dataset view (a dashboard's
        # column/time filter) into its own sub-namespace. Without it a
        # filtered request would collide with - and serve - the unfiltered
        # cache, since the freshness check only watches the (unchanged)
        # parquet mtime. ``None`` keeps the canonical, committed-filter cache
        # at the module root, and ``clear()``'s rmtree still wipes variants.
        if variant:
            self.dir = self.dir / f"_v_{variant}"
        self.dir.mkdir(parents=True, exist_ok=True)
        # S3 mode: the module run this cache was handed to (``module_run_storage``).
        self.run_token: int | None = None

    def _candidate(self, key: str) -> Path:
        if "/" in key or ".." in key:
            raise ValueError(f"Invalid cache key {key!r} - must be a flat name.")
        return self.dir / key

    async def get(self, key: str) -> Any:
        return await asyncio.to_thread(self._get_sync, key)

    @contextlib.contextmanager
    def reading(self) -> Generator[Path]:
        """Read this namespace's files directly: yields ``dir``, current.

        Leases the dir so the S3 cache reaper can't evict it mid-read and, in S3
        mode, brings it up to the published generation first (a cold pod pulls
        the results another pod computed; a warm, current one pays a single row
        lookup). Local mode: just the lease. Blocking - call it off the loop.
        Every platform read of a module's cache files goes through here or
        ``get``/``exists``; ``dir`` alone may be cold in S3 mode.
        """
        with eviction.LeaseDir(self.dir):
            storage_sync.hydrate_dir_sync(self.dir)
            yield self.dir

    def _get_sync(self, key: str) -> Any:
        with self.reading():
            for ext in ("json", "parquet", "bin"):
                path = self._candidate(f"{key}.{ext}")
                if not path.exists():
                    continue
                if ext == "json":
                    return json.loads(path.read_text())
                if ext == "parquet":
                    import pandas as pd

                    return pd.read_parquet(path)
                if ext == "bin":
                    return path.read_bytes()
        return None

    async def set(self, key: str, value: Any) -> None:
        await asyncio.to_thread(self._set_and_persist, key, value)

    def _names(self, key: str) -> list[str]:
        return [self._candidate(f"{key}.{ext}").name for ext in _EXTS]

    def _set_and_persist(self, key: str, value: Any) -> None:
        # One lease spans write + upload so the reaper can't reclaim the dir
        # between the local write and its S3 persist. S3 mode: a merge persist
        # publishes this key without touching other keys, so concurrent writers of
        # one dir on several pods all land; a failed persist rolls the local write
        # back. Inside a module run it also publishes the files the run wrote into
        # the dir directly (PROTOCOL.md §7) - never another run's.
        with eviction.LeaseDir(self.dir), storage_sync.local_write(self.dir, self._names(key)):
            name = self._set_sync(key, value)
            token = self.run_token  # read once: the run may end meanwhile
            if token is not None and storage_sync.publish_run_sync(token, [name]):
                return
            # Outside a run: files no write in flight covers (leftovers of a run
            # whose publish failed). ``_v_*`` filter variants are keys of their own.
            direct = [r for r in storage_sync.unpublished_sync(self.dir) if not _is_variant(r)]
            storage_sync.persist_dir_sync(self.dir, mode="merge", changed=[name, *direct])

    def _set_sync(self, key: str, value: Any) -> str:
        """Write ``value`` locally; returns the file name it went to."""
        # Pick the encoding by type.
        try:
            import pandas as pd
        except ModuleNotFoundError:  # pragma: no cover - pandas is a platform dep
            pd = None  # type: ignore[assignment]

        if pd is not None and hasattr(pd, "DataFrame") and isinstance(value, pd.DataFrame):
            path = self._candidate(f"{key}.parquet")
            value.to_parquet(path, engine="pyarrow", compression="zstd", index=False)
            return path.name
        if isinstance(value, (bytes, bytearray)):
            path = self._candidate(f"{key}.bin")
            path.write_bytes(bytes(value))
            return path.name
        path = self._candidate(f"{key}.json")
        path.write_text(json.dumps(value, default=str))
        return path.name

    async def exists(self, key: str) -> bool:
        """Whether ``key`` holds a result - on any pod: in S3 mode this hydrates
        like ``get``, so a cold pod sees what another pod published."""
        if not is_s3():
            return self._exists_local(key)
        return await asyncio.to_thread(self._exists_sync, key)

    def _exists_sync(self, key: str) -> bool:
        with self.reading():
            return self._exists_local(key)

    def _exists_local(self, key: str) -> bool:
        return any(self._candidate(f"{key}.{ext}").exists() for ext in _EXTS)

    async def delete(self, key: str) -> None:
        for ext in _EXTS:
            path = self._candidate(f"{key}.{ext}")
            if path.exists():
                path.unlink()
        # S3 mode: drop the key from the published dir too (no-op locally), so
        # another pod's (or this pod's next) hydrate does not bring it back.
        if is_s3():
            await asyncio.to_thread(
                lambda: storage_sync.persist_dir_sync(
                    self.dir, mode="merge", deleted=self._names(key)
                )
            )

    def clear(self, *, keep_reserved: bool = False) -> None:
        """Drop every cached result in this namespace, filter variants included.

        ``keep_reserved`` leaves the platform's own ``__*`` entries in place - the
        stored AI guidance (``__ai_guidance``) shares this directory but is not a
        module result, and it re-validates itself against a hash of the module's
        output, so a recompute never needs to throw it away.
        """
        if self.dir.exists():
            if keep_reserved:
                for path in list(self.dir.iterdir()):
                    if path.is_file() and path.name.startswith("__"):
                        continue
                    if path.name.startswith(".mate-"):
                        continue  # S3 mode's generation stamp: not a result
                    if path.is_dir():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
            else:
                shutil.rmtree(self.dir)
                self.dir.mkdir(parents=True, exist_ok=True)
        # Drop the published outputs too (S3 mode; no-op locally), in merge mode:
        # every file of the current generation goes except the kept ``__*`` ones,
        # and every filter variant key below is emptied. Keys stay writable, so
        # the recompute that follows can set again.
        storage_sync.clear_dir_sync(self.dir, keep=_is_reserved if keep_reserved else None)


def _log_root_of(ctx: object) -> Path | None:
    """The log dir a module run reads through ``ctx.event_log`` / ``ctx.object_log``
    (None for a context without a readable log, e.g. AI guidance)."""
    for name in ("event_log", "object_log"):
        access = getattr(ctx, name, None)
        # Looked up on the class: the AI context's restricted stand-in raises on
        # any other attribute access (``__getattr__``).
        if isinstance(inspect.getattr_static(access, "log_root", None), property):
            root = access.log_root  # type: ignore[union-attr]
            if isinstance(root, Path):
                return root
    return None


def _end_runs(runs: list[tuple[int, Path | None]], ok: bool) -> None:
    error: BaseException | None = None
    for token, lease in runs:
        try:
            if lease is None:
                storage_sync.end_run_sync(token, publish=ok)
            else:
                with eviction.LeaseDir(lease):
                    storage_sync.end_run_sync(token, publish=ok)
        except Exception as exc:
            error = error or exc
    if error is not None:
        raise error


def _module_ids() -> frozenset[str]:
    from mate.api.modules.loader import loaded_module_ids  # the loader imports this module

    return loaded_module_ids()


_Scope = tuple[str, ...]
# The run scopes the current call chain holds (re-entry from inside a run: no-op).
_held: contextvars.ContextVar[frozenset[_Scope]] = contextvars.ContextVar(
    "mate_module_run_scopes", default=frozenset()
)


_read_only: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mate_module_read_only", default=False
)


@contextlib.contextmanager
def read_only_module_call() -> Generator[None]:
    """Run module code that only reads its results (``guidance_payload`` for the
    AI paths) outside the per-scope serialisation of ``module_run_storage``: it
    never waits behind a running precompute of the module, and it is not a run
    (nothing it might write directly is published by it)."""
    reset = _read_only.set(True)
    try:
        yield
    finally:
        _read_only.reset(reset)


class _ScopeLocks:
    """One asyncio lock per run scope (per event loop), dropped when unused."""

    def __init__(self) -> None:
        self.locks: dict[_Scope, tuple[asyncio.Lock, int]] = {}

    @contextlib.asynccontextmanager
    async def hold(self, scope: _Scope) -> AsyncGenerator[None]:
        lock, users = self.locks.get(scope, (asyncio.Lock(), 0))
        self.locks[scope] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self.locks[scope]
            if users == 1:
                del self.locks[scope]
            else:
                self.locks[scope] = (lock, users - 1)


_scope_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _ScopeLocks] = (
    weakref.WeakKeyDictionary()
)


def _locks() -> _ScopeLocks:
    loop = asyncio.get_running_loop()
    locks = _scope_locks.get(loop)
    if locks is None:
        locks = _scope_locks[loop] = _ScopeLocks()
    return locks


def _scope_lock(scope: _Scope) -> contextlib.AbstractAsyncContextManager[None]:
    return _locks().hold(scope)


@contextlib.asynccontextmanager
async def module_run_storage(ctx: object) -> AsyncGenerator[None]:
    """Hold what a module call may write directly as writes in flight (S3 mode).

    Every path that runs module code that may write (in-process handlers and the
    job worker via the loader, the subprocess / JVM bridge) runs inside this. A
    module may write files into ``ctx.cache.dir`` and into its own sidecar subdirs
    of its log dir (``{module_id}`` / ``{module_id}_*`` next to ``events_path``,
    e.g. conformance's reference models; PROTOCOL.md §7).

    Calls of one module on one scope (its cache dir; its log's sidecars) run one
    at a time on this pod: a call waits here until the one before it ended, so
    what changed in the scope during the call is its own work. While it runs a
    hydrate on this pod keeps those files; ``cache.set`` publishes the call's
    direct writes into the cache dir with its key; when the call succeeds the rest
    is published (sidecars as keys of their own) before it returns. A failed call
    publishes nothing. Re-entry from inside the call (same call chain) holds
    nothing more. No-op in local mode.
    """
    cache = getattr(ctx, "cache", None)
    if isinstance(cache, ResultCache) and cache.run_token is not None:
        yield  # already held by an outer call of this run (loader + bridge shim)
        return
    module_id = getattr(ctx, "module_id", None)
    log_root = _log_root_of(ctx) if isinstance(module_id, str) else None
    if not is_s3() or _read_only.get():
        yield
        return
    held = _held.get()
    scopes: dict[_Scope, Path] = {}
    if isinstance(cache, ResultCache):
        scopes[("dir", str(cache.dir.resolve()))] = cache.dir
    if log_root is not None and isinstance(module_id, str):
        scopes[("sidecars", str(log_root.resolve()), module_id)] = log_root
    todo = {k: d for k, d in scopes.items() if k not in held}
    if not todo:
        yield
        return
    log_id = cache.log_id if isinstance(cache, ResultCache) else None
    if log_id is None and log_root is not None:
        log_id = log_root.name  # a log's root dir is named after its id
    key = admission.key_of(module_id, log_id)
    # A claimed job's own call never waits here: it would hold a worker slot (and
    # its execution timeout) while it waits. Its scope got busy after the claim, so
    # it gives the claim back (`JobRuntime._requeue_scope_busy`). All or nothing:
    # nothing is taken when any scope is held or awaited. A nested call (scopes
    # already held further up the chain) waits as before.
    if not held and admission.in_job_task() and any(s in _locks().locks for s in todo):
        raise admission.ScopeBusyError(key)

    def begin() -> list[tuple[int, Path | None]]:
        runs: list[tuple[int, Path | None]] = []
        try:
            for scope, d in sorted(todo.items()):
                if scope[0] == "dir":
                    token = storage_sync.begin_run_sync(d, skip=_is_variant)
                    lease: Path | None = d
                else:
                    token = storage_sync.begin_run_sync(
                        d, sidecars_of=scope[2], module_ids=_module_ids()
                    )
                    lease = None
                if token is not None:
                    runs.append((token, lease))
        except BaseException:
            _end_runs(runs, False)
            raise
        return runs

    async with contextlib.AsyncExitStack() as stack:
        # Waiters count too: the claim skips a job of this pair while any call of
        # it holds or awaits the scope here, and its release wakes the claim slots.
        stack.enter_context(admission.holding(key))
        for scope in sorted(todo):  # one global order: no lock-order deadlock
            await stack.enter_async_context(_scope_lock(scope))
        # Registration is not cancellable half-way: a cancel while it runs waits
        # for it and ends what it registered (else the scope stays a write in
        # flight forever).
        registering = asyncio.ensure_future(asyncio.to_thread(begin))
        try:
            runs = await to_completion(registering)
        except asyncio.CancelledError:
            if registering.done() and not registering.cancelled() and not registering.exception():
                with contextlib.suppress(Exception):
                    await to_completion(asyncio.to_thread(_end_runs, registering.result(), False))
            raise
        dir_run = next((token for token, lease in runs if lease is not None), None)
        run_cache = cache if isinstance(cache, ResultCache) and dir_run is not None else None
        if run_cache is not None:
            run_cache.run_token = dir_run
        reset = _held.set(held | todo.keys())
        ok = False
        try:
            yield
            ok = True
        finally:
            _held.reset(reset)
            if run_cache is not None:
                run_cache.run_token = None
            await to_completion(asyncio.to_thread(_end_runs, runs, ok))
