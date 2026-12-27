"""Bound what one MCP call returns: valid JSON with whole items, never a cut-off text.

A tool result goes straight into a model's context, so ``MAX_OUTPUT_BYTES`` limits it. What
does not fit is left out item by item, and ``omitted`` says where: each entry names the
``path`` of a shortened list, object or text, the ``next_offset`` to go on from and the
``total``. The tools that take ``path`` and ``offset`` read exactly that rest.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, cast

from mate.api.mcp.errors import CODE_INVALID, tool_error

MAX_OUTPUT_BYTES = 40_000
# Room for `omitted`, the hint and the fields around a page's items.
_RESERVED_BYTES = 4_000
# Below this share a field is left out whole instead of being shortened to nothing useful.
_MIN_SHARE_BYTES = 800

CONTINUE = "Not everything fits. Call again with a `path` from `omitted` and its `next_offset`."
NARROW = "Not everything fits. Ask for less: a smaller `limit`, a filter or a single item."


def dumps(obj: Any) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False, separators=(",", ":"))


def size_of(obj: Any) -> int:
    return len(dumps(obj).encode("utf-8", "surrogatepass"))


def _join(path: str, key: str | int) -> str:
    part = str(key).replace("~", "~0").replace("/", "~1")
    return f"{path}/{part}" if path else part


class _Fitter:
    def __init__(self) -> None:
        self.omitted: list[dict[str, Any]] = []

    def _omit(self, path: str, next_offset: int, total: int) -> None:
        self.omitted.append({"path": path, "next_offset": next_offset, "total": total})

    def fit(self, value: Any, path: str, budget: int, base: int = 0) -> Any:
        """*value* in at most about *budget* bytes; *base* is the offset it starts at."""
        if size_of(value) <= budget:
            return value
        if isinstance(value, Mapping):
            return self._object(cast("Mapping[str, Any]", value), path, budget, base)
        if isinstance(value, str):
            kept = value.encode("utf-8", "surrogatepass")[: max(budget - 2, 0)]
            text = kept.decode("utf-8", "ignore")
            # Quotes and line breaks take two bytes in JSON.
            while size_of(text) > budget and text:
                text = text[: len(text) * 9 // 10]
            self._omit(path, base + len(text), base + len(value))
            return text
        if isinstance(value, Sequence):
            return self._list(cast("Sequence[Any]", value), path, budget, base)
        return value

    def _list(self, value: Sequence[Any], path: str, budget: int, base: int) -> list[Any]:
        kept: list[Any] = []
        used = 2
        for item in value:
            used += size_of(item) + 1
            if used > budget:
                break
            kept.append(item)
        if not kept and value:
            # One item alone is too large: shorten it, so that reading on makes progress.
            kept.append(self.fit(value[0], _join(path, base), budget))
        if len(kept) < len(value):
            self._omit(path, base + len(kept), base + len(value))
        return kept

    def _object(
        self, value: Mapping[str, Any], path: str, budget: int, base: int
    ) -> dict[str, Any]:
        sizes = {key: size_of(item) + size_of(str(key)) + 2 for key, item in value.items()}
        # Small fields stay whole, the large ones share what is left.
        share, left, open_ = budget, budget - 2, len(sizes)
        for size in sorted(sizes.values()):
            share = left // open_
            if size > share:
                break
            left, open_ = left - size, open_ - 1
        kept: dict[str, Any] = {}
        if share >= _MIN_SHARE_BYTES:
            for key, item in value.items():
                room = share - size_of(str(key)) - 2
                kept[key] = item if sizes[key] <= share else self.fit(item, _join(path, key), room)
            return kept
        # Too many fields for that (a map keyed by activity or case): the first ones, whole.
        used = 2
        for key, item in value.items():
            used += sizes[key]
            if used > budget:
                break
            kept[key] = item
        if not kept and value:
            key = next(iter(value))
            kept[key] = self.fit(value[key], _join(path, key), budget - size_of(str(key)) - 4)
        self._omit(path, base + len(kept), base + len(value))
        return kept


def _resolve(obj: Any, path: str) -> Any:
    value = obj
    for raw in path.strip("/").split("/"):
        key = raw.replace("~1", "/").replace("~0", "~")
        try:
            if isinstance(value, Mapping):
                value = cast("Mapping[str, Any]", value)[key]
            elif isinstance(value, list):
                value = cast("list[Any]", value)[int(key)]
            else:
                raise KeyError(key)
        except (KeyError, IndexError, ValueError) as exc:
            known = (
                ", ".join(list(cast("Mapping[str, Any]", value))[:20])
                if isinstance(value, Mapping)
                else ""
            )
            hint = f" Known here: {known}." if known else ""
            raise tool_error(CODE_INVALID, f"No '{key}' in path '{path}'.{hint}") from exc
    return value


def _part(obj: Any, path: str, offset: int) -> dict[str, Any]:
    value = _resolve(obj, path) if path else obj
    if isinstance(value, Mapping):
        rest: Any = dict(list(cast("Mapping[str, Any]", value).items())[offset:])
    elif isinstance(value, str | list):
        rest = value[offset:]
    else:
        rest = value
    return {"path": path, "offset": offset, "value": rest}


def cap(
    obj: Any,
    *,
    path: str | None = None,
    offset: int = 0,
    hint: str = NARROW,
    limit: int = MAX_OUTPUT_BYTES,
) -> Any:
    """*obj*, or the part at *path* from *offset*, in at most ``limit`` bytes.

    ``hint`` tells the reader how to get the rest; ``CONTINUE`` is for a tool that takes
    ``path`` and ``offset``.
    """
    offset = max(0, offset)
    path = (path or "").strip("/")
    part = bool(path or offset)
    if part:
        obj = _part(obj, path, offset)
    if size_of(obj) <= limit:
        return obj
    budget = limit - _RESERVED_BYTES
    while True:
        fitter = _Fitter()
        if part:
            value = fitter.fit(obj["value"], path, budget, offset)
            body: dict[str, Any] = {**obj, "value": value}
        else:
            fitted = fitter.fit(obj, "", budget)
            body = fitted if isinstance(fitted, dict) else {"items": fitted}
        out = {
            **body,
            "truncated": True,
            "omitted": fitter.omitted,
            "hint": CONTINUE if part else hint,
        }
        over = size_of(out) - limit
        if over <= 0 or budget <= _MIN_SHARE_BYTES:
            return out
        budget = max(_MIN_SHARE_BYTES, budget - over - 200)


def fit_items(items: Sequence[Any]) -> list[Any]:
    """The leading *items* that fit on one page, at least one: a page that ends early goes
    on at its own cursor, so nothing has to be marked as left out."""
    kept: list[Any] = []
    used = 0
    for item in items:
        used += size_of(item) + 1
        if kept and used > MAX_OUTPUT_BYTES - _RESERVED_BYTES:
            break
        kept.append(item)
    return kept
