// Text shown in the demo's terminal and editor scenes. Commands and outputs are the real ones
// (captured from this repo); long outputs are cut down to their key lines.
import devnav from "../cursor/devnav.json";
import studio from "../cursor/studio.json";
import settings from "../cursor/settings.json";
import modules from "../cursor/modules.json";
import complexity from "../cursor/complexity.json";
import ai from "../cursor/ai.json";
import pot from "../cursor/pot.json";
import cv4cdd from "../cursor/cv4cdd.json";
import dashboard from "../cursor/dashboard.json";

export const CURSORS: Record<string, number[][]> = {devnav, studio, settings, modules, complexity, ai, pot, cv4cdd, dashboard};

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
  push: [
    {cmd: "make test ID=activity_summary && make validate", at: 0.4, out: ["3 passed in 0.50s", "19/19 module(s) valid."]},
    {cmd: "git add modules/activity_summary", at: 4.6},
    {cmd: "git commit -m \"Add Activity summary module\"", at: 6.2},
    {cmd: "git push -u origin add-activity-summary", at: 8.2},
    {cmd: "gh pr create --fill", at: 10.0, out: ["https://github.com/Process-Science-Community/MATE/pull/…"]},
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
  backend: [
    {file: "manifest.yaml", tab: 1, lines: MANIFEST, from: 0, to: 6, hl: [[12, 16, 0.8], [17, 23, 3]] as [number, number, number][]},
    {file: "module.py", tab: 2, lines: MODULE, from: 6, to: 99, hl: [[5, 8, 6.6], [18, 22, 8.6]] as [number, number, number][]},
  ],
  settings: [
    {file: "manifest.yaml", tab: 1, lines: MANIFEST, from: 0, to: 5, hl: [[17, 23, 1.2]] as [number, number, number][]},
    {file: "module.py", tab: 2, lines: MODULE, from: 5, to: 99, hl: [[6, 6, 5.8], [8, 8, 6.8]] as [number, number, number][]},
  ],
};
