"""Per-(user_id, log_id, module_id) result cache (§5.5).

Stores under ``data/users/{user_id}/module_results/{log_id}/{module_id}/{key}.{ext}``.
We serialise dicts/lists/scalars to JSON; pandas DataFrames to Parquet; bytes
verbatim. Module authors decide what to cache; the SDK only mediates the
filesystem layout.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import shutil
from collections.abc import AsyncGenerator, Awaitable
from pathlib import Path
from typing import Any

from mate.api.config import get_settings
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

    def _get_sync(self, key: str) -> Any:
        # Lease the dir so the S3 cache reaper can't evict it mid-read; in S3
        # mode pull this module's outputs down if the cache is cold (once per dir
        # per process). No-op in local mode / warm cache.
        with eviction.LeaseDir(self.dir):
            storage_sync.hydrate_dir_sync(self.dir)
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
        return any(self._candidate(f"{key}.{ext}").exists() for ext in ("json", "parquet", "bin"))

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


@contextlib.asynccontextmanager
async def module_run_storage(ctx: object) -> AsyncGenerator[None]:
    """Hold what a module run may write directly as writes in flight (S3 mode).

    Every path that runs module code with a context (in-process handlers via the
    loader, the subprocess / JVM bridge and the job worker, ``guidance_payload``
    calls) runs inside this. A module may write files into ``ctx.cache.dir`` and
    into its own sidecar subdirs of its log dir (``{module_id}`` / ``{module_id}_*``
    next to ``events_path``, e.g. conformance's reference models; PROTOCOL.md §7).
    While the run lasts a hydrate on this pod keeps them; ``cache.set`` publishes
    the run's direct writes into the cache dir with its key; when the run succeeds
    the rest is published (sidecars as keys of their own). A run publishes only
    files of its scope that changed while it ran, never one another open run of
    the same scope changed too (the last of them publishes it). A failed run
    publishes nothing of its own and leaves its files. No-op in local mode.
    """
    cache = getattr(ctx, "cache", None)
    if isinstance(cache, ResultCache) and cache.run_token is not None:
        yield  # already held by an outer call of this run (loader + bridge shim)
        return
    module_id = getattr(ctx, "module_id", None)
    log_root = _log_root_of(ctx) if isinstance(module_id, str) else None
    if not is_s3() or (not isinstance(cache, ResultCache) and log_root is None):
        yield
        return

    def begin() -> list[tuple[int, Path | None]]:
        runs: list[tuple[int, Path | None]] = []
        try:
            if isinstance(cache, ResultCache):
                token = storage_sync.begin_run_sync(cache.dir, skip=_is_variant)
                if token is not None:
                    runs.append((token, cache.dir))
            if log_root is not None:
                token = storage_sync.begin_run_sync(
                    log_root, sidecars_of=module_id, module_ids=_module_ids()
                )
                if token is not None:
                    runs.append((token, None))
        except BaseException:
            _end_runs(runs, False)
            raise
        return runs

    # Registration is not cancellable half-way: a cancel while it runs waits for it
    # and ends what it registered (else the scope stays a write in flight forever).
    registering = asyncio.ensure_future(asyncio.to_thread(begin))
    try:
        runs = await to_completion(registering)
    except asyncio.CancelledError:
        if registering.done() and not registering.cancelled() and not registering.exception():
            with contextlib.suppress(Exception):
                await to_completion(asyncio.to_thread(_end_runs, registering.result(), False))
        raise
    if isinstance(cache, ResultCache) and runs and runs[0][1] is not None:
        cache.run_token = runs[0][0]
    ok = False
    try:
        yield
        ok = True
    finally:
        if isinstance(cache, ResultCache):
            cache.run_token = None
        await to_completion(asyncio.to_thread(_end_runs, runs, ok))
