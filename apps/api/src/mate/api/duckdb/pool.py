"""Limits every DuckDB connection of the API works under."""

from __future__ import annotations

import contextlib

import duckdb

from mate.api.config import get_settings


def apply_resource_limits(conn: duckdb.DuckDBPyConnection) -> None:
    """Apply ``DUCKDB_THREADS`` / ``DUCKDB_MEMORY_LIMIT`` to *conn*.

    Every ``duckdb.connect()`` is its own database instance with DuckDB's
    defaults - a thread per core and ~80% of the *host's* RAM - so each
    connection the API opens (the per-request ``EventLogAccess`` behind the
    Events/Variants tabs, OCEL access, module-output transforms) must call this, or
    a handful of concurrent queries on a big log can exhaust the container.
    Queries over the limit spill to ``<DATA_DIR>/duckdb-tmp`` instead (on the
    data volume, not the container's root filesystem).

    Best-effort: a PRAGMA a DuckDB build doesn't know must never break the
    connection.
    """
    settings = get_settings()

    def _try(sql: str) -> None:
        with contextlib.suppress(duckdb.Error):
            conn.execute(sql)

    if settings.duckdb_threads > 0:
        _try(f"PRAGMA threads={int(settings.duckdb_threads)}")
    if settings.duckdb_memory_limit:
        limit = settings.duckdb_memory_limit.replace("'", "''")
        _try(f"PRAGMA memory_limit='{limit}'")
        spill = str(settings.data_dir / "duckdb-tmp").replace("'", "''")
        _try(f"SET temp_directory='{spill}'")
