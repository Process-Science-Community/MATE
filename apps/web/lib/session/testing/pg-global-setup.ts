/**
 * Global setup of the `pg` vitest project (`pnpm test:pg`, docs/k8s/ha/05-web.md §6).
 *
 * Builds one template database per run with the api's real `alembic upgrade head`
 * (so the stores are tested against the schema production migrates to, not a copy
 * of its DDL); each test file clones it (pg.ts) and drops its clone. Needs
 * MATE_TEST_PG_URL (`bash scripts/ci/pg_up.sh` prints one) and fails without it:
 * this project is only ever run on purpose, never skipped.
 */
import { execFileSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import path from "node:path";
import { fileURLToPath } from "node:url";
import postgres from "postgres";
import type { TestProject } from "vitest/node";

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../../..");

declare module "vitest" {
  export interface ProvidedContext {
    pgServerUrl: string;
    pgTemplate: string;
  }
}

export function databaseUrl(serverUrl: string, database: string, scheme = "postgresql"): string {
  const u = new URL(serverUrl);
  u.pathname = `/${database}`;
  return `${scheme}:${u.href.slice(u.protocol.length)}`;
}

export default async function setup(project: TestProject): Promise<() => Promise<void>> {
  const serverUrl = process.env.MATE_TEST_PG_URL;
  if (!serverUrl) {
    throw new Error(
      "pnpm test:pg needs MATE_TEST_PG_URL (a Postgres 16 server; `bash scripts/ci/pg_up.sh` starts one and prints its DSN)",
    );
  }
  const admin = postgres(serverUrl, { max: 1, onnotice: () => {} });
  const template = `mate_web_tpl_${randomBytes(6).toString("hex")}`;
  await admin.unsafe(`CREATE DATABASE ${template}`);
  try {
    execFileSync(
      "uv",
      ["run", "--extra", "dev", "python", "-m", "alembic", "-c", "apps/api/alembic.ini", "upgrade", "head"],
      {
        cwd: REPO,
        env: { ...process.env, DATABASE_URL: databaseUrl(serverUrl, template, "postgresql+asyncpg") },
        stdio: ["ignore", "ignore", "pipe"],
        timeout: 300_000,
      },
    );
  } catch (e) {
    const stderr = (e as { stderr?: Buffer }).stderr?.toString() ?? "";
    await admin.unsafe(`DROP DATABASE IF EXISTS ${template} WITH (FORCE)`);
    await admin.end();
    throw new Error(`alembic upgrade head failed for the web pg tests:\n${stderr.slice(-4000)}`);
  }
  await admin.unsafe(`ALTER DATABASE ${template} WITH IS_TEMPLATE true ALLOW_CONNECTIONS false`);
  project.provide("pgServerUrl", serverUrl);
  project.provide("pgTemplate", template);

  return async () => {
    await admin.unsafe(`ALTER DATABASE ${template} WITH IS_TEMPLATE false`);
    await admin.unsafe(`DROP DATABASE IF EXISTS ${template} WITH (FORCE)`);
    await admin.end();
  };
}
