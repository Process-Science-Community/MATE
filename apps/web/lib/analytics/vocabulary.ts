/**
 * The only names the usage log may contain (besides the event names in `events.ts`).
 *
 * The browser sends nothing else, and the server drops anything else
 * (`services/usage_vocabulary.json`, which has to hold the same words).
 * `scripts/check-usage-vocabulary.mjs` compares them with each other and with the app: a
 * new `data-track-name`, `data-tour` or page folder is added in both places.
 */

/** `data-track-name`, `data-tour` and `data-ui-group` values. */
export const ELEMENT_NAMES: ReadonlySet<string> = new Set([
  "import-log",
  "log-stats",
  "module-grid",
  "nav-processes",
  "tracking-notice-off",
  "tracking-notice-on",
]);

/** Folders of the app's own page addresses. */
export const PATH_SEGMENTS: ReadonlySet<string> = new Set([
  "about",
  "activities",
  "admin",
  "ai",
  "api",
  "controls",
  "dashboards",
  "datasets",
  "dev",
  "export",
  "general",
  "import",
  "imprint",
  "jobs",
  "legal",
  "login",
  "logout",
  "logs",
  "modules",
  "overview",
  "privacy",
  "processes",
  "profile",
  "settings",
  "studio",
  "system",
  "teams",
  "users",
  "variants",
  "watched",
]);
