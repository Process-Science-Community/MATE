"""Case- and variant-level aggregation shared between the import path and
the in-place edit path.

`compute_cases` is the single source of truth for `cases.parquet`: it is
called once at import time (`dispatch.py`) and again whenever the user
edits an event so the cached aggregates stay coherent with the parquet.
"""

from __future__ import annotations

import hashlib

import numpy as np
import pandas as pd


def variant_id_for_str(activities_str: str) -> str:
    """Stable, short hash of an activity sequence, given as its joined ``a→b→c`` string.

    Module-level so that variant lookups can derive the id from a sequence without loading
    cases.parquet; DuckDB hands them the joined string.
    """
    return hashlib.blake2b(activities_str.encode("utf-8"), digest_size=8).hexdigest()


def compute_cases(df: pd.DataFrame) -> pd.DataFrame:
    """Roll the events frame up to a per-case row.

    Expects a frame already sorted by (case_id, timestamp) - `dispatch.py`
    sorts before calling, and the editor re-sorts after every write.
    """
    grouped = df.groupby("case_id", sort=False)
    starts = grouped["timestamp"].min()
    ends = grouped["timestamp"].max()
    counts = grouped.size()

    # The activities of the cases one after the other, cut at each case's end. Cases keep
    # the order of their first event, as in `grouped`.
    codes = grouped.ngroup().to_numpy()
    order = np.argsort(codes, kind="stable")
    order = order[codes[order] >= 0]  # an event without a case
    activities = df["activity"].to_numpy(dtype=object)[order].tolist()
    variant_ids: list[str] = []
    first: list[str] = []
    last: list[str] = []
    hashes: dict[str, str] = {}
    start = 0
    for end in np.cumsum(counts.to_numpy()).tolist():
        sequence = "→".join(activities[start:end])
        if sequence not in hashes:
            hashes[sequence] = variant_id_for_str(sequence)
        variant_ids.append(hashes[sequence])
        first.append(activities[start])
        last.append(activities[end - 1])
        start = end

    return pd.DataFrame(
        {
            "case_id": starts.index,
            "case_start": starts.values,
            "case_end": ends.values,
            "case_duration_seconds": (ends - starts).dt.total_seconds().values,
            "event_count": counts.values,
            "variant_id": variant_ids,
            "first_activity": first,
            "last_activity": last,
        }
    )


__all__ = ["compute_cases", "variant_id_for_str"]
