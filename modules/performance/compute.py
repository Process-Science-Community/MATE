"""Performance computation helpers. DuckDB does the work on the events; Python only sees
one row per activity, per pair of activities or per histogram bucket."""

from __future__ import annotations

import math
from typing import Any

KPI_SQL = """
WITH case_spans AS (
    SELECT
        case_id,
        MIN(timestamp) AS first_ts,
        MAX(timestamp) AS last_ts,
        epoch(MAX(timestamp)) - epoch(MIN(timestamp)) AS duration_s,
        COUNT(*) AS n_events
    FROM events
    GROUP BY case_id
)
SELECT
    COUNT(*) AS cases,
    SUM(n_events) AS events,
    AVG(duration_s) AS avg_cycle_time_s,
    quantile_cont(duration_s, 0.5) AS median_cycle_time_s,
    quantile_cont(duration_s, 0.9) AS p90_cycle_time_s,
    quantile_cont(duration_s, 0.95) AS p95_cycle_time_s,
    MIN(duration_s) AS min_cycle_time_s,
    MAX(duration_s) AS max_cycle_time_s,
    MIN(first_ts) AS earliest,
    MAX(last_ts) AS latest
FROM case_spans;
"""


VARIANTS_SQL = """
WITH numbered AS (
    SELECT case_id, coalesce(activity, '') AS activity, timestamp, row_number() OVER () AS rn
    FROM events
),
trace AS (
    -- Equal times keep the order of the log, or one trace counts as two variants. No
    -- activity name contains the separator.
    SELECT case_id, string_agg(activity, chr(31) ORDER BY timestamp, rn) AS variant
    FROM numbered
    GROUP BY case_id
)
SELECT COUNT(DISTINCT variant) AS variants FROM trace;
"""


PER_ACTIVITY_FREQ_SQL = """
SELECT activity, COUNT(*) AS frequency
FROM events
GROUP BY activity
ORDER BY frequency DESC;
"""


# Every event with the one that follows it in its case. Events with the same timestamp keep
# the order of the log, hence the row number: DuckDB sorts them in any order otherwise.
STEPS_CTE = """
WITH numbered AS (
    SELECT case_id, activity, epoch_us(timestamp) AS us, row_number() OVER () AS rn
    FROM events
),
steps AS (
    SELECT activity,
           lead(activity) OVER in_case AS next_activity,
           lead(us) OVER in_case - us AS us
    FROM numbered
    WHERE case_id IS NOT NULL
    WINDOW in_case AS (PARTITION BY case_id ORDER BY us, rn)
)
"""

# Time to the next event per activity. Sums stay integers (microseconds), so the average
# is exact and the same on every run.
SOJOURN_SQL = f"""{STEPS_CTE}
SELECT activity,
       COUNT(*) AS samples,
       SUM(us) AS total_us,
       quantile_cont(us / 1e6, 0.9) AS p90_s,
       MIN(us) FILTER (us > 0) / 1e6 AS shortest_s,
       MAX(us) / 1e6 AS longest_s
FROM steps
WHERE us >= 0 AND activity IS NOT NULL
GROUP BY activity;
"""

HISTOGRAM_BUCKETS = 24

# The times above zero of every activity, counted in log-spaced buckets between its shortest
# and its longest.
SOJOURN_HISTOGRAM_SQL = f"""{STEPS_CTE},
bounds AS (
    SELECT activity, ln(MIN(us) / 1e6) AS lo, ln(MAX(us) / 1e6) AS hi
    FROM steps
    WHERE us > 0 AND activity IS NOT NULL
    GROUP BY activity
)
SELECT activity,
       CASE WHEN hi = lo THEN 0 ELSE LEAST(
           CAST(trunc((ln(us / 1e6) - lo) / (hi - lo) * {HISTOGRAM_BUCKETS}) AS INTEGER),
           {HISTOGRAM_BUCKETS - 1}
       ) END AS bucket,
       COUNT(*)
FROM steps JOIN bounds USING (activity)
WHERE us > 0
GROUP BY activity, bucket;
"""

START_TIMESTAMP = "start_timestamp"
HAS_START_TIMESTAMP_SQL = f"""
SELECT 1 FROM (DESCRIBE events) WHERE column_name = '{START_TIMESTAMP}';
"""

DFG_EDGES_SQL = f"""{STEPS_CTE}
SELECT activity, next_activity, COUNT(*), SUM(us)
FROM steps
WHERE activity IS NOT NULL AND next_activity IS NOT NULL
GROUP BY activity, next_activity
ORDER BY activity, next_activity;
"""

# First and last activity of every case in the order of the log, counted; the activities
# come in the order in which the log first shows them.
DFG_ENDS_SQL = """
WITH numbered AS (
    SELECT case_id, activity, row_number() OVER () AS rn FROM events
),
ends AS (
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
ORDER BY seen;
"""


CYCLE_HISTOGRAM_SQL = """
WITH case_spans AS (
    SELECT case_id, epoch(MAX(timestamp)) - epoch(MIN(timestamp)) AS duration_s
    FROM events
    GROUP BY case_id
),
range_bounds AS (
    SELECT MIN(duration_s) AS lo, MAX(duration_s) AS hi
    FROM case_spans
)
SELECT
    bucket,
    COUNT(*) AS count,
    MIN(duration_s) AS bucket_min,
    MAX(duration_s) AS bucket_max
FROM (
    SELECT
        duration_s,
        CASE
            WHEN (SELECT hi FROM range_bounds) = (SELECT lo FROM range_bounds)
                THEN 0
            ELSE LEAST(
                -- trunc: a cast to an integer rounds, which shifts every bar by half a width
                CAST(trunc(50 * (duration_s - (SELECT lo FROM range_bounds))
                     / NULLIF((SELECT hi FROM range_bounds) - (SELECT lo FROM range_bounds), 0))
                     AS INTEGER),
                49
            )
        END AS bucket
    FROM case_spans
)
GROUP BY bucket
ORDER BY bucket;
"""


