// Text shown in the demo's terminal and editor scenes. Commands and outputs are the real ones
// (captured from this repo); long outputs are cut down to their key lines.
import library from "../cursor/library.json";
import studio from "../cursor/studio.json";
import settings from "../cursor/settings.json";
import complexity from "../cursor/complexity.json";
import pot from "../cursor/pot.json";
import cv4cdd from "../cursor/cv4cdd.json";
import temporal from "../cursor/temporal.json";
import pr from "../cursor/pr.json";
import ai from "../cursor/ai.json";

export const CURSORS: Record<string, number[][]> = {library, studio, settings, complexity, pot, cv4cdd, temporal, pr, ai};

export const TERMINALS: Record<string, {cmd: string; out?: string[]; at: number; cwd?: string}[]> = {
  setup: [
    {cwd: "~", cmd: "git clone https://github.com/Process-Science-Community/MATE.git", out: ["Cloning into 'MATE'..."], at: 0.5},
    {cwd: "~", cmd: "cd MATE", at: 3.5},
    {cmd: "make install", at: 4.2},
    {cmd: "make lite", at: 5.3, out: [
      "lite: waiting for the API on http://127.0.0.1:8000/health", "",
      "  MATE lite is up",
      "  ---------------------------------------------------------------",
      "  Web          http://localhost:3000   (demo login, admin)",
      "  Studio       http://localhost:3000/dev",
      "  API          http://localhost:8000   (docs: /docs)",
    ]},
  ],
  scaffold: [
    {cmd: "make new ID=activity_summary", at: 0.5, out: [
      "created modules/activity_summary",
      "next: fill in the TODOs, then `make test ID=activity_summary` and `make validate`.",
    ]},
    {cmd: "find modules/activity_summary -type f", at: 4.4, out: [
      "modules/activity_summary/HOW_TO_USE.md",
      "modules/activity_summary/layout.json",
      "modules/activity_summary/manifest.yaml",
      "modules/activity_summary/module.py",
      "modules/activity_summary/tests/test_activity_summary.py",
    ]},
  ],
  test: [
    {cmd: "make test ID=activity_summary", at: 0.6, out: [
      "modules/activity_summary/tests/test_activity_summary.py ...   [100%]",
      "============== 3 passed in 0.50s ==============",
    ]},
    {cmd: "make validate", at: 3.6, out: ["ok   activity_summary", "ok   actor_performance", "...", "19/19 module(s) valid."]},
  ],
  push: [
    {cmd: "git switch -c add-activity-summary", at: 0.5},
    {cmd: "git add modules/activity_summary", at: 2.1},
    {cmd: "git commit -m \"Add Activity summary module\"", at: 3.6},
    {cmd: "git push -u origin add-activity-summary", at: 5.6},
    {cmd: "gh pr create --fill", at: 7.4},
  ],
};

const MANIFEST = [
  "id: activity_summary",
  "name: \"Activity summary\"",
  "description: Shows how often each activity occurs and in how many cases, busiest first.",
  "license: MIT",
  "source:",
  "  - title: \"Your paper\"",
  "    url: https://doi.org/…",
  "",
  "requirements:",
  "  event_log:",
  "    required_columns: [case_id, activity, timestamp]",
  "",
  "datasets:",
  "  - id: summary",
  "    title: Activity summary",
  "    shape: table",
  "    route: /summary",
  "    params_schema:",
  "      properties:",
  "        top:",
  "          type: integer",
  "          title: Top activities",
  "          default: 10",
  "          ui: {widget: slider}",
];

const MODULE = [
  "from mate.sdk import Module, ModuleContext, job, route",
  "",
  "class ActivitySummaryModule(Module):",
  "    id = \"activity_summary\"",
  "",
  "    @route.get(\"/summary\")",
  "    async def summary(self, ctx: ModuleContext, top: int = 10) -> dict[str, Any]:",
  "        rows = await self._activity_counts(ctx)",
  "        return {\"rows\": rows[:top]}",
  "",
  "    @route.post(\"/recount\")",
  "    @job(progress=True, title=\"Activity summary - recount\")",
  "    async def recount(self, ctx: ModuleContext) -> None:",
  "        await ctx.progress.update(0.0, \"Counting activities\")",
  "        rows = await self._activity_counts(ctx)",
  "        await ctx.cache.set(\"summary\", {\"rows\": rows})",
  "        await ctx.progress.update(1.0, \"Done\")",
  "",
  "    async def _activity_counts(self, ctx: ModuleContext) -> list[dict[str, Any]]:",
  "        async with ctx.event_log as log:",
  "            rows = await log.duckdb_fetch(",
  "                \"SELECT activity, COUNT(*) AS events, COUNT(DISTINCT case_id) AS cases \"",
  "                \"FROM events GROUP BY activity ORDER BY events DESC, activity\")",
];

// [firstLine, lastLine, secondsIntoScene] highlight bands
export const CODE = {
  code: [
    {file: "manifest.yaml", tab: 1, lines: MANIFEST, from: 0, to: 10.5, hl: [[4, 6, 3.5], [8, 10, 6], [12, 16, 8]] as [number, number, number][]},
    {file: "module.py", tab: 2, lines: MODULE, from: 10.5, to: 99, hl: [[5, 8, 13], [10, 16, 15.5], [19, 22, 18]] as [number, number, number][]},
  ],
  settings: [
    {file: "manifest.yaml", tab: 1, lines: MANIFEST, from: 0, to: 5, hl: [[17, 23, 1.2]] as [number, number, number][]},
    {file: "module.py", tab: 2, lines: MODULE, from: 5, to: 99, hl: [[6, 6, 5.8], [8, 8, 6.8]] as [number, number, number][]},
  ],
};
