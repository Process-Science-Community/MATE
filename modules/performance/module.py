"""Performance - KPIs, bottlenecks, performance DFG, cycle time distribution.

DuckDB aggregates the events; only a log with start timestamps goes through pm4py, which
measures its performance graph from end to start. Each result is cached under
``data/module_results/{log_id}/performance/{key}.json`` and invalidated
when the events.parquet mtime advances.
"""

from __future__ import annotations

import asyncio
from typing import Any

from mate.sdk import Module, ModuleContext, route

from .compute import (
    CYCLE_HISTOGRAM_SQL,
    DFG_EDGES_SQL,
    DFG_ENDS_SQL,
    HAS_START_TIMESTAMP_SQL,
    KPI_SQL,
    PER_ACTIVITY_FREQ_SQL,
    SOJOURN_HISTOGRAM_SQL,
    SOJOURN_SQL,
    START_TIMESTAMP,
    VARIANTS_SQL,
    compute_throughput_per_day,
    detect_bottlenecks,
    dfg_payload,
    log_spaced_histogram,
    sojourn_stats,
)


async def _cached_or_compute(ctx: ModuleContext, key: str, compute: Any) -> dict[str, Any]:
    if await ctx.cache.is_current(key):
        cached = await ctx.cache.get(key)
        if cached is not None:
            return cached
    result = await compute()
    await ctx.cache.set(key, result)
    return result


def _interval_dfg(df: Any) -> dict[str, Any]:
    """The graph of a log whose events have a start and an end: pm4py orders them by start
    and measures from the end of one to the start of the next."""
    import pm4py

    renamed = df.rename(
        columns={
            "case_id": "case:concept:name",
            "activity": "concept:name",
            "timestamp": "time:timestamp",
        }
    )
    perf_dfg, start, end = pm4py.discover_performance_dfg(renamed)
    freq_dfg, _, _ = pm4py.discover_dfg(renamed)
    payload = dfg_payload(
        [(src, tgt, freq, 0) for (src, tgt), freq in freq_dfg.items()],
        [
            (kind, activity, count, None)
            for kind, counts in (("start", start), ("end", end))
            for activity, count in counts.items()
        ],
    )
    payload["edges"] = [
        {
            "id": f"{src}__{tgt}",
            "source": src,
            "target": tgt,
            "frequency": int(freq_dfg.get((src, tgt), 0)),
            "performance_seconds": float(perf["mean"] if isinstance(perf, dict) else perf),
        }
        for (src, tgt), perf in perf_dfg.items()
    ]
    return payload


