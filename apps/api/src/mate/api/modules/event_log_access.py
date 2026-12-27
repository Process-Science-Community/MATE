"""EventLogAccess - lazy view of an imported log's Parquet (§5.5).

Also hosts the read-only helpers behind the Events tab: `column_specs()`
infers column types from a small parquet sample and `data_quality()`
returns null/distinct counts via DuckDB. Both run on `to_thread` so they
don't block the event loop on large logs.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import os
import shutil
import tempfile
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TypeVar

import duckdb

from mate.api.config import get_settings
from mate.api.duckdb.pool import apply_resource_limits
from mate.api.ingest.storage import log_paths
from mate.api.jobs.slots import ComputeTicket, query_slots
from mate.api.modules.event_filters import quote_ident as _quote_ident
from mate.api.modules.event_filters import render_filter_sql
from mate.api.schemas.event_log_data import (
    ColumnQuality,
    ColumnRole,
    ColumnSpec,
    ColumnType,
    DataQuality,
)
from mate.api.storage import eviction
from mate.api.storage import sync as storage_sync

T = TypeVar("T")

# How often `EventLogAccess.__aexit__` re-interrupts a query still running on
# a worker thread while it waits to close the connection.
_INTERRUPT_EVERY_S = 0.05

CANONICAL_ROLES: dict[str, ColumnRole] = {
    "case_id": "case_id",
    "activity": "activity",
    "timestamp": "timestamp",
    "end_timestamp": "end_timestamp",
    "resource": "resource",
    "cost": "cost",
    "role": "role",
    "lifecycle": "lifecycle",
}
REQUIRED_COLUMNS: frozenset[str] = frozenset({"case_id", "activity", "timestamp"})
ENUM_DETECT_THRESHOLD = 25  # cardinality below which a string column is treated as enum

# Shared, mtime-guarded read cache (§5.5/§8.3). Many dashboard widgets on one log
# each call `pandas()`/`polars()`, re-reading the same Parquet. We cache the
# *immutable* Arrow table per `(path, mtime, columns)` and serve fresh frames from it,
# so N widgets collapse to one disk read + decode without any mutation-sharing risk.
# Bounded by `event_log_cache_entries` (0 disables) and by the bytes of all entries:
# what sits here is missing in the API process for everything else.
_READ_CACHE: collections.OrderedDict[tuple[str, float, tuple[str, ...] | None], Any] = (
    collections.OrderedDict()
)
_READ_CACHE_LOCK = threading.Lock()
_READ_CACHE_MAX_BYTES = 512 * 1024 * 1024

# Up to here a log counts as small and its reads use the light lane (`jobs/slots.py`):
# about 100,000 events with ten columns.
_SMALL_LOG_CELLS = 1_000_000
_SMALL_LOG_BYTES = 32 * 1024 * 1024


def _read_arrow_cached(path: Path, columns: tuple[str, ...] | None = None) -> Any:
    """Read `path` to an Arrow table, caching it by `(path, mtime, columns)`. Only
    unfiltered reads go through here; filtered views vary per request."""
    import pyarrow.parquet as pq

    if columns is not None:
        present = set(pq.read_schema(path).names)
        columns = tuple(name for name in columns if name in present)
    wanted = None if columns is None else list(columns)
    max_entries = get_settings().event_log_cache_entries
    if max_entries <= 0:
        return pq.read_table(path, columns=wanted)
    try:
        key = (str(path), os.path.getmtime(path), columns)
    except OSError:
        return pq.read_table(path, columns=wanted)
    with _READ_CACHE_LOCK:
        hit = _READ_CACHE.get(key)
        if hit is not None:
            _READ_CACHE.move_to_end(key)
            return hit
    table = pq.read_table(path, columns=wanted)
    if table.nbytes <= _READ_CACHE_MAX_BYTES:
        with _READ_CACHE_LOCK:
            # An older state of the same file is never asked for again.
            for old in [k for k in _READ_CACHE if k[0] == key[0] and k[1] != key[1]]:
                del _READ_CACHE[old]
            _READ_CACHE[key] = table
            _READ_CACHE.move_to_end(key)
            while len(_READ_CACHE) > max_entries or (
                sum(t.nbytes for t in _READ_CACHE.values()) > _READ_CACHE_MAX_BYTES
            ):
                _READ_CACHE.popitem(last=False)
    return table


def is_small_log(*paths: Path) -> bool:
    """Whether reading these Parquet files whole costs little (their footers tell)."""
    import pyarrow.parquet as pq

    cells = size = 0
    for path in paths:
        meta = pq.read_metadata(path)
        cells += meta.num_rows * meta.num_columns
        size += path.stat().st_size
    return cells <= _SMALL_LOG_CELLS and size <= _SMALL_LOG_BYTES


# Column-spec inference cache. `column_specs()` is on the hot path of every
# Events-tab request (list/patch/filter-values/time-bounds/data-quality) and
# used to re-read the *whole* Parquet file just to sample 2000 rows. The base
# (override-free) specs only change when the file changes, so they are cached
# by `(path, mtime_ns, size)`; per-request override labels/order are applied
# to copies. Rewrites go through tmp+os.replace, which changes the key.
_SPEC_CACHE: collections.OrderedDict[tuple[str, int, int], list[ColumnSpec]] = (
    collections.OrderedDict()
)
_SPEC_CACHE_LOCK = threading.Lock()
_SPEC_CACHE_MAX = 64
_SPEC_SAMPLE_ROWS = 2000


def file_identity(path: Path) -> tuple[str, int, int] | None:
    """Stable identity of a Parquet file for mtime-guarded caches (None if unstat-able)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (str(path), st.st_mtime_ns, st.st_size)


