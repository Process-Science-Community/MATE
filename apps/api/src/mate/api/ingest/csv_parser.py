"""CSV ingestion - applies a column mapping to a flat CSV.

The frontend column-mapping wizard (phase 7) supplies a CsvColumnMapping; in
v1 we accept the mapping as a JSON form-field on the upload. Without a mapping
we attempt a best-effort autodetect over common column-name conventions.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pandas as pd

from mate.api.schemas.event_logs import CsvColumnMapping
from mate.sdk.ingest.parquet_coerce import to_datetime_robust

AUTODETECT_CANDIDATES: dict[str, list[str]] = {
    "case_id": ["case_id", "case", "case concept name", "trace_id", "id"],
    "activity": ["activity", "task", "concept name", "event"],
    "timestamp": [
        "timestamp",
        "time",
        "datetime",
        "date",
        "time timestamp",
        "start_timestamp",
        "start",
    ],
    "end_timestamp": ["end_timestamp", "complete_timestamp", "time complete", "completion", "end"],
    "resource": ["resource", "org resource", "user", "agent", "performer"],
    "cost": ["cost", "cost total", "amount", "price"],
}

_NORMALISE_RE = re.compile(r"[^a-z0-9]+")


def normalise_ident(value: str) -> str:
    """Lowercase + strip non-alphanumerics so 'Case ID', 'case-id',
    'Case:Concept:Name', 'caseConceptName' all collapse to a comparable form.
    """
    return _NORMALISE_RE.sub("", value.lower())


def autodetect_mapping(columns: list[str]) -> CsvColumnMapping | None:
    """Best-effort header → canonical mapping.

    Two passes: exact normalised match first, then substring containment for
    whatever's still unclaimed. Each header can only be claimed once, so an
    early exact match wins over a later substring one.
    """
    headers = [(c, normalise_ident(c)) for c in columns]
    claimed: set[str] = set()
    found: dict[str, str] = {}

    def _find(
        candidates: list[str],
        predicate,  # (header_norm, cand_norm) -> bool
    ) -> str | None:
        for cand in candidates:
            cand_norm = normalise_ident(cand)
            if not cand_norm:
                continue
            for raw, norm in headers:
                if raw in claimed:
                    continue
                if predicate(norm, cand_norm):
                    return raw
        return None

    for canonical, candidates in AUTODETECT_CANDIDATES.items():
        match = _find(candidates, lambda h, c: h == c)
        if match is not None:
            found[canonical] = match
            claimed.add(match)

    for canonical, candidates in AUTODETECT_CANDIDATES.items():
        if canonical in found:
            continue
        match = _find(candidates, lambda h, c: c in h or h in c)
        if match is not None:
            found[canonical] = match
            claimed.add(match)

    if {"case_id", "activity", "timestamp"}.issubset(found):
        return CsvColumnMapping(**found)
    return None


_CHUNK_ROWS = 100_000


def _as_rows(df: pd.DataFrame) -> pd.DataFrame:
    """``df`` as a table of one dict per row would come out: of two columns with the same
    name the last one counts, and a column without any value is a column of NaN."""
    if not df.columns.is_unique:
        last = {name: i for i, name in enumerate(df.columns)}
        df = df.iloc[:, list(last.values())]
    for name in df.columns:
        column = pd.Series(df[name])
        if column.dtype == "str" and column.count() == 0:
            df[name] = column.astype(float)
    return df


def parse_csv(
    path: Path,
    mapping: CsvColumnMapping | None,
) -> tuple[pd.DataFrame, dict[str, Any], CsvColumnMapping]:
    """Return (frame, detected_schema, effective_mapping)."""
    delimiter = mapping.delimiter if mapping and mapping.delimiter else ","
    # In pieces: pandas holds a piece as Python strings before it packs it.
    with pd.read_csv(
        path, sep=delimiter, dtype=str, keep_default_na=False, chunksize=_CHUNK_ROWS
    ) as pieces:
        df = pd.concat(pieces, ignore_index=True)
    columns = list(df.columns)

    effective = mapping or autodetect_mapping(columns)
    if effective is None:
        # Best-effort import: hand the raw (all-string) columns back so the
        # central role resolver in `dispatch` can map them - and flag the log
        # for manual review there. We still return a CsvColumnMapping shell so
        # callers relying on the tuple shape keep working.
        detected = {"csv_columns": columns, "canonical_columns": [], "mapping": None}
        shell = CsvColumnMapping(case_id="", activity="", timestamp="", delimiter=delimiter)
        return _as_rows(df), detected, shell

    rename: dict[str, str] = {
        effective.case_id: "case_id",
        effective.activity: "activity",
        effective.timestamp: "timestamp",
    }
    if effective.end_timestamp:
        rename[effective.end_timestamp] = "end_timestamp"
    if effective.resource:
        rename[effective.resource] = "resource"
    if effective.cost:
        rename[effective.cost] = "cost"
    for src, canonical in effective.extra.items():
        rename[src] = canonical

    df = df.rename(columns=rename)

    # In UTC: pandas refuses a column with two offsets, which every local time has that
    # spans the start or end of summer time.
    df["timestamp"] = to_datetime_robust(
        df["timestamp"], format=effective.timestamp_format or None, utc=True
    )

    if "end_timestamp" in df.columns:
        df["end_timestamp"] = to_datetime_robust(df["end_timestamp"], utc=True)

    if "cost" in df.columns:
        df["cost"] = pd.to_numeric(df["cost"], errors="coerce")

    detected = {
        "csv_columns": columns,
        "canonical_columns": sorted(set(rename.values())),
        "mapping": effective.model_dump(),
    }
    return _as_rows(df), detected, effective
