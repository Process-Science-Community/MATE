"""Event rows into a frame without ever holding them all as Python dicts.

A dict per event costs about 20 times the bytes of the file. ``RowFrame`` packs every few
thousand rows into one Arrow array per column and unpacks one column at a time at the end,
so the result equals ``pandas.DataFrame(rows)``: same columns, order and inferred dtypes.
"""

from __future__ import annotations

from typing import Any

_CHUNK = 20_000


def _pack(values: list[Any]) -> Any:
    """``values`` as an Arrow array if they are of one simple type, else as they are.
    ``None`` marks a row without the column; no parser yields it as a value."""
    import pyarrow as pa

    arrow = {str: pa.large_string(), int: pa.int64(), float: pa.float64(), bool: pa.bool_()}
    kinds = set(map(type, values)) - {type(None)}
    if len(kinds) == 1 and (dtype := arrow.get(kinds.pop())) is not None:
        try:
            return pa.array(values, type=dtype)
        except (pa.ArrowException, OverflowError, UnicodeError):
            pass  # an integer beyond 64 bit, half a surrogate pair
    return values


class RowFrame:
    """Append rows with ``add``, then call ``to_frame`` once."""

    def __init__(self) -> None:
        self._rows: list[dict[str, Any]] = []
        self._packed = 0
        # Column -> its chunks with the row each starts at. A column missing from a whole
        # chunk has none for it.
        self._columns: dict[str, list[tuple[int, Any]]] = {}

    def __len__(self) -> int:
        return self._packed + len(self._rows)

    def add(self, row: dict[str, Any]) -> None:
        self._rows.append(row)
        if len(self._rows) >= _CHUNK:
            self._flush()

    def _flush(self) -> None:
        for name in dict.fromkeys(key for row in self._rows for key in row):
            chunk = _pack([row.get(name) for row in self._rows])
            self._columns.setdefault(name, []).append((self._packed, chunk))
        self._packed += len(self._rows)
        self._rows = []

    def to_frame(self) -> Any:
        import pandas as pd

        self._flush()
        columns: dict[str, Any] = {}
        for name in list(self._columns):
            values: list[Any] = [float("nan")] * self._packed
            for start, chunk in self._columns.pop(name):
                items = chunk if isinstance(chunk, list) else chunk.to_pylist()
                for row, value in enumerate(items, start):
                    if value is not None:
                        values[row] = value
            # The constructor for rows, not for columns: only it infers dtypes as it does
            # for a list of dicts.
            columns[name] = pd.DataFrame([(value,) for value in values], columns=[name])[name]
        return pd.DataFrame(columns, index=range(self._packed))


__all__ = ["RowFrame"]
