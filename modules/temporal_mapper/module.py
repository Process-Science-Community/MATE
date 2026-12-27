"""MATE adapter for the standalone Temporal Mapper core."""

import asyncio
from typing import Any, Literal

from fastapi import HTTPException, Query

from mate.sdk import Module, ModuleContext, route

from .core import compute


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
        """A parameter left out uses the log's dataset setting (`config_schema`)."""

        def setting(value: Any, key: str, default: Any) -> Any:
            return value if value is not None else ctx.config.get(key, default)

        async with ctx.event_log as log:
            events = await log.pandas(columns=["case_id", "activity", "timestamp"])
        try:
            return await asyncio.to_thread(
                compute,
                events,
                setting(time_unit, "time_unit", "day"),
                setting(similarity_threshold, "similarity_threshold", 0.85),
                setting(method, "method", "hclust"),
                setting(temporal_edges, "temporal_edges", "consecutive"),
                setting(loop_size, "loop_size", 2),
                setting(pca_enabled, "pca_enabled", False),
                setting(pca_variance, "pca_variance", 95),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
