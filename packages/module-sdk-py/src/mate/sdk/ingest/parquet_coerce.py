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

import re
import warnings
from dataclasses import dataclass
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


# "03.04.2026", "3/4/26", "03-04-2026 10:15": day and month first, in one order or the other.
_DAY_MONTH = re.compile(r"\s*(\d{1,2})([./-])\s?(\d{1,2})\2\s?\d{2}")
# Longest distinguishing prefix: enough for both numbers and their separators.
_PREFIX_CHARS = 9
_TIME_ONLY = re.compile(r"\s*\d{1,2}:\d{2}(:\d{2}([.,]\d+)?)?\s*([ap]\.?m\.?)?(uhr)?\s*", re.I)
_TIME_FORMATS = (
    "",
    " %H:%M:%S",
    " %H:%M",
    " %I:%M:%S %p",
    " %I:%M %p",
    "T%H:%M:%S",
    " %H:%M:%S.%f",
    ", %H:%M:%S",
    ", %H:%M",
    " %H:%M:%S,%f",
    " - %H:%M",
    " %H.%M",
)
# Digits only: what they can mean, by their number.
_COMPACT_FORMATS = {8: "%Y%m%d", 12: "%Y%m%d%H%M", 14: "%Y%m%d%H%M%S"}
_EPOCH_UNITS = {10: "s", 13: "ms", 16: "us"}
_GERMAN_MONTHS = {
    "januar": "jan", "jänner": "jan", "februar": "feb", "märz": "mar", "maerz": "mar",
    "mrz": "mar", "mär": "mar", "april": "apr", "mai": "may", "juni": "jun", "juli": "jul",
    "august": "aug", "oktober": "oct", "okt": "oct", "dezember": "dec", "dez": "dec",
}  # fmt: skip
_GERMAN_NOISE = frozenset(
    [
        "uhr",
        "mo",
        "di",
        "mi",
        "do",
        "fr",
        "sa",
        "so",
        "montag",
        "dienstag",
        "mittwoch",
        "donnerstag",
        "freitag",
        "samstag",
        "sonntag",
    ]
)
# Databases write a missing date as the first one they know: 0001-01-01, 1753-01-01, 1899-12-30.
_FIRST_YEAR = 1900


@dataclass(frozen=True)
class DateOrder:
    """Which of the two leading numbers of a date is the day."""

    day_first: bool
    # No value of the column decides it (none above 12), and the separator does not either.
    ambiguous: bool = False


def _as_text(values: Any) -> Any:
    """``values`` as stripped text without empty cells, or None if they are not text."""
    import pandas as pd

    series = values if isinstance(values, pd.Series) else pd.Series(values)
    if pd.api.types.is_numeric_dtype(series.dtype) and not pd.api.types.is_bool_dtype(series.dtype):
        present = series.dropna()
        whole: Any = present % 1 == 0
        if not whole.all():
            return None
        return present.astype("int64").astype(str)
    if pd.api.types.is_datetime64_any_dtype(series.dtype):
        return None
    series = series.dropna()
    if not isinstance(series.dtype, pd.StringDtype):
        if not all(isinstance(v, str) for v in series):
            return None  # datetime objects from XES, possibly with a few strings among them
        series = series.astype("str")
    series = series.str.strip()
    return series[series != ""]


def date_order(values: Any) -> DateOrder | None:
    """How to read dates like ``03.04.2026``, decided once for the whole column.

    pandas decides row by row: it reads 03.04. as 4 March and 13.04. as 13 April, which
    scatters the events of one week over the year. None if the column has no such dates.
    """
    text = _as_text(values)
    if text is None or text.empty:
        return None
    # Almost every row repeats one of a few hundred prefixes.
    pairs = [
        m.groups() for p in text.str.slice(0, _PREFIX_CHARS).unique() if (m := _DAY_MONTH.match(p))
    ]
    if not pairs:
        return None
    day_first = sum(int(first) > 12 for first, _, _ in pairs)
    month_first = sum(int(second) > 12 for _, _, second in pairs)
    if day_first != month_first:
        return DateOrder(day_first=day_first > month_first)
    # Nobody writes the month first with dots.
    dots = pairs[0][1] == "."
    return DateOrder(day_first=dots, ambiguous=not dots)


def is_time_only(value: str) -> bool:
    """``10:15`` or ``10:15:30``: a time of day, which pandas would place on today's date."""
    return _TIME_ONLY.fullmatch(value) is not None


def _english_months(text: Any) -> Any:
    pattern = re.compile(r"[^\W\d_]+\.?")

    def word(match: re.Match[str]) -> str:
        name = match.group().rstrip(".").lower()
        if name in _GERMAN_NOISE:
            return ""
        return _GERMAN_MONTHS.get(name, match.group())

    def clean(value: str) -> str:
        return pattern.sub(word, value).strip(" ,")

    return text.map(clean)


