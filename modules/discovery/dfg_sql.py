"""The directly-follows graph of the whole log, counted by DuckDB.

The first thing everybody sees, so it must not wait for a process to start and pm4py to
load. The numbers are those of ``pm4py.discover_dfg`` with the same order of events
(``tests/test_dfg_sql.py`` compares the two)."""

from __future__ import annotations

import math
from typing import Any

from .serializers import serialize_dfg

# Events with the same timestamp keep the order of the log, hence the row number.
_NUMBERED = """
WITH numbered AS (
    SELECT case_id, activity, timestamp, {started} AS started, row_number() OVER () AS rn
    FROM events
)
"""

# How often one activity follows another. pm4py orders a case by start, then by end.
_FREQUENCIES = (
    _NUMBERED
    + """
, steps AS (
    SELECT activity, lead(activity) OVER (
        PARTITION BY case_id ORDER BY started, timestamp, rn
    ) AS next_activity
    FROM numbered
    WHERE case_id IS NOT NULL
)
SELECT activity, next_activity, COUNT(*)
FROM steps
WHERE activity IS NOT NULL AND next_activity IS NOT NULL
GROUP BY ALL
ORDER BY activity, next_activity
"""
)

# Time between the two, in whole microseconds: such sums are exact and the same every time.
_DURATIONS = (
    _NUMBERED
    + """
, steps AS (
    SELECT activity,
           lead(activity) OVER in_case AS next_activity,
           epoch_us(lead(timestamp) OVER in_case) - epoch_us(timestamp) AS us
    FROM numbered
    WHERE case_id IS NOT NULL
    WINDOW in_case AS (PARTITION BY case_id ORDER BY timestamp, rn)
)
SELECT activity, next_activity, SUM(us), COUNT(us)
FROM steps
WHERE activity IS NOT NULL AND next_activity IS NOT NULL AND us IS NOT NULL
GROUP BY ALL
"""
)

# Where in its case an activity stands, summed per case length (0 = first event).
_POSITIONS = (
    _NUMBERED
    + """
, placed AS (
    SELECT activity,
           row_number() OVER (PARTITION BY case_id ORDER BY timestamp, rn) - 1 AS idx,
           COUNT(*) OVER (PARTITION BY case_id) AS case_length
    FROM numbered
    WHERE case_id IS NOT NULL
)
SELECT activity, case_length, SUM(idx), COUNT(*)
FROM placed
WHERE activity IS NOT NULL
GROUP BY ALL
"""
)

# First and last activity of every case in the order of the log, like pm4py. They come in
# the order in which the log first shows their cases.
_ENDS = (
    _NUMBERED
    + """
, ends AS (
    SELECT MIN(rn) AS rn,
           arg_min(activity, rn) FILTER (activity IS NOT NULL) AS first_activity,
           arg_max(activity, rn) FILTER (activity IS NOT NULL) AS last_activity
    FROM numbered
    WHERE case_id IS NOT NULL
    GROUP BY case_id
)
SELECT 'start', first_activity, COUNT(*), MIN(rn) AS seen FROM ends
WHERE first_activity IS NOT NULL GROUP BY first_activity
UNION ALL
SELECT 'end', last_activity, COUNT(*), MIN(rn) AS seen FROM ends
WHERE last_activity IS NOT NULL GROUP BY last_activity
ORDER BY seen
"""
)


async def compute_dfg(log: Any) -> dict[str, Any]:
    """The ``GET /dfg`` answer for an open ``ctx.event_log``."""
    has_start = await log.duckdb_fetch(
        "SELECT 1 FROM (DESCRIBE events) WHERE column_name = 'start_timestamp'"
    )
    started = "start_timestamp" if has_start else "timestamp"

    async def fetch(sql: str) -> list[tuple[Any, ...]]:
        return await log.duckdb_fetch(sql.format(started=started))

    dfg = {(str(a), str(b)): int(n) for a, b, n in await fetch(_FREQUENCIES)}
    durations = {
        (str(a), str(b)): int(total) / int(n) / 1e6 for a, b, total, n in await fetch(_DURATIONS)
    }
    shares: dict[str, list[float]] = {}
    events: dict[str, int] = {}
    for activity, length, total, n in await fetch(_POSITIONS):
        # A case of one event has no before and after: its position counts as 0.
        share = int(total) / (length - 1) if length > 1 else 0.0
        shares.setdefault(str(activity), []).append(share)
        events[str(activity)] = events.get(str(activity), 0) + int(n)
    positions = {a: math.fsum(parts) / events[a] for a, parts in shares.items()}

    ends: dict[str, dict[str, int]] = {"start": {}, "end": {}}
    for kind, activity, n, _seen in await fetch(_ENDS):
        ends[kind][str(activity)] = int(n)
    return serialize_dfg(
        dfg,
        ends["start"],
        ends["end"],
        durations=durations,
        mean_positions=positions,
        events=events,
    )
