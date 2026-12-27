"""The importer's normalisation step: a parsed event table becomes the platform's canonical log.

INTERNAL. The platform's import job and ``mate-module run`` share this code so that a log
looks the same in both. It is not part of the public SDK surface and is not covered by the
deprecation rule in ``docs/MODULE_REVIEW.md``: names here can change in any release.

pandas is imported inside the functions, so ``import mate.sdk`` never loads it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from mate.sdk.ingest.mapping import (
    REQUIRED_ROLES,
    apply_roles,
    dedupe_case_insensitive_columns,
    resolve_roles,
)
from mate.sdk.ingest.parquet_coerce import coerce_object_columns, to_datetime_robust


class MissingRolesError(ValueError):
    """A mandatory column (case_id, activity, timestamp) could not be identified."""

    def __init__(self, missing: list[str]) -> None:
        super().__init__(f"Could not identify the mandatory column(s): {', '.join(missing)}.")
        self.missing = missing


@dataclass
class Normalised:
    """What ``normalise_events`` learned about the table, for ``meta.json`` and for humans."""

    # Candidate columns before canonicalising; stable across re-imports.
    source_columns: list[str]
    column_roles: dict[str, str]
    # How each role matched: user / exact / fuzzy / fallback.
    column_role_quality: dict[str, str]
    needs_review: bool
    rows_dropped_invalid_timestamp: int
    # Columns that held nulls before parquet-safe coercion.
    fixed_columns: list[str] = field(default_factory=list)


def _sorted(df: Any) -> Any:
    """By case, then time, rows of equal time in file order. One column after the other, so
    that a large log is never in memory twice."""
    import pandas as pd

    keys = ["case_id", "timestamp"]
    if not df.columns.is_unique:
        return df.sort_values(keys, kind="mergesort").reset_index(drop=True)
    df = df.reset_index(drop=True)
    order = df[keys].sort_values(keys, kind="mergesort").index.to_numpy()
    names = list(df.columns)
    return pd.DataFrame({name: df.pop(name).array.take(order) for name in names}, copy=False)


def normalise_events(df: Any, overrides: dict[str, str] | None = None) -> tuple[Any, Normalised]:
    """Canonical column names, string ids, tz-naive UTC timestamps, sorted per case, no
    case-insensitive name clashes, parquet-safe dtypes. ``overrides`` maps role -> source
    column and wins over guessing. Raises :class:`MissingRolesError`."""
    total = len(df)
    source_columns = list(df.columns)
    resolution = resolve_roles(source_columns, sample=df, overrides=overrides)
    df = apply_roles(df, resolution)

    missing = [r for r in REQUIRED_ROLES if r not in df.columns]
    if missing:
        raise MissingRolesError(missing)

    df["case_id"] = df["case_id"].astype(str)
    df["activity"] = df["activity"].astype(str)
    # `utc=True` so logs that mix UTC offsets (e.g. XES with summer- and winter-time
    # events) collapse to a single tz-aware dtype instead of pandas picking one offset
    # and silently NaT-ing the rest. The tz is dropped afterwards to keep the parquet
    # column shape.
    df["timestamp"] = to_datetime_robust(df["timestamp"], utc=True)
    if df["timestamp"].isna().any():  # filtering copies every column
        df = df.dropna(subset=["timestamp"])
    df["timestamp"] = df["timestamp"].dt.tz_localize(None)
    dropped = total - len(df)
    if "end_timestamp" in df.columns:
        end_ts = to_datetime_robust(df["end_timestamp"], utc=True)
        df["end_timestamp"] = end_ts.dt.tz_localize(None)
    df = _sorted(df)

    # Everything downstream reads events.parquet through DuckDB, which folds case-variant
    # columns together (a domain `Activity` next to the canonical `activity`) and would
    # hand modules the wrong column. Canonical roles keep their exact name; case-clashing
    # extras move aside to `<name>__src`.
    df = df.rename(columns=dedupe_case_insensitive_columns(list(df.columns)))

    # case_id and activity are excluded from numeric coercion: they are contractually
    # strings, and an all-digit case_id would otherwise be silently re-typed to int.
    fixed_columns = coerce_object_columns(df, string_only={"case_id", "activity"})

    return df, Normalised(
        source_columns=source_columns,
        column_roles=dict(resolution.roles),
        column_role_quality=dict(resolution.quality),
        needs_review=resolution.needs_review,
        rows_dropped_invalid_timestamp=dropped,
        fixed_columns=fixed_columns,
    )
