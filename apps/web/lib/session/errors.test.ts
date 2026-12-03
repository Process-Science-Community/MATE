/**
 * "Auth unknown" must be recognised across module copies. Next bundles each route
 * separately, so the process-wide store (on globalThis) throws errors built from one
 * bundle's copy of errors.ts while auth.ts / server-auth.ts / refresh.ts check them
 * with another. Found driving `make lite` with SESSION_STORE=pg: an `instanceof`
 * check failed there and a database blip went down the bug path instead.
 */
import { expect, test, vi } from "vitest";

async function freshCopy(): Promise<typeof import("./errors")> {
  vi.resetModules();
  return import("./errors");
}

test("errors thrown by another bundle's copy of the store still read as 'store unavailable'", async () => {
  const storeCopy = await freshCopy();
  const callerCopy = await freshCopy();
  expect(storeCopy.StoreUnavailableError).not.toBe(callerCopy.StoreUnavailableError);

  const commitFailure = new storeCopy.RefreshCommitError({ accessToken: "AT-2" }, 3);
  expect(callerCopy.isStoreUnavailable(new storeCopy.StoreUnavailableError())).toBe(true);
  expect(callerCopy.isStoreUnavailable(new storeCopy.SessionKeyUnavailableError(7))).toBe(true);
  expect(callerCopy.isStoreUnavailable(commitFailure)).toBe(true);
  expect(callerCopy.isRefreshCommitError(commitFailure)).toBe(true);

  // ...and nothing else does: a bug must not pass for an outage.
  expect(callerCopy.isStoreUnavailable(new Error("relation \"web_sessions\" does not exist"))).toBe(false);
  expect(callerCopy.isStoreUnavailable(Object.assign(new Error("x"), { code: "42P01" }))).toBe(false);
  expect(callerCopy.isRefreshCommitError(new storeCopy.StoreUnavailableError())).toBe(false);
});
