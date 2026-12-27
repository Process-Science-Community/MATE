#!/usr/bin/env node
/**
 * Fails when the usage log would lose a name. Browser and server both drop every word that
 * is not in their list (that is what keeps user content out), so a new event name,
 * `data-track-name` or page folder that is missing in one of them is not recorded and
 * raises no error anywhere.
 */
import { readFileSync, readdirSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const WEB_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const JSON_FILE = resolve(WEB_ROOT, "../api/src/mate/api/services/usage_vocabulary.json");
const read = (path) => readFileSync(join(WEB_ROOT, path), "utf8");
const problems = [];

const server = JSON.parse(readFileSync(JSON_FILE, "utf8"));

function setIn(source, name) {
  const block = source.match(new RegExp(`${name}[^=]*= new Set\\(\\[([^\\]]*)\\]`));
  if (!block) throw new Error(`${name} not found in lib/analytics/vocabulary.ts`);
  return [...block[1].matchAll(/"([^"]+)"/g)].map((m) => m[1]);
}

function compare(what, browser, api) {
  for (const word of browser) if (!api.includes(word)) problems.push(`${what} "${word}": missing in usage_vocabulary.json`);
  for (const word of api) if (!browser.includes(word)) problems.push(`${what} "${word}": missing in apps/web/lib/analytics`);
}

const vocabulary = read("lib/analytics/vocabulary.ts");
const elements = setIn(vocabulary, "ELEMENT_NAMES");
const segments = setIn(vocabulary, "PATH_SEGMENTS");
const events = [...read("lib/analytics/events.ts").matchAll(/^\s+[A-Z_]+: "([a-z_]+)"/gm)].map((m) => m[1]);
compare("event name", events, server.event_names);
compare("element name", elements, server.element_names);
compare("page folder", segments, server.path_segments);

// Names the app gives its elements, as `x="name"` or `x={condition ? "name" : …}`. Computed
// ones (`module-${id}`) are not recorded: the address a click leads to says the same.
for (const dir of ["app", "components"]) {
  for (const file of readdirSync(join(WEB_ROOT, dir), { recursive: true })) {
    if (!file.endsWith(".tsx")) continue;
    const source = read(join(dir, file));
    for (const [, literal, choice] of source.matchAll(/data-(?:track-name|tour|ui-group)=(?:"([^"]*)"|\{([^}]*)\})/g)) {
      const names = literal ? [literal] : [...choice.matchAll(/[?:]\s*"([^"]+)"/g)].map((m) => m[1]);
      for (const name of names) {
        if (!elements.includes(name)) problems.push(`${dir}/${file}: element name "${name}" is not in the vocabulary`);
      }
    }
  }
}

// Page folders. Route groups "(x)" are not in the address; "[id]" is a value.
for (const entry of readdirSync(join(WEB_ROOT, "app"), { recursive: true })) {
  if (!/(^|\/)page\.tsx$/.test(entry)) continue;
  for (const segment of dirname(entry).split("/")) {
    if (segment === "." || /^[([]/.test(segment)) continue;
    if (!segments.includes(segment)) problems.push(`app/${entry}: page folder "${segment}" is not in the vocabulary`);
  }
}

if (events.length === 0) problems.push("no event names found in lib/analytics/events.ts");
if (problems.length) {
  console.error(`check-usage-vocabulary: ${[...new Set(problems)].join("\n  ")}`);
  process.exit(1);
}
console.log(`check-usage-vocabulary: ${events.length} events, ${elements.length} elements, ${segments.length} page folders agree`);