def _parse_text_dates(text: Any, order: DateOrder | None) -> Any:
    import pandas as pd

    out = pd.Series(pd.NaT, index=text.index, dtype="datetime64[us, UTC]")
    if text.empty:
        return out

    def fill(part: Any, **how: Any) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # "could not infer format": expected here
            parsed = pd.to_datetime(part, errors="coerce", utc=True, **how)
        parsed = parsed[parsed.dt.year >= _FIRST_YEAR]
        if len(parsed):
            out.loc[parsed.index] = parsed.dt.as_unit("us")

    # pandas reads a bare "10:15" as today.
    if is_time_only(text.iloc[0]):
        text = text[~text.map(is_time_only).astype(bool)]
        if text.empty:
            return out
    if text.str.isdigit().all():
        for length, part in text.groupby(text.str.len()):
            if (fmt := _COMPACT_FORMATS.get(int(length))) is not None:
                fill(part, format=fmt)
            elif (unit := _EPOCH_UNITS.get(int(length))) is not None:
                moments = pd.to_datetime(part.astype("int64"), unit=unit, errors="coerce", utc=True)
                fill(moments[moments.dt.year.between(1990, 2099)])
        return out

    if order is not None:
        rest = text
        # One known format at a time, each on what the ones before left over.
        for _ in range(len(_TIME_FORMATS)):
            if rest.empty or (m := _DAY_MONTH.match(rest.iloc[0])) is None:
                break
            sep = m.group(2)
            day_month = f"%d{sep}%m" if order.day_first else f"%m{sep}%d"
            candidates = [f"{day_month}{sep}%{y}{t}" for y in "Yy" for t in _TIME_FORMATS]
            first = rest.iloc[0]
            fmt = next(
                (
                    f
                    for f in candidates
                    if pd.notna(pd.to_datetime(first, format=f, errors="coerce"))
                ),
                None,
            )
            if fmt is None:
                break
            fill(rest, format=fmt)
            rest = text[out.isna()]
    else:
        fill(text)

    rest = text[out.isna()]
    if len(rest):
        rest = rest[~rest.map(is_time_only).astype(bool)]
    if len(rest):
        if rest.str.contains("[A-Za-zÀ-ž]{2}", regex=True).any():
            rest = _english_months(rest)
        fill(rest, format="mixed", dayfirst=order is not None and order.day_first)
    return out


def to_datetime_robust(
    values: Any, *, format: str | None = None, utc: bool = False, day_first: bool | None = None
) -> Any:
    """``to_datetime`` for the columns of real exports: one day/month order for the whole
    column (``day_first`` overrides what :func:`date_order` finds), mixed precision, compact
    dates (``20260403``), Unix time, German month names. Unreadable values become NaT.
    """
    import pandas as pd

    if format:
        return pd.to_datetime(values, format=format, errors="coerce", utc=utc)
    text = _as_text(values)
    if text is not None:
        order = date_order(text)
        if order is not None and day_first is not None:
            order = DateOrder(day_first)
        index = values.index if isinstance(values, pd.Series) else pd.RangeIndex(len(values))
        parsed = _parse_text_dates(text, order).reindex(index)
        return parsed if utc else parsed.dt.tz_localize(None)
    parsed = pd.to_datetime(values, errors="coerce", utc=utc)
    src = values if isinstance(values, pd.Series) else pd.Series(values)
    failed = parsed.isna() & src.notna().to_numpy()
    if failed.any():
        try:
            retry = pd.to_datetime(values, format="mixed", errors="coerce", utc=utc)
        except (ValueError, TypeError):
            # e.g. mixed offsets with utc=False — keep the fast-path result.
            return parsed
        if retry.notna().sum() > parsed.notna().sum():
            return retry
    return parsed


_CURRENCY = re.compile(r"[€$£¥\s\u00a0\u202f']|\b[A-Z]{3}\b")


def to_number_robust(values: Any) -> Any:
    """Amounts as people export them: ``1.234,56``, ``$1,234.50``, ``12,50 EUR``, ``50-``.

    The meaning of ``,`` and ``.`` is decided once for the column. NaN for anything else.
    """
    import pandas as pd

    series = values if isinstance(values, pd.Series) else pd.Series(values)
    if pd.api.types.is_numeric_dtype(series.dtype):
        return series
    plain: Any = pd.to_numeric(series, errors="coerce")
    if not (plain.isna() & series.notna()).any():
        return plain
    text: Any = series.dropna().astype("str").str.replace(_CURRENCY, "", regex=True)
    text = text.str.replace(r"^(.*)-$", r"-\1", regex=True)  # SAP writes the sign last
    both = text[text.str.contains(",", regex=False) & text.str.contains(".", regex=False)]
    if len(both):
        decimal_comma = bool((both.str.rfind(",") > both.str.rfind(".")).mean() > 0.5)
    else:
        # Only commas: thousands, if all of them cut off three digits.
        commas = text[text.str.contains(",", regex=False)]
        decimal_comma = len(commas) > 0 and not commas.str.fullmatch(r"-?\d{1,3}(,\d{3})+").all()
    if decimal_comma:
        text = text.str.replace(".", "", regex=False).str.replace(",", ".", regex=False)
    else:
        text = text.str.replace(",", "", regex=False)
    parsed: Any = pd.to_numeric(text, errors="coerce")
    return parsed.reindex(series.index)


def normalize_timestamps(df: Any, column: str) -> Any:
    """Coerce ``df[column]`` to a tz-naive UTC datetime column, dropping rows
    that fail to parse. ``utc=True`` collapses mixed offsets to a single dtype;
    the tz is then dropped to keep the parquet / SQLite DateTime column shape.
    """
    df[column] = to_datetime_robust(df[column], utc=True)
    df = df.dropna(subset=[column])
    df[column] = df[column].dt.tz_localize(None)
    return df


__all__ = [
    "DateOrder",
    "coerce_object_columns",
    "date_order",
    "is_time_only",
    "normalize_timestamps",
    "to_datetime_robust",
    "to_number_robust",
]
