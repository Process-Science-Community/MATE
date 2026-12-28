// The numbers a panel draws, without a browser: `node --test scripts/panel-data.test.mjs`.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { build } from "esbuild";

const web = join(import.meta.dirname, "..");

async function load(file) {
  const { outputFiles } = await build({
    absWorkingDir: web, // its tsconfig resolves `@/`
    entryPoints: [file],
    bundle: true,
    write: false,
    format: "esm",
  });
  return import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].contents).toString("base64")}`);
}

const chart = await load("components/module-panel/plugin-chart-data.ts");
const drift = await load("components/module-panel/drift-bands.ts");

test("a gap in a plugin's chart is a gap, not 0", () => {
  assert.deepEqual(
    chart.pointsOf({ type: "scatter", x: [1, 2, null, 4], y: [5, null, 6, "7"] }),
    [{ x: 1, y: 5 }, { x: 2, y: null }, { x: 4, y: 7 }],
  );
  const { rows } = chart.barRows([{ type: "bar", x: ["a", "b"], y: [null, 2] }], { step: 1, stacked: false });
  assert.deepEqual(rows, [{ __x: "a", s0: null }, { __x: "b", s0: 2 }]);
});

test("an axis or labels a plugin left out are counted", () => {
  assert.deepEqual(chart.pointsOf({ y: [3, 4, 5, 6] }, 2), [{ x: 0, y: 3 }, { x: 2, y: 5 }]);
  assert.deepEqual(chart.pointsOf({ type: "bar", orientation: "h", x: [3, 4] }), [{ x: 0, y: 3 }, { x: 1, y: 4 }]);
  assert.deepEqual(chart.pieSlices({ type: "pie", values: [3, null, 4] }), [{ name: "0", value: 3 }, { name: "2", value: 4 }]);
  assert.deepEqual(chart.pieSlices({ type: "pie", labels: ["a", "b", "a"] }), [{ name: "a", value: 2 }, { name: "b", value: 1 }]);
});

test("a histogram bins numbers despite a gap, loses none, and caps text values", () => {
  const counted = (rows) => rows.reduce((n, r) => n + r.s0, 0);
  const numbers = Array.from({ length: 50_000 }, (_, i) => i / 1e7);
  const binned = chart.barRows([{ type: "histogram", x: [...numbers, null] }], { step: 1, stacked: false });
  assert.equal(binned.rows.length, 30);
  assert.equal(counted(binned.rows), 50_000);
  assert.equal(binned.cut, null);

  const ids = ["often", "often", ...Array.from({ length: 1_000 }, (_, i) => `case ${i}`)];
  const capped = chart.barRows([{ type: "histogram", x: ids }], { step: 1, stacked: false });
  assert.deepEqual(capped.rows[0], { __x: "often", s0: 2 });
  assert.deepEqual(capped.cut, { shown: 50, of: 1_001 });
});

test("a drift is named only for the slices it lies in, and shaded at least one slice wide", () => {
  const slices = ["01", "02", "03"].map((m) => ({ start: `2024-${m}-01T00:00:00`, end: `2024-${m}-28T00:00:00` }));
  const at = (from, to) => drift.driftBands(slices, [{ type: "sudden", start_timestamp: from, end_timestamp: to }])[0];
  const single = at("2024-02-05T00:00:00", "2024-02-06T00:00:00");
  assert.deepEqual(single, { type: "sudden", first: 1, last: 1 });
  assert.deepEqual(drift.shadedRange(single, 3), [1, 2]);
  const last = at("2024-03-05T00:00:00", "2024-03-06T00:00:00");
  assert.deepEqual([last.first, last.last, ...drift.shadedRange(last, 3)], [2, 2, 1, 2]);
  assert.equal(at("2025-01-01T00:00:00", "2025-01-02T00:00:00"), undefined);
});

test("the TypeScript SDK names every platform path a panel may import", () => {
  const index = readFileSync(join(web, "../../packages/module-sdk-ts/src/index.ts"), "utf8");
  const paths = JSON.parse(readFileSync(join(web, "lib/runtime-externals.json"), "utf8"));
  assert.deepEqual(paths.filter((p) => p.startsWith("@/") && !index.includes(`from "${p}"`)), []);
});
