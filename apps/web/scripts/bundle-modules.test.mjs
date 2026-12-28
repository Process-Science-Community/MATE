// A panel split at its `import()` calls: `node --test scripts/bundle-modules.test.mjs`.
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

test("a lazy import is fetched on demand and shares module state with the panel", async () => {
  const dir = mkdtempSync(join(tmpdir(), "mate-bundle-"));
  try {
    const panel = join(dir, "demo", "panel");
    mkdirSync(panel, { recursive: true });
    writeFileSync(join(dir, "demo", "manifest.yaml"), "id: demo\nfrontend:\n  panel: ./panel/index.ts\n");
    writeFileSync(join(panel, "store.ts"), "export const store = { n: 0 };\n");
    writeFileSync(
      join(panel, "heavy.ts"),
      'import { useState } from "react";\nimport { store } from "./store";\n' +
        'export default () => [useState(0), ++store.n, "HEAVY"];\n',
    );
    writeFileSync(
      join(panel, "index.ts"),
      'import { store } from "./store";\nexport const read = () => store.n;\n' +
        'export const load = () => import("./heavy");\nexport default function Panel() {}\n',
    );
    execFileSync("node", [join(import.meta.dirname, "bundle-modules.mjs")], {
      env: { ...process.env, FF_MODULES_DIR: dir, MODULES_ONLY: "" },
    });

    const dist = join(dir, "demo", ".dist");
    const text = (file) => readFileSync(join(dist, file), "utf8");
    assert.ok(!text("panel.js").includes("HEAVY"));
    assert.ok(readdirSync(dist).some((f) => /^panel-[A-Z0-9]{8}\.js$/.test(f)));

    const fetched = [];
    const run = (file) => {
      const mod = { exports: {} };
      new Function("module", "exports", "require", text(file))(mod, mod.exports, require);
      return mod.exports;
    };
    const require = Object.assign((id) => ({ react: { useState: () => "host" } })[id], {
      chunk: async (file) => (fetched.push(file), run(file)),
    });
    const { load, read, default: Panel } = run("panel.js");
    assert.equal(typeof Panel, "function");
    assert.deepEqual(fetched, []);
    assert.deepEqual((await load()).default(), ["host", 1, "HEAVY"]);
    assert.equal(read(), 1);
    await load();
    assert.equal(new Set(fetched).size, fetched.length);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
