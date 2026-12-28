"""The route uses the log's dataset settings for every parameter the request omits."""

from __future__ import annotations

from typing import Any

import pytest
from modules.temporal_mapper import module as tm

from mate.sdk.testing import MemoryCache

# FastAPI resolves `Query(None)`; a direct call has to pass the None itself.
UNSET = dict.fromkeys(("similarity_threshold", "loop_size", "pca_variance"))


class _Log:
    async def __aenter__(self) -> _Log:
        return self

    async def __aexit__(self, *exc: object) -> None: ...

    async def pandas(self, columns: list[str] | None = None) -> str:
        return "events"


class _Ctx:
    event_log = _Log()

    def __init__(self) -> None:
        self.cache = MemoryCache()
        self.config = {"time_unit": "week", "similarity_threshold": 0.5, "pca_enabled": True}


@pytest.mark.asyncio
async def test_graph_prefers_request_then_log_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(tm, "compute", lambda *args: seen.append(args) or {})
    module = tm.TemporalMapperModule()

    await module.graph(_Ctx(), **UNSET)
    await module.graph(_Ctx(), **UNSET | {"similarity_threshold": 0.0}, pca_enabled=False)

    assert seen[0] == ("events", "week", 0.5, "hclust", "consecutive", 2, True, 95)
    assert seen[1] == ("events", "week", 0.0, "hclust", "consecutive", 2, False, 95)


@pytest.mark.asyncio
async def test_the_last_map_comes_back_until_the_data_or_the_settings_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tm, "compute", lambda _events, unit, *_rest: {"unit": unit})
    module, ctx = tm.TemporalMapperModule(), _Ctx()
    assert await module.stored_map(ctx) is None

    await module.graph(ctx, **UNSET)
    # Settings tried without saving them, as on a shared log, leave the log's map alone.
    await module.graph(ctx, time_unit="year", **UNSET)
    assert await module.stored_map(ctx) == {"unit": "week"}

    ctx.config["loop_size"] = 5
    assert await module.stored_map(ctx) is None
    del ctx.config["loop_size"]
    ctx.cache.outdated.add("map")
    assert await module.stored_map(ctx) is None