def _read_head_pandas(path: Path, n: int) -> Any:
    """First `n` rows of a Parquet file as pandas, without decoding the full file."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    pf = pq.ParquetFile(path)
    batches = []
    got = 0
    for batch in pf.iter_batches(batch_size=min(n, 2048)):
        batches.append(batch)
        got += batch.num_rows
        if got >= n:
            break
    if batches:
        table = pa.Table.from_batches(batches, schema=pf.schema_arrow).slice(0, n)
    else:
        table = pf.schema_arrow.empty_table()
    return table.to_pandas()


def _infer_base_specs(path: Path) -> list[ColumnSpec]:
    """Inference behind `column_specs()` (no overrides applied), cached per file."""
    key = file_identity(path)
    if key is not None:
        with _SPEC_CACHE_LOCK:
            hit = _SPEC_CACHE.get(key)
            if hit is not None:
                _SPEC_CACHE.move_to_end(key)
                return hit

    head = _read_head_pandas(path, _SPEC_SAMPLE_ROWS)
    specs: list[ColumnSpec] = []
    for col in head.columns:
        series = head[col]
        role: ColumnRole = CANONICAL_ROLES.get(col, "custom")
        col_type = _infer_column_type(series)
        enum_values: list[str] | None = None
        if col_type == "string":
            distinct = series.dropna().astype(str).unique().tolist()
            if 0 < len(distinct) <= ENUM_DETECT_THRESHOLD:
                # Lifecycle is the only column we treat as a closed
                # vocabulary. For other low-cardinality strings we
                # still surface the common values for UX suggestions
                # but accept arbitrary input.
                enum_values = sorted(distinct)
                if role == "lifecycle":
                    col_type = "enum"
        specs.append(
            ColumnSpec(
                name=col,
                label=_label_for(col, None),
                role=role,
                type=col_type,
                nullable=True,
                required=col in REQUIRED_COLUMNS,
                enum_values=enum_values,
            )
        )

    if key is not None:
        with _SPEC_CACHE_LOCK:
            _SPEC_CACHE[key] = specs
            _SPEC_CACHE.move_to_end(key)
            while len(_SPEC_CACHE) > _SPEC_CACHE_MAX:
                _SPEC_CACHE.popitem(last=False)
    return specs


class LogDataMissingError(FileNotFoundError):
    """The log has no data to read: it is not the caller's, or was never imported."""


