"""One registry for advisory-lock namespaces and NOTIFY channels (01-foundation §4.3).

Every ``pg_advisory_[xact_]lock`` call takes ``(LockNs.X, hashtext(:key))`` or
``(LockNs.X, 0)`` for a fixed-key namespace. The key is hashed in SQL, never in
Python, so Python, psycopg worker threads and node agree on it. A new namespace
or channel is added here in the change that first uses it; values are never
reused.
"""

from __future__ import annotations

from enum import IntEnum


class LockNs(IntEnum):
    """First argument (int4) of ``pg_advisory_[xact_]lock(int4, int4)``."""

    MIGRATIONS = 0x4D01  # key 0 (alembic/env.py)
    TEST_TEMPLATE = 0x4D7F  # key 0, test harness only (tests/pg/_db.py)


def lock_args(ns: LockNs, key: str | None) -> tuple[str, dict[str, object]]:
    """SQL argument list and params for ``pg_advisory_*lock``.

    ``('(:lock_ns, hashtext(:lock_key))', {...})``, or ``('(:lock_ns, 0)', {...})``
    when ``key`` is None (the fixed-key namespaces).
    """
    if key is None:
        return "(:lock_ns, 0)", {"lock_ns": int(ns)}
    return "(:lock_ns, hashtext(:lock_key))", {"lock_ns": int(ns), "lock_key": key}
