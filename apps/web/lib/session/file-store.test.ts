/**
 * File session store (single-host compose): sealed at rest, legacy files migrated,
 * and the write model holds (docs/k8s/ha/05-web.md §3.3-3.4).
 */
import { randomBytes } from "node:crypto";
import { promises as fs } from "node:fs";
import os from "node:os";
import path from "node:path";
import type { JWT } from "next-auth/jwt";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { type KeyRing, fileModeKeyRing, open, sidHash } from "./crypto";
import { FileSessionStore } from "./file-store";
import { createSessionStore } from "./index";

const SID = "a".repeat(64);
const OTHER = "b".repeat(64);
const TOKEN: JWT = { sub: "user-1", accessToken: "AT-SECRET", refreshToken: "RT-SECRET", sid: SID };
const DAY = 24 * 60 * 60;

let dir: string;
let store: FileSessionStore;
let keys: KeyRing;

beforeEach(async () => {
  dir = await fs.mkdtemp(path.join(os.tmpdir(), "mate-session-"));
  keys = fileModeKeyRing(randomBytes(32).toString("hex"));
  store = new FileSessionStore({ dir, keys });
});

afterEach(async () => {
  vi.restoreAllMocks();
  await fs.rm(dir, { recursive: true, force: true });
});

test("a legacy plaintext session is read once and re-sealed on disk", async () => {
  // The format the pre-W2 lib/session-store.ts wrote: Keycloak tokens in clear text.
  const exp = Date.now() + 3600_000;
  await fs.writeFile(path.join(dir, `${SID}.json`), JSON.stringify({ token: TOKEN, exp }));

  const first = await store.read(SID);
  expect(first?.token).toEqual(TOKEN);
  expect(first?.expiresAtMs).toBe(exp);

  const onDisk = await fs.readFile(path.join(dir, `${SID}.json`), "utf8");
  expect(onDisk).not.toContain("AT-SECRET");
  expect(onDisk).not.toContain("RT-SECRET");
  expect(JSON.parse(onDisk)).toMatchObject({ v: 2, key_id: 0, exp });
  // The re-sealed file is the session from now on.
  expect((await store.read(SID))?.token).toEqual(TOKEN);
});

test("a sealed file copied under another sid does not open", async () => {
  await store.create(SID, TOKEN, DAY);
  await fs.copyFile(path.join(dir, `${SID}.json`), path.join(dir, `${OTHER}.json`));
  expect(await store.read(OTHER)).toBeNull();
  expect((await store.read(SID))?.token).toEqual(TOKEN);
});

test("touch never resurrects a deleted session", async () => {
  await store.create(SID, TOKEN, 60);
  await store.delete(SID);
  await store.touch(SID, DAY);
  expect(await store.read(SID)).toBeNull();
  await expect(fs.readdir(dir)).resolves.toEqual([]);
});

test("a touch during a refresh never writes the old token over the new one", async () => {
  await store.create(SID, TOKEN, 60); // old enough to be touched
  const refreshed: JWT = { ...TOKEN, accessToken: "AT-NEW", refreshToken: "RT-NEW" };
  let release!: () => void;
  const gate = new Promise<void>((r) => (release = r));
  let started!: () => void;
  const inLock = new Promise<void>((r) => (started = r));

  const refresh = store.withRefreshLock(SID, async (cur, commit) => {
    expect(cur?.token).toEqual(TOKEN);
    started();
    await gate; // Keycloak round trip
    await commit(refreshed);
  });
  await inLock;
  // Make the bad interleaving certain instead of likely: the touch may read only
  // before the commit, and a write of the old token may land only after it.
  let touchRead!: () => void;
  const readDone = new Promise<void>((r) => (touchRead = r));
  const realRead = fs.readFile.bind(fs);
  vi.spyOn(fs, "readFile").mockImplementation(async (...args: Parameters<typeof fs.readFile>) => {
    const out = await realRead(...args);
    touchRead();
    return out;
  });
  const realWrite = fs.writeFile.bind(fs);
  vi.spyOn(fs, "writeFile").mockImplementation(async (...args: Parameters<typeof fs.writeFile>) => {
    const body = JSON.parse(String(args[1])) as { key_id: number; ct: string };
    const sealed = open(keys, body.key_id, sidHash(SID), Buffer.from(body.ct, "base64"));
    if (sealed?.accessToken === TOKEN.accessToken) await refresh; // the old token
    return realWrite(...args);
  });
  const touch = store.touch(SID, DAY);
  await Promise.race([touch, readDone]); // serialised: the touch skips and returns
  release();
  await Promise.all([refresh, touch]);

  expect((await store.read(SID))?.token).toEqual(refreshed);
});