class EventLogAccess:
    """Async-context-manager view of a single log.

    Construction is cheap; readers (``pandas()`` / ``polars()`` / ``pm4py()`` /
    ``duckdb_fetch``) materialise on demand and cache nothing - keeping memory
    usage explicit. polars/pm4py are best-effort: if the module didn't
    inherit them, the call raises a clear error.
    """

    def __init__(
        self,
        log_id: str,
        user_id: str,
        active_filter: list[dict[str, Any]] | None = None,
        *,
        ticket: ComputeTicket | None = None,
    ) -> None:
        self.log_id = log_id
        self.user_id = user_id
        # An HTTP handler's claim on the compute slots, taken on the first read of the
        # whole log. A job has none: the worker pool bounds it.
        self._ticket = ticket
        # The applied Events-tab filter (``EventLog.active_filter``). When set,
        # every read - the DuckDB ``events`` view and the pandas/polars/pm4py
        # frames - is transparently restricted to the matching rows, so modules
        # and analytics see exactly the dataset the user committed. The events
        # *editor* and cell-edit paths construct with ``None`` to stay on the
        # raw rows.
        self._active_filter = active_filter or None
        self._paths = log_paths(log_id, user_id)
        self._conn: duckdb.DuckDBPyConnection | None = None
        # Every use of `_conn` runs on a worker thread; this lock serialises them
        # with the close in `__aexit__`. DuckDB must not close a connection while
        # another thread executes on it: a job cancelled mid-query used to close
        # it from the event loop and leave the worker thread blocked forever.
        self._conn_lock = threading.Lock()
        self._closed = False
        # Open `async with` scopes. One instance is entered repeatedly and even
        # concurrently: the subprocess/JVM bridge (`ctx_rpc`) wraps every
        # `ctx.event_log` RPC of a job in its own scope on the job's single
        # instance. Only the last exit closes; a new first enter reopens.
        self._depth = 0
        # Pins the log dir against the S3 cache reaper for the read's lifetime.
        self._lease: str | None = None

    async def __aenter__(self) -> EventLogAccess:
        self._depth += 1
        if self._depth > 1:
            return self
        try:
            await self._open()
        except BaseException:
            self._depth -= 1
            raise
        return self

    async def _open(self) -> None:
        # The previous scope's close is complete (it held the lock), so no
        # statement of it is still running: the read may serve again.
        self._closed = False
        # Lease before hydrate so the reaper can't evict the tree out from under
        # the read (or mid-download). Released in __aexit__ / on the error path.
        self._lease = await eviction.acquire_lease_async(self._paths.root)
        try:
            # In S3 mode, pull the log dir from the bucket if the local cache is
            # cold (fresh VM / evicted). No-op in local mode and on a warm cache.
            await storage_sync.hydrate_log(self.user_id, self.log_id)
            if not self._paths.events.exists():
                raise LogDataMissingError(
                    f"Event log {self.log_id} has no events.parquet - import not finished?"
                )
        except BaseException:
            # Lease was just acquired above; release it on any entry failure so a
            # __aexit__ that never runs can't strand it.
            eviction.release_lease(self._lease)
            self._lease = None
            raise

    async def __aexit__(self, *exc: object) -> None:
        self._depth -= 1
        if self._depth > 0:
            return
        try:
            # A worker thread may still be querying (a cancelled job). Close under
            # the lock once it lets go, and interrupt it (thread-safe) until then:
            # `interrupt()` only stops a statement that is already running, so a
            # single call can land between two statements and miss the long one.
            # The close task is not cancelled with us: a second cancel must not
            # leave the connection open.
            close = asyncio.ensure_future(asyncio.to_thread(self._close_conn))
            while not close.done():
                conn = self._conn
                if conn is not None:
                    with contextlib.suppress(Exception):
                        conn.interrupt()
                await asyncio.wait([close], timeout=_INTERRUPT_EVERY_S)
            await close
        finally:
            if self._lease is not None:
                eviction.release_lease(self._lease)
                self._lease = None

    def _close_conn(self) -> None:
        with self._conn_lock:
            self._closed = True
            if self._conn is not None:
                with contextlib.suppress(Exception):
                    self._conn.close()
                self._conn = None

    def _with_conn(self, fn: Callable[[duckdb.DuckDBPyConnection], T]) -> T:
        """Run ``fn`` on this read's connection (worker thread only)."""
        with self._conn_lock:
            if self._closed:
                raise RuntimeError(f"Event log {self.log_id} read is closed")
            self._ensure_conn()
            assert self._conn is not None
            return fn(self._conn)

    @property
    def events_path(self) -> Path:
        return self._paths.events

    @property
    def cases_path(self) -> Path:
        return self._paths.cases

    @property
    def active_filter(self) -> list[dict[str, Any]] | None:
        """The applied Events-tab filter (or None). Exposed alongside
        `materialize_parquet` so offloaded compute can reason about the view (§8.3)."""
        return self._active_filter

    async def _admit(self) -> None:
        """Before a read of the whole log: wait for a place, if this is an HTTP read."""
        if self._ticket is not None:
            small = await asyncio.to_thread(is_small_log, self._paths.events)
            await self._ticket.admit(heavy=not small)

    async def _query(self, fn: Callable[[duckdb.DuckDBPyConnection], T]) -> T:
        """Run ``fn`` on this read's connection, one of a bounded number of statements."""
        reader = self._ticket.user_id if self._ticket is not None else self.user_id
        async with query_slots().slot(reader):
            return await asyncio.to_thread(self._with_conn, fn)

    @staticmethod
    def _select(conn: duckdb.DuckDBPyConnection, columns: tuple[str, ...] | None) -> Any:
        if columns is None:
            return conn.execute("SELECT * FROM events")
        present = {d[0] for d in conn.execute("SELECT * FROM events LIMIT 0").description}
        names = ", ".join(_quote_ident(name) for name in columns if name in present)
        return conn.execute(f"SELECT {names} FROM events")

    async def pandas(self, columns: Sequence[str] | None = None) -> Any:
        """The log as a DataFrame. ``columns`` reads only those (names the log does not
        have are left out), which is what a computation over a big log should do."""
        await self._admit()
        wanted = None if columns is None else tuple(columns)
        if not self._active_filter:
            return await asyncio.to_thread(
                lambda: _read_arrow_cached(self._paths.events, wanted).to_pandas()
            )
        return await self._query(lambda c: self._select(c, wanted).df())

    async def materialize_parquet(self) -> tuple[str, bool]:
        """Hand the *current view* to a `ctx.run_in_process` worker as a Parquet
        path (§8.3). Returns `(path, is_temp)`: the raw events Parquet when no
        filter is applied (zero-copy - the common precompute case), else a temp
        Parquet of the filtered rows that the caller must delete. Lets offloaded
        compute read the exact rows with a plain `pandas.read_parquet` - no event
        loop, no `EventLogAccess`, and no platform import inside the worker.
        """
        if not self._active_filter:
            return str(self._paths.events), False
        fd, tmp = tempfile.mkstemp(prefix="ff_offload_", suffix=".parquet")
        os.close(fd)
        try:
            await self.write_parquet(Path(tmp))
        except BaseException:
            os.unlink(tmp)
            raise
        return tmp, True

    async def write_parquet(self, target: Path) -> None:
        """Write the current view to *target* (for a module that runs in a worker)."""
        if not self._active_filter:
            await self._admit()
            await asyncio.to_thread(shutil.copyfile, self._paths.events, target)
            return
        frame = await self.pandas()
        await asyncio.to_thread(frame.to_parquet, target, index=False)

    async def polars(self) -> Any:
        try:
            import polars as pl
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "polars is not available - declare it in your manifest's "
                "dependencies.python.inherit or .packages."
            ) from exc
        await self._admit()
        if not self._active_filter:
            return await asyncio.to_thread(
                lambda: pl.from_arrow(_read_arrow_cached(self._paths.events))
            )
        return await self._query(lambda c: c.execute("SELECT * FROM events").pl())

    async def pm4py(self) -> Any:
        try:
            import pm4py  # noqa: F401
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "pm4py is not available - declare it in your manifest's "
                "dependencies.python.inherit or .packages."
            ) from exc

        df = await self.pandas()

        def _to_event_log() -> Any:
            import pm4py.utils as pmu

            renamed = df.rename(
                columns={
                    "case_id": "case:concept:name",
                    "activity": "concept:name",
                    "timestamp": "time:timestamp",
                }
            )
            return pmu.format_dataframe(renamed)

        return await asyncio.to_thread(_to_event_log)

    async def duckdb_fetch(self, sql: str, params: list | tuple | None = None) -> list[tuple]:
        return await self._query(lambda c: c.execute(sql, params or []).fetchall())

    async def duckdb_fetch_with_columns(
        self, sql: str, params: list | tuple | None = None
    ) -> tuple[list[str], list[tuple]]:
        """Like `duckdb_fetch` but also returns column names - used by the
        events route to map rows to dicts without a second metadata call.
        """

        def _run(c: duckdb.DuckDBPyConnection) -> tuple[list[str], list[tuple[Any, ...]]]:
            cur = c.execute(sql, params or [])
            cols = [d[0] for d in cur.description] if cur.description else []
            return cols, cur.fetchall()

        return await self._query(_run)

    def _ensure_conn(self) -> None:
        if self._conn is not None:
            return
        self._conn = duckdb.connect(":memory:")
        apply_resource_limits(self._conn)
        # DuckDB rejects parameter binding in CREATE VIEW - interpolate
        # the path. Safe: paths are derived from validated log_ids (UUIDs).
        events_path = str(self._paths.events).replace("'", "''")
        self._conn.execute(
            f"CREATE OR REPLACE VIEW events_src AS SELECT * FROM read_parquet('{events_path}')"
        )
        # `events` is the filter-aware view everything reads. With no applied
        # filter it's a passthrough; otherwise the predicate is baked in with
        # escaped literals (DuckDB can't bind `?` inside a view definition).
        where = ""
        if self._active_filter:
            col_names = {
                d[0] for d in self._conn.execute("SELECT * FROM events_src LIMIT 0").description
            }
            where = render_filter_sql(self._active_filter, col_names)
        self._conn.execute(f"CREATE OR REPLACE VIEW events AS SELECT * FROM events_src{where}")
        if self._paths.cases.exists():
            cases_path = str(self._paths.cases).replace("'", "''")
            self._conn.execute(
                f"CREATE OR REPLACE VIEW cases AS SELECT * FROM read_parquet('{cases_path}')"
            )

    async def column_specs(self, overrides: dict[str, Any] | None = None) -> list[ColumnSpec]:
        """Inspect events.parquet's schema (and a small distinct sample) to
        emit `ColumnSpec`s for every column in the events table. The
        per-column override JSON from `EventLog.column_overrides` can rename
        labels and reorder columns - the editor still treats the canonical
        `name` as authoritative.

        Inference reads only the first `_SPEC_SAMPLE_ROWS` rows and is cached
        per file identity; overrides are applied to copies per call.
        """

        def _inspect() -> list[ColumnSpec]:
            base = _infer_base_specs(self._paths.events)
            specs = [s.model_copy(deep=True) for s in base]
            if overrides:
                for spec in specs:
                    spec.label = _label_for(spec.name, overrides)
                specs = _apply_column_order(specs, overrides)
            return specs

        return await asyncio.to_thread(_inspect)

    async def data_quality(self, specs: list[ColumnSpec] | None = None) -> DataQuality:
        """Per-column null + distinct counts for Settings → Data quality."""
        if specs is None:
            specs = await self.column_specs()

        def _quality(conn: duckdb.DuckDBPyConnection) -> DataQuality:
            (total,) = conn.execute("SELECT COUNT(*) FROM events").fetchone()  # type: ignore[misc]
            cols: list[ColumnQuality] = []
            for spec in specs:
                quoted = _quote_ident(spec.name)
                null_count, distinct_count = conn.execute(  # type: ignore[misc]
                    f"SELECT COUNT_IF({quoted} IS NULL), COUNT(DISTINCT {quoted}) FROM events"
                ).fetchone()
                cols.append(
                    ColumnQuality(
                        column=spec.name,
                        label=spec.label,
                        type=spec.type,
                        role=spec.role,
                        null_count=int(null_count or 0),
                        null_pct=(float(null_count or 0) / float(total)) if total else 0.0,
                        distinct_count=int(distinct_count or 0),
                    )
                )
            return DataQuality(total_events=int(total or 0), columns=cols)

        return await self._query(_quality)


