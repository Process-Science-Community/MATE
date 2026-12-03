/**
 * Build identity (docs/k8s/ha/05-web.md, step W5).
 *
 * Runs under plain Node until the web test harness (W0) lands:
 *   node --test --experimental-strip-types apps/web/lib/build-identity.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

type BuildIdentityModule = typeof import("./build-identity");
const url = new URL("./build-identity.ts", import.meta.url).href;
const load = (): Promise<BuildIdentityModule> => import(url) as Promise<BuildIdentityModule>;

test("an untagged build gets Next's generated id, not an empty BUILD_ID", async () => {
  const { buildIdentity } = await load();
  const env: Record<string, string | undefined> = {};
  const identity = buildIdentity(env);
  // `next build` sets NEXT_DEPLOYMENT_ID = deploymentId || "" before it asks for
  // the build id; an empty BUILD_ID makes the server refuse to start.
  env.NEXT_DEPLOYMENT_ID = "";
  assert.equal(identity.generateBuildId(), null);
  assert.equal(identity.deploymentId, undefined);
  assert.equal(buildIdentity({ NEXT_DEPLOYMENT_ID: "" }).generateBuildId(), null);
});

test("a tagged build uses the git SHA as build id and deployment id", async () => {
  const { buildIdentity } = await load();
  const identity = buildIdentity({ NEXT_DEPLOYMENT_ID: "abc1234" });
  assert.equal(identity.generateBuildId(), "abc1234");
  assert.equal(identity.deploymentId, "abc1234");
});
