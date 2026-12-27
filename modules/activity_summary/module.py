"""Module activity_summary: events and cases per activity, busiest first."""

from __future__ import annotations

from typing import Any

from mate.sdk import Module, ModuleContext, route


class ActivitySummaryModule(Module):
    id = "activity_summary"

    @route.get("/summary")
    async def summary(self, ctx: ModuleContext, top: int = 10) -> dict[str, Any]:
        """The `top` busiest activities. Backs the `summary` output (a table); `top` is
        its `params_schema` param, set by the `controls` card in layout.json. Computed
        live: it is one grouped query, cheaper than keeping a cache right."""
        rows = await self._activity_counts(ctx)
        return {"rows": rows[:top]}

    async def _activity_counts(self, ctx: ModuleContext) -> list[dict[str, Any]]:
        async with ctx.event_log as log:
            rows = await log.duckdb_fetch(
                "SELECT activity, COUNT(*) AS events, COUNT(DISTINCT case_id) AS cases "
                "FROM events GROUP BY activity ORDER BY events DESC, activity"
            )
        return [{"activity": a, "events": int(e), "cases": int(c)} for a, e, c in rows]
