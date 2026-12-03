/**
 * Build identity (docs/k8s/ha/05-web.md, step W5).
 */
import { expect, test } from "vitest";
import { buildIdentity } from "./build-identity";

test("an untagged build gets Next's generated id, not an empty BUILD_ID", () => {
  const env: Record<string, string | undefined> = {};
  const identity = buildIdentity(env);
  // `next build` sets NEXT_DEPLOYMENT_ID = deploymentId || "" before it asks for
  // the build id; an empty BUILD_ID makes the server refuse to start.
  env.NEXT_DEPLOYMENT_ID = "";
  expect(identity.generateBuildId()).toBeNull();
  expect(identity.deploymentId).toBeUndefined();
  expect(buildIdentity({ NEXT_DEPLOYMENT_ID: "" }).generateBuildId()).toBeNull();
});

test("a tagged build uses the git SHA as build id and deployment id", () => {
  const identity = buildIdentity({ NEXT_DEPLOYMENT_ID: "abc1234" });
  expect(identity.generateBuildId()).toBe("abc1234");
  expect(identity.deploymentId).toBe("abc1234");
});
