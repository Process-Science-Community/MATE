"""MATE adapter for the standalone Temporal Mapper core."""

import asyncio
from typing import Any, Literal

from fastapi import HTTPException, Query

from mate.sdk import Module, ModuleContext, route

from .core import compute

# What decides the map, and what a log without its own settings gets.
_DEFAULTS: dict[str, Any] = {
    "time_unit": "day",
    "similarity_threshold": 0.85,
    "method": "hclust",
    "temporal_edges": "consecutive",
    "loop_size": 2,
    "pca_enabled": False,
    "pca_variance": 95,
}
# The first version that stored a map. Raise it when `compute` returns something else.
_STORED_SINCE = "0.2.3"


def _settings(ctx: ModuleContext, asked: dict[str, Any] | None = None) -> dict[str, Any]:
    """The log's dataset settings (`config_schema`), with what a request asked for instead."""
    asked = asked or {}
    return {
        key: asked[key] if asked.get(key) is not None else ctx.config.get(key, default)
        for key, default in _DEFAULTS.items()
    }


class TemporalMapperModule(Module):
    id = "temporal_mapper"

    @route.get("/graph")
    async def graph(
        self,
        ctx: ModuleContext,
        time_unit: Literal["day", "week", "month", "year"] | None = None,
        similarity_threshold: float | None = Query(None, ge=0, le=1),
        method: Literal["hclust", "heuristic"] | None = None,
        temporal_edges: Literal["consecutive", "adjacent"] | None = None,
        loop_size: int | None = Query(None, ge=1, le=20),
        pca_enabled: bool | None = None,
        pca_variance: float | None = Query(None, ge=0, le=100),
    ) -> dict:
        """A parameter left out uses the log's dataset setting."""
        own = _settings(ctx)
        used = _settings(
            ctx,
            {
                "time_unit": time_unit,
                "similarity_threshold": similarity_threshold,
                "method": method,
                "temporal_edges": temporal_edges,
                "loop_size": loop_size,
                "pca_enabled": pca_enabled,
                "pca_variance": pca_variance,
            },
        )
        async with ctx.event_log as log:
            events = await log.pandas(columns=["case_id", "activity", "timestamp"])
        try:
            result = await asyncio.to_thread(compute, events, *used.values())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        # Only the map of the log's own settings: a reader of a shared log who tries others
        # must not replace it, and the settings recorded with it are the ones it was made with.
        if used == own:
            await ctx.cache.set("map", {"settings": used, "result": result})
        return result

    @route.get("/map")
    async def stored_map(self, ctx: ModuleContext) -> dict | None:
        """The last map of this log, if its data and its settings are still the same."""
        if not await ctx.cache.is_current("map", since=_STORED_SINCE):
            return None
        stored = await ctx.cache.get("map")
        return stored["result"] if stored["settings"] == _settings(ctx) else None
