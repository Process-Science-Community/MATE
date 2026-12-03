/**
 * Web unit tests (docs/k8s/ha/05-web.md, step W0).
 *
 *   pnpm test      every `*.test.ts` except the Postgres-backed ones (web CI lane)
 *   pnpm test:pg   only `*.pg.test.ts` (needs MATE_TEST_PG_URL; the pg lane, W1)
 *
 * Playwright specs (`e2e/*.spec.ts`) are a different runner and never match.
 */
import { fileURLToPath } from "node:url";
import { configDefaults, defineConfig } from "vitest/config";

const PG_TESTS = "**/*.pg.test.ts";

export default defineConfig({
  resolve: {
    alias: { "@": fileURLToPath(new URL(".", import.meta.url)) },
  },
  test: {
    environment: "node",
    // next-auth imports `next/server` without an extension, which Node's ESM
    // resolver rejects (next has no `exports` map); let Vite resolve it instead.
    server: { deps: { inline: ["next-auth"] } },
    projects: [
      {
        extends: true,
        test: {
          name: "unit",
          include: ["**/*.test.ts"],
          exclude: [...configDefaults.exclude, ".next/**", PG_TESTS],
        },
      },
      {
        extends: true,
        test: {
          name: "pg",
          include: [PG_TESTS],
          // Migrated template DB per run (fails without MATE_TEST_PG_URL; never skips).
          globalSetup: ["lib/session/testing/pg-global-setup.ts"],
          exclude: [...configDefaults.exclude, ".next/**"],
        },
      },
    ],
  },
});