test("a logout during a refresh's Keycloak call is not undone by the refresh's commit", async () => {
  await store.create(SID, TOKEN, DAY);
  let release!: () => void;
  const keycloak = new Promise<void>((r) => (release = r));
  let started!: () => void;
  const inLock = new Promise<void>((r) => (started = r));
  const refresh = store.withRefreshLock(SID, async (cur, commit) => {
    started();
    await keycloak;
    await commit({ ...cur!.token, accessToken: "AT-NEW" });
  });
  await inLock;
  const logout = store.delete(SID);
  release();
  await Promise.all([refresh, logout]);

  expect(await store.read(SID)).toBeNull();
  await expect(fs.readdir(dir)).resolves.toEqual([]);
});

test("a logout between a touch's read and its write is not undone by the touch", async () => {
  await store.create(SID, TOKEN, 60); // old enough to be touched
  // Hold the touch right after it has read the file, then log out.
  let readDone!: () => void;
  const touchHasRead = new Promise<void>((r) => (readDone = r));
  let resume!: () => void;
  const resumeTouch = new Promise<void>((r) => (resume = r));
  const realRead = fs.readFile.bind(fs);
  vi.spyOn(fs, "readFile").mockImplementationOnce(async (...args: Parameters<typeof fs.readFile>) => {
    const out = await realRead(...args);
    readDone();
    await resumeTouch;
    return out;
  });
  const touch = store.touch(SID, DAY);
  await touchHasRead;
  const logout = store.delete(SID);
  resume();
  await Promise.all([touch, logout]);

  expect(await store.read(SID)).toBeNull();
  await expect(fs.readdir(dir)).resolves.toEqual([]);
});

test("adding SESSION_ENCRYPTION_KEYS keeps file sessions sealed under AUTH_SECRET, and re-seals them", async () => {
  const authSecret = randomBytes(32).toString("hex");
  const before = createSessionStore({ SESSION_STORE_DIR: dir, AUTH_SECRET: authSecret });
  await before!.create(SID, TOKEN, 60);
  const file = path.join(dir, `${SID}.json`);
  expect(JSON.parse(await fs.readFile(file, "utf8"))).toMatchObject({ key_id: 0 });

  // The step 05-web.md §3.10 requires before the pg cutover: explicit keys appear.
  const after = createSessionStore({
    SESSION_STORE_DIR: dir,
    AUTH_SECRET: authSecret,
    SESSION_ENCRYPTION_KEYS: `7:${randomBytes(32).toString("base64")}`,
  }) as FileSessionStore;
  expect((await after.read(SID))?.token).toEqual(TOKEN);

  await after.touch(SID, DAY); // next write re-seals under the active (explicit) key
  expect(JSON.parse(await fs.readFile(file, "utf8"))).toMatchObject({ key_id: 7 });
  expect((await after.read(SID))?.token).toEqual(TOKEN);
  await after.create(OTHER, TOKEN, DAY);
  expect(JSON.parse(await fs.readFile(path.join(dir, `${OTHER}.json`), "utf8"))).toMatchObject({
    key_id: 7,
  });
});

test("sweep deletes only sessions expired more than an hour ago", async () => {
  const write = (sid: string, exp: number) =>
    fs.writeFile(path.join(dir, `${sid}.json`), JSON.stringify({ v: 2, key_id: 0, ct: "", exp }));
  await write("c".repeat(64), Date.now() - 2 * 3600_000);
  await write("d".repeat(64), Date.now() - 10 * 60_000); // expired, but within the grace hour
  await store.create(SID, TOKEN, DAY);
  expect(await store.sweepExpired(100, 10)).toBe(1);
  expect((await fs.readdir(dir)).sort()).toEqual([`${SID}.json`, `${"d".repeat(64)}.json`]);
});
