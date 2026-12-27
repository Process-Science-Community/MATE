"""Shared parquet-safe dtype coercion for ingested frames.

Object-dtype columns can hold a messy mix of strings, Python floats, and NaN -
e.g. an XES attribute like ``RequestedAmount`` that is a number in some events
and a string ("EUR") in others, or an OCEL attribute that is absent for some
objects. PyArrow then fails with "Expected bytes, got a 'float' object".

Strategy per object column: if every non-null value parses as a number, use a
numeric dtype; otherwise coerce everything to a clean string column with real
nulls. Columns named in ``string_only`` are forced to string regardless - they
are contractual identifiers (case_id / ocel:oid / …) and an all-digit value
would otherwise get silently re-typed to int.
"""

from __future__ import annotations

from typing import Any


def coerce_object_columns(df: Any, string_only: set[str]) -> list[str]:
    """Coerce object-dtype columns of ``df`` in place to parquet-safe dtypes.

    Returns the names of columns that contained nulls (the case-centric path
    surfaces these as ``fixed_columns`` on the import event).
    """
    import pandas as pd

    object_cols = list(df.select_dtypes(include="object").columns)
    fixed_columns = [col for col in object_cols if df[col].isna().any()]
    for col in object_cols:
        # A column of the string dtype is clean already; only its numbers need a look.
        is_text = isinstance(df[col].dtype, pd.StringDtype) and df[col].notna().any()
        if col in string_only:
            if is_text:
                continue
            df[col] = df[col].map(lambda v: None if pd.isna(v) else str(v))
            continue
        non_null = df[col].dropna()
        if len(non_null) > 0:
            coerced = pd.to_numeric(non_null, errors="coerce")
            if coerced.notna().all():
                df[col] = pd.to_numeric(df[col], errors="coerce")
                continue
        if is_text:
            continue
        df[col] = df[col].map(lambda v: None if pd.isna(v) else str(v))
    return fixed_columns


# 03.04.2026 or 3/4/26 with anything behind it.
_NUMERIC_DATE = r"^\s*(\d{1,2})([./-])(\d{1,2})\2(?:\d{4}|\d{2})(?!\d)"


def _day_first(src: Any) -> bool:
    """Whether a column of numeric dates names the day first. pandas decides row by row and
    reads 03.04.2026 as 4 March next to 25.04.2026 as 25 April. Dots are day first
    everywhere; with slashes or dashes the column tells, as no month is above 12."""
    import pandas as pd

    if pd.api.types.is_datetime64_any_dtype(src.dtype):
        return False
    texts = src.dropna().astype(str)
    if texts.empty or texts.head(1000).str.match(_NUMERIC_DATE).mean() < 0.5:
        return False
    parts = texts.str.extract(_NUMERIC_DATE).dropna()
    if (parts[1] == ".").all():
        return True
    return bool(parts[0].astype(int).max() > 12 and parts[2].astype(int).max() <= 12)


def to_datetime_robust(values: Any, *, format: str | None = None, utc: bool = False) -> Any:
    """``to_datetime`` that survives mixed-precision/mixed-format columns.

    Bare ``to_datetime`` (pandas >=2) locks onto the format of the first
    non-null value, silently NaT-coercing every row with a different shape
    (e.g. whole-second vs fractional-second ISO stamps). Try the fast
    single-format path first; if any non-null input failed to parse, retry
    per-element (``format="mixed"``) and keep whichever parsed more.
    """
    import pandas as pd

    if format:
        return pd.to_datetime(values, format=format, errors="coerce", utc=utc)
    src = values if isinstance(values, pd.Series) else pd.Series(values)
    dayfirst = _day_first(src)
    parsed = pd.to_datetime(values, errors="coerce", utc=utc, dayfirst=dayfirst)
    failed = parsed.isna() & src.notna().to_numpy()
    if failed.any():
        try:
            retry = pd.to_datetime(
                values, format="mixed", errors="coerce", utc=utc, dayfirst=dayfirst
            )
        except (ValueError, TypeError):
            # e.g. mixed offsets with utc=False — keep the fast-path result.
            return parsed
        if retry.notna().sum() > parsed.notna().sum():
            return retry
    return parsed


def normalize_timestamps(df: Any, column: str) -> Any:
    """Coerce ``df[column]`` to a tz-naive UTC datetime column, dropping rows
    that fail to parse. ``utc=True`` collapses mixed offsets to a single dtype;
    the tz is then dropped to keep the parquet / SQLite DateTime column shape.
    """
    df[column] = to_datetime_robust(df[column], utc=True)
    df = df.dropna(subset=[column])
    df[column] = df[column].dt.tz_localize(None)
    return df


__all__ = ["coerce_object_columns", "normalize_timestamps", "to_datetime_robust"]
