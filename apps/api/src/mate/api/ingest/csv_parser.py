"""CSV ingestion - a table of text columns, named as in the file.

What the columns mean (case, activity, timestamp) and how their dates and numbers are written
is decided for every format in one place, ``mate.sdk.ingest.normalise_events``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pandas as pd

from mate.api.ingest.text_format import CsvFormat, detect_csv_format
from mate.api.schemas.event_logs import CsvColumnMapping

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


def read_table(path: Path, fmt: CsvFormat, *, nrows: int | None = None) -> pd.DataFrame:
    """The rows of a CSV file as text, or a ``ValueError`` that names the broken line."""
    try:
        # In pieces: pandas holds a piece as Python strings before it packs it.
        with pd.read_csv(
            path,
            sep=fmt.delimiter,
            encoding=fmt.encoding.codec,
            encoding_errors=fmt.encoding.errors,
            skiprows=fmt.skip_lines,
            dtype=str,
            keep_default_na=False,
            # Rows that end in a delimiter have a column more than the header; without this
            # pandas takes the first column for an index and shifts all others by one.
            index_col=False,
            chunksize=_CHUNK_ROWS,
            nrows=nrows,
        ) as pieces:
            df = pd.concat(pieces, ignore_index=True)
    except pd.errors.EmptyDataError as exc:
        raise ValueError("The file is empty: it has no header line and no events.") from exc
    except pd.errors.ParserError as exc:
        raise ValueError(_explain(str(exc), fmt)) from exc
    df.columns = [str(c).strip() for c in df.columns]
    return df


def _explain(message: str, fmt: CsvFormat) -> str:
    if m := re.search(r"Expected (\d+) fields in line (\d+), saw (\d+)", message):
        expected, line, saw = m.groups()
        return (
            f"Line {int(line)} has {saw} columns, but the header has {expected}. Usually a text "
            f"in that line contains the delimiter ({fmt.delimiter!r}) without quotation marks. "
            "Correct the line, or export the file again with quoted texts."
        )
    if m := re.search(r"EOF inside string starting at row (\d+)", message):
        return (
            f"A quotation mark opened near line {int(m.group(1)) + fmt.skip_lines + 1} is never "
            "closed. Correct the line, or export the file again."
        )
    return f"The file cannot be read as a table: {message.strip()}"


def parse_csv(
    path: Path,
    mapping: CsvColumnMapping | None,
) -> tuple[pd.DataFrame, dict[str, Any], CsvColumnMapping]:
    """Return (frame, detected_schema, parser settings). Columns keep the names of the file."""
    fmt = detect_csv_format(path)
    wanted = (
        [c for c in (mapping.case_id, mapping.activity, mapping.timestamp) if c] if mapping else []
    )
    if mapping and mapping.delimiter and mapping.delimiter != fmt.delimiter:
        # The caller's delimiter counts, unless the file plainly has another one.
        named = CsvFormat(fmt.encoding, mapping.delimiter, fmt.skip_lines)
        if set(wanted) <= set(read_table(path, named, nrows=1).columns):
            fmt = named
    df = read_table(path, fmt)
    columns = [str(c) for c in df.columns]
    absent = [c for c in wanted if c not in columns]
    if absent:
        raise ValueError(
            f"The file has no column {', '.join(map(repr, absent))}. "
            f"Its columns are: {', '.join(columns[:30])}."
        )
    if mapping and mapping.extra:
        df = df.rename(columns=mapping.extra)

    detected = {
        "csv_columns": columns,
        "encoding": fmt.encoding.label,
        "encoding_guessed": fmt.encoding.guessed,
        "delimiter": fmt.delimiter,
        "lines_above_header": fmt.skip_lines,
    }
    used = mapping or CsvColumnMapping(case_id="", activity="", timestamp="")
    return _as_rows(df), detected, used.model_copy(update={"delimiter": fmt.delimiter})


__all__ = ["parse_csv", "read_table"]
