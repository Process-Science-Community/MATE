"""Module activity_summary: TODO - say what this module computes."""

from __future__ import annotations

from typing import Any

from mate.sdk import Module, ModuleContext, job, route


class ActivitySummaryModule(Module):
    id = "activity_summary"

    @route.get("/summary")
    async def summary(self, ctx: ModuleContext, top: int = 10) -> dict[str, Any]:
        """The `top` busiest activities. Backs the `summary` dataset (a table); `top` is
        its `params_schema` param, set by the `controls` card in layout.json. Computed
        live: the platform clears no cache on filter or log edits for a module without
        precompute, so reading /recount's cache here would serve stale counts."""
        rows = await self._activity_counts(ctx)
        return {"rows": rows[:top]}

    @route.post("/recount")
    @job(progress=True, title="Activity summary - recount")
    async def recount(self, ctx: ModuleContext) -> None:
        """A job example: runs on the job queue and reports progress."""
        await ctx.progress.update(0.0, "Counting activities")
        rows = await self._activity_counts(ctx)
        await ctx.cache.set("summary", {"rows": rows})
        ctx.logger.info("activity_summary.recount.done", activities=len(rows))
        await ctx.progress.update(1.0, "Done")

    async def _activity_counts(self, ctx: ModuleContext) -> list[dict[str, Any]]:
        async with ctx.event_log as log:
            rows = await log.duckdb_fetch(
                "SELECT activity, COUNT(*) AS events, COUNT(DISTINCT case_id) AS cases "
                "FROM events GROUP BY activity ORDER BY events DESC, activity"
            )
        return [{"activity": a, "events": int(e), "cases": int(c)} for a, e, c in rows]