def compute_throughput_per_day(cases: int, earliest: Any, latest: Any) -> float:
    if cases <= 0 or earliest is None or latest is None:
        return 0.0
    span_seconds = (latest - earliest).total_seconds()
    if span_seconds <= 0:
        return float(cases)
    return cases * 86400.0 / span_seconds


def quantile_from_sorted(sorted_values: list[float], q: float) -> float:
    if not sorted_values:
        return 0.0
    idx = (len(sorted_values) - 1) * q
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return float(sorted_values[lo])
    frac = idx - lo
    return float(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac)


def sojourn_stats(sojourn_rows: list[tuple], freq_rows: list[tuple]) -> list[dict[str, Any]]:
    """One entry per activity from ``SOJOURN_SQL`` and ``PER_ACTIVITY_FREQ_SQL``, by name.
    An activity that only ever ends a case has no time to the next event: 0."""
    times = {row[0]: row[1:] for row in sojourn_rows}
    frequencies = {row[0]: int(row[1]) for row in freq_rows if row[0] is not None}
    stats: list[dict[str, Any]] = []
    for activity in sorted(frequencies.keys() | times.keys()):
        samples, total_us, p90, shortest, longest = times.get(activity, (0, 0, 0.0, None, 0.0))
        stats.append(
            {
                "activity": activity,
                "frequency": frequencies.get(activity, int(samples)),
                "avg_sojourn_s": int(total_us) / (1_000_000 * int(samples)) if samples else 0.0,
                "p90_sojourn_s": float(p90),
                "samples": int(samples),
                "shortest_s": shortest,
                "longest_s": longest,
            }
        )
    return stats


def log_spaced_histogram(stat: dict[str, Any], rows: list[tuple]) -> list[dict[str, Any]]:
    """The buckets of one activity's times: ``rows`` are those of ``SOJOURN_HISTOGRAM_SQL``."""
    lo, hi = stat["shortest_s"], stat["longest_s"]
    if not stat["samples"]:
        return []
    if lo is None:
        return [{"bucket_min": 0.0, "bucket_max": 0.0, "count": stat["samples"]}]
    counts = {int(row[1]): int(row[2]) for row in rows if row[0] == stat["activity"]}
    if lo == hi:
        return [{"bucket_min": lo, "bucket_max": hi, "count": sum(counts.values())}]
    log_lo, log_hi = math.log(lo), math.log(hi)
    edges = [
        math.exp(log_lo + (log_hi - log_lo) * i / HISTOGRAM_BUCKETS)
        for i in range(HISTOGRAM_BUCKETS + 1)
    ]
    return [
        {"bucket_min": edges[i], "bucket_max": edges[i + 1], "count": counts.get(i, 0)}
        for i in range(HISTOGRAM_BUCKETS)
    ]


def dfg_payload(edge_rows: list[tuple], end_rows: list[tuple]) -> dict[str, Any]:
    """The performance graph from ``DFG_EDGES_SQL`` and ``DFG_ENDS_SQL``."""
    ends: dict[str, dict[str, int]] = {"start": {}, "end": {}}
    for kind, activity, count, _seen in end_rows:
        ends[kind][activity] = int(count)
    activities: dict[str, int] = {}
    for source, target, count, _total in edge_rows:
        activities[source] = activities.get(source, 0) + int(count)
        activities.setdefault(target, 0)
    # Every event is followed by another one or ends its case.
    for activity, count in ends["end"].items():
        activities[activity] = activities.get(activity, 0) + count
    return {
        "kind": "dfg_performance",
        "activities": [{"id": a, "label": a, "frequency": f} for a, f in activities.items()],
        "edges": [
            {
                "id": f"{source}__{target}",
                "source": source,
                "target": target,
                "frequency": int(count),
                "performance_seconds": int(total_us) / (1_000_000 * int(count)),
            }
            for source, target, count, total_us in edge_rows
        ],
        "start_activities": ends["start"],
        "end_activities": ends["end"],
    }


def detect_bottlenecks(
    activity_stats: list[dict[str, Any]],
    threshold_factor: float = 1.5,
) -> list[dict[str, Any]]:
    """Return activities with avg sojourn above median + factor*IQR."""
    if not activity_stats:
        return []
    sorted_stats = sorted(activity_stats, key=lambda s: s.get("avg_sojourn_s") or 0.0)
    sojourns = [s.get("avg_sojourn_s") or 0.0 for s in sorted_stats]
    median = quantile_from_sorted(sojourns, 0.5)
    q1 = quantile_from_sorted(sojourns, 0.25)
    q3 = quantile_from_sorted(sojourns, 0.75)
    iqr = q3 - q1
    threshold = median + threshold_factor * iqr if iqr > 0 else median
    flagged = [
        s
        for s in activity_stats
        if (s.get("avg_sojourn_s") or 0.0) >= threshold and (s.get("avg_sojourn_s") or 0.0) > 0
    ]
    return sorted(flagged, key=lambda s: s.get("avg_sojourn_s") or 0.0, reverse=True)