def _infer_column_type(series: Any) -> ColumnType:
    import pandas as pd

    dtype = series.dtype
    if pd.api.types.is_datetime64_any_dtype(dtype):
        return "datetime"
    if pd.api.types.is_bool_dtype(dtype):
        return "boolean"
    if pd.api.types.is_numeric_dtype(dtype):
        return "number"
    if pd.api.types.is_timedelta64_dtype(dtype):
        return "duration"
    return "string"


def _label_for(name: str, overrides: dict[str, Any] | None) -> str:
    if overrides and isinstance(overrides.get("labels"), dict):
        label = overrides["labels"].get(name)
        if isinstance(label, str) and label.strip():
            return label
    return name.replace("_", " ").strip().capitalize()


def _apply_column_order(
    specs: list[ColumnSpec], overrides: dict[str, Any] | None
) -> list[ColumnSpec]:
    if not overrides:
        return specs
    order = overrides.get("order")
    if not isinstance(order, list):
        return specs
    by_name = {s.name: s for s in specs}
    ordered = [by_name.pop(name) for name in order if name in by_name]
    ordered.extend(by_name.values())
    return ordered


# `_quote_ident` is re-exported from event_filters (single source of truth);
# event_log_data still imports it from here.
__all__ = ["EventLogAccess", "_quote_ident"]