class PerformanceModule(Module):
    id = "performance"

    guidance_system_prompt = (
        "You are a process-mining analyst interpreting performance KPIs and "
        "bottleneck rankings for an event log. Cite specific activity names, "
        "cycle-time numbers, and share-of-time percentages. Distinguish "
        "between high-frequency slow steps (volume issue) and rare slow steps "
        "(outliers). Suggest concrete next steps when relevant."
    )

    async def guidance_payload(self, ctx: ModuleContext) -> dict[str, Any] | None:
        if not await ctx.cache.exists("kpis"):
            return None
        kpis = await ctx.cache.get("kpis")
        bottlenecks = (
            await ctx.cache.get("bottlenecks") if await ctx.cache.exists("bottlenecks") else None
        )
        # Trim the heavy histograms - the LLM only needs ranking + numbers.
        slim_bottlenecks: list[dict[str, Any]] = []
        if isinstance(bottlenecks, dict):
            for item in bottlenecks.get("items", [])[:10]:
                slim_bottlenecks.append(
                    {
                        k: item.get(k)
                        for k in (
                            "rank",
                            "activity",
                            "frequency",
                            "avg_sojourn_s",
                            "p90_sojourn_s",
                            "share_of_total_time",
                        )
                    }
                )
        return {
            "summary": (kpis or {}).get("summary"),
            "top_activities_by_frequency": sorted(
                (kpis or {}).get("per_activity", []),
                key=lambda a: a.get("frequency", 0),
                reverse=True,
            )[:10],
            "bottlenecks": slim_bottlenecks,
        }

    @route.get("/kpis")
    async def kpis(self, ctx: ModuleContext) -> dict[str, Any]:
        async def _compute() -> dict[str, Any]:
            async with ctx.event_log as log:
                kpi_rows = await log.duckdb_fetch(KPI_SQL)
                variants_rows = await log.duckdb_fetch(VARIANTS_SQL)
                freq_rows = await log.duckdb_fetch(PER_ACTIVITY_FREQ_SQL)
                sojourn_rows = await log.duckdb_fetch(SOJOURN_SQL)

            (
                cases,
                events,
                avg_cycle,
                median_cycle,
                p90_cycle,
                p95_cycle,
                min_cycle,
                max_cycle,
                earliest,
                latest,
            ) = kpi_rows[0]

            variants = int(variants_rows[0][0]) if variants_rows else 0
            throughput_per_day = compute_throughput_per_day(int(cases or 0), earliest, latest)

            per_activity_payload = [
                {
                    "activity": a["activity"],
                    "frequency": a["frequency"],
                    "avg_sojourn_s": a["avg_sojourn_s"],
                    "p90_sojourn_s": a["p90_sojourn_s"],
                }
                for a in sojourn_stats(sojourn_rows, freq_rows)
            ]

            return {
                "kind": "kpis",
                "summary": {
                    "cases": int(cases or 0),
                    "events": int(events or 0),
                    "variants": variants,
                    "avg_cycle_time_s": float(avg_cycle or 0.0),
                    "median_cycle_time_s": float(median_cycle or 0.0),
                    "p90_cycle_time_s": float(p90_cycle or 0.0),
                    "p95_cycle_time_s": float(p95_cycle or 0.0),
                    "min_cycle_time_s": float(min_cycle or 0.0),
                    "max_cycle_time_s": float(max_cycle or 0.0),
                    "throughput_cases_per_day": float(throughput_per_day),
                    "lead_time_s": float(avg_cycle or 0.0),
                },
                "per_activity": per_activity_payload,
            }

        return await _cached_or_compute(ctx, "kpis", _compute)

    @route.get("/bottlenecks")
    async def bottlenecks(self, ctx: ModuleContext) -> dict[str, Any]:
        async def _compute() -> dict[str, Any]:
            async with ctx.event_log as log:
                freq_rows = await log.duckdb_fetch(PER_ACTIVITY_FREQ_SQL)
                sojourn_rows = await log.duckdb_fetch(SOJOURN_SQL)
                histogram_rows = await log.duckdb_fetch(SOJOURN_HISTOGRAM_SQL)

            stats = sojourn_stats(sojourn_rows, freq_rows)
            total_time = sum(a["avg_sojourn_s"] * a["frequency"] for a in stats) or 1.0
            flagged = detect_bottlenecks(stats)

            items = []
            for rank, item in enumerate(flagged, start=1):
                items.append(
                    {
                        "rank": rank,
                        "activity": item["activity"],
                        "frequency": item["frequency"],
                        "avg_sojourn_s": item["avg_sojourn_s"],
                        "p90_sojourn_s": item["p90_sojourn_s"],
                        "share_of_total_time": (item["avg_sojourn_s"] * item["frequency"])
                        / total_time,
                        "histogram": log_spaced_histogram(item, histogram_rows),
                    }
                )

            return {"kind": "bottlenecks", "items": items}

        return await _cached_or_compute(ctx, "bottlenecks", _compute)

    @route.get("/dfg-performance")
    async def dfg_performance(self, ctx: ModuleContext) -> dict[str, Any]:
        async def _compute() -> dict[str, Any]:
            async with ctx.event_log as log:
                if not await log.duckdb_fetch(HAS_START_TIMESTAMP_SQL):
                    return dfg_payload(
                        await log.duckdb_fetch(DFG_EDGES_SQL),
                        await log.duckdb_fetch(DFG_ENDS_SQL),
                    )
                df = await log.pandas(columns=["case_id", "activity", "timestamp", START_TIMESTAMP])
            return await asyncio.to_thread(_interval_dfg, df)

        return await _cached_or_compute(ctx, "dfg_performance", _compute)

    @route.get("/cycle-time-distribution")
    async def cycle_time_distribution(self, ctx: ModuleContext) -> dict[str, Any]:
        async def _compute() -> dict[str, Any]:
            async with ctx.event_log as log:
                rows = await log.duckdb_fetch(CYCLE_HISTOGRAM_SQL)
                kpi_rows = await log.duckdb_fetch(KPI_SQL)

            (
                _cases,
                _events,
                avg_cycle,
                median_cycle,
                p90_cycle,
                p95_cycle,
                min_cycle,
                max_cycle,
                _earliest,
                _latest,
            ) = kpi_rows[0]

            buckets = [
                {
                    "bucket": int(r[0]),
                    "count": int(r[1]),
                    "bucket_min": float(r[2] or 0.0),
                    "bucket_max": float(r[3] or 0.0),
                }
                for r in rows
            ]

            return {
                "kind": "cycle_time_distribution",
                "buckets": buckets,
                "stats": {
                    "avg_cycle_time_s": float(avg_cycle or 0.0),
                    "median_cycle_time_s": float(median_cycle or 0.0),
                    "p90_cycle_time_s": float(p90_cycle or 0.0),
                    "p95_cycle_time_s": float(p95_cycle or 0.0),
                    "min_cycle_time_s": float(min_cycle or 0.0),
                    "max_cycle_time_s": float(max_cycle or 0.0),
                },
            }

        return await _cached_or_compute(ctx, "cycle_time_distribution", _compute)
