#!/usr/bin/env node
/**
 * Fails when a responsive class used in a module's panel or widget is missing
 * from the compiled CSS. A class Tailwind did not scan has no style and raises
 * no error anywhere, so a broken `@source` in globals.css goes unnoticed.
 */
import { readFileSync, readdirSync, existsSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const tailwind = require("@tailwindcss/postcss");
const postcss = createRequire(require.resolve("@tailwindcss/postcss"))("postcss");

const WEB_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const REPO_ROOT = resolve(WEB_ROOT, "..", "..");
const MODULES_DIR = join(REPO_ROOT, "modules");
const cssFile = join(WEB_ROOT, "app", "globals.css");

const { css } = await postcss([tailwind({ base: WEB_ROOT })]).process(readFileSync(cssFile, "utf8"), { from: cssFile });
const compiled = css.replaceAll("\\", "");

const missing = [];
let checked = 0;
for (const id of readdirSync(MODULES_DIR)) {
  for (const part of ["panel", "widgets"]) {
    const dir = join(MODULES_DIR, id, part);
    if (!existsSync(dir)) continue;
    for (const file of readdirSync(dir, { recursive: true })) {
      if (!file.endsWith(".tsx")) continue;
      const source = readFileSync(join(dir, file), "utf8");
      for (const cls of new Set(source.match(/(?<![\w-])(?:sm|md|lg|xl):[a-z][\w.%[\](),/-]*/g))) {
        checked += 1;
        if (!compiled.includes(`.${cls}`)) missing.push(`${relative(REPO_ROOT, join(dir, file))}: ${cls}`);
      }
    }
  }
}

if (missing.length || !checked) {
  console.error(`Module classes without CSS (check the @source lines in app/globals.css):\n${missing.join("\n") || "none found to check"}`);
  process.exit(1);
}
console.log(`module CSS: ${checked} responsive classes compiled`);
