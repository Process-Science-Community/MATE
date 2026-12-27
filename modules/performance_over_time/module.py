"""Performance over time - how the performance KPIs evolve.

Slices the event log along time (whole cases grouped by start time), runs the
vendored performance KPIs (:mod:`perf_core`) on each slice, and returns a
per-slice metric series the panel plots as a line (x = time, y = a chosen KPI).

Routes
------
GET ``/timeseries`` - slice + compute the series for a chosen mode/params
(cached, offloaded to a worker thread).

Precompute
----------
``log.imported`` warms the default view (calendar / auto granularity) so the
first panel open is instant.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from mate.sdk import Module, ModuleContext, job, on_event, route

from .slicing import compute_timeseries

_MODES = ("absolute", "calendar", "sliding")


# ── Cache helpers (mirrors complexity / performance pattern) ─────────────────


async def _cached_or_compute(ctx: ModuleContext, key: str, compute: Any) -> dict[str, Any]:
    if await ctx.cache.is_current(key):
        cached = await ctx.cache.get(key)
        if cached is not None:
            return cached
    result = await compute()
    await ctx.cache.set(key, result)
    return result


def _int_config(ctx: ModuleContext, key: str, default: int) -> int:
    try:
        return int(ctx.config.get(key, default))
    except (TypeError, ValueError):
        return default


def _cache_key(
    mode: str,
    *,
    min_cases: int,
    slices: int | None = None,
    granularity: str | None = None,
    window: float | None = None,
    step: float | None = None,
) -> str:
    """Deterministic cache key so route + precompute + guidance agree."""
    if mode == "absolute":
        return f"ts_absolute_n{slices}_m{min_cases}"
    if mode == "sliding":
        return f"ts_sliding_w{window}_s{step}_m{min_cases}"
    return f"ts_calendar_{granularity}_m{min_cases}"


def _default_key(ctx: ModuleContext) -> str:
    return _cache_key(
        "calendar",
        min_cases=_int_config(ctx, "min_cases_per_slice", 1),
        granularity="auto",
    )


# Up to this many events a thread of the API is quicker than a process of its own. Above it
# the computation, pure Python for seconds, would slow every other request down.
_THREAD_MAX_EVENTS = 50_000
_LOG_COLUMNS = ["case_id", "activity", "timestamp"]


async def _run(ctx: ModuleContext, worker: Any, columns: list[str], *args: Any) -> dict[str, Any]:
    """``worker(log, columns, *args)``, where ``log`` is a frame or the path of a Parquet file."""
    async with ctx.event_log as log:
        rows = await log.duckdb_fetch("SELECT COUNT(*) FROM events")
        if rows[0][0] <= _THREAD_MAX_EVENTS:
            return await asyncio.to_thread(
                worker, await log.pandas(columns=columns), columns, *args
            )
        path, is_temp = await log.materialize_parquet()
    try:
        return await ctx.run_in_process(worker, path, columns, *args)
    finally:
        if is_temp:
            await asyncio.to_thread(os.remove, path)


def _frame(log: Any, columns: list[str]) -> Any:
    if not isinstance(log, str):
        return log
    import pandas as pd
    import pyarrow.parquet as pq

    present = pq.read_schema(log).names
    return pd.read_parquet(log, columns=[c for c in columns if c in present])


def _timeseries_worker(
    log: Any, columns: list[str], mode: str, params: dict[str, Any], min_cases: int
) -> dict[str, Any]:
    return compute_timeseries(_frame(log, columns), mode, params, min_cases=min_cases)


# ── Module ───────────────────────────────────────────────────────────────────


class PerformanceOverTimeModule(Module):
    id = "performance_over_time"

    guidance_system_prompt = (
        "You are a process-mining analyst interpreting how performance metrics "
        "evolve over the lifetime of a process. Each point is a time slice - "
        "whole cases grouped by their start time. Read the series for trends, "
        "spikes, and regime shifts in cycle time (avg / median / p90 / p95), "
        "throughput, and lead time. Reference specific slice labels and values, "
        "and distinguish genuine drift from thin slices (low n_cases). Suggest "
        "concrete next steps when relevant."
    )

    async def guidance_payload(self, ctx: ModuleContext) -> dict[str, Any] | None:
        key = _default_key(ctx)
        if not await ctx.cache.exists(key):
            return None
        series = await ctx.cache.get(key)
        if not isinstance(series, dict):
            return None
        # Slim each point to the headline KPIs so the LLM gets the trajectory
        # without every metric per slice.
        headline = (
            "avg_cycle_time_s",
            "median_cycle_time_s",
            "p90_cycle_time_s",
            "p95_cycle_time_s",
            "throughput_cases_per_day",
            "lead_time_s",
        )
        slim_slices = []
        for point in series.get("slices", []):
            metrics = point.get("metrics")
            slim_metrics = (
                {k: metrics.get(k) for k in headline} if isinstance(metrics, dict) else None
            )
            slim_slices.append(
                {
                    "label": point.get("label"),
                    "n_cases": point.get("n_cases"),
                    "n_events": point.get("n_events"),
                    "metrics": slim_metrics,
                }
            )
        return {
            "mode": series.get("mode"),
            "params": series.get("params"),
            "metric_keys": series.get("metric_keys"),
            "slices": slim_slices,
        }

    @route.get("/timeseries")
    async def timeseries(
        self,
        ctx: ModuleContext,
        mode: str = "calendar",
        slices: int = 0,
        granularity: str = "auto",
        window: float = 30.0,
        step: float = 7.0,
    ) -> dict[str, Any]:
        mode = mode if mode in _MODES else "calendar"
        min_cases = _int_config(ctx, "min_cases_per_slice", 1)

        if mode == "absolute":
            n = slices if slices and slices > 0 else _int_config(ctx, "default_slices", 50)
            params: dict[str, Any] = {"slices": n}
            key = _cache_key("absolute", min_cases=min_cases, slices=n)
        elif mode == "sliding":
            params = {"window": float(window), "step": float(step)}
            key = _cache_key("sliding", min_cases=min_cases, window=float(window), step=float(step))
        else:
            params = {"granularity": granularity}
            key = _cache_key("calendar", min_cases=min_cases, granularity=granularity)

        async def _compute() -> dict[str, Any]:
            return await _run(ctx, _timeseries_worker, _LOG_COLUMNS, mode, params, min_cases)

        return await _cached_or_compute(ctx, key, _compute)

    @on_event("log.imported")
    @job(progress=True, title="Performance over time - precompute")
    async def precompute(self, ctx: ModuleContext, payload: dict[str, Any]) -> None:
        await ctx.progress.update(0.0, "Loading log")
        min_cases = _int_config(ctx, "min_cases_per_slice", 1)
        async with ctx.event_log as log:
            df = await log.pandas(columns=_LOG_COLUMNS)
        await ctx.progress.update(0.4, "Slicing & computing")
        result = await asyncio.to_thread(
            compute_timeseries,
            df,
            "calendar",
            {"granularity": "auto"},
            min_cases=min_cases,
        )
        await ctx.progress.update(0.95, "Caching")
        await ctx.cache.set(_default_key(ctx), result)
        await ctx.progress.update(1.0, "Done")
