/**
 * Sealing contract of stored sessions (docs/k8s/ha/05-web.md §3.3).
 */
import { randomBytes } from "node:crypto";
import type { JWT } from "next-auth/jwt";
import { describe, expect, test } from "vitest";
import { fileModeKeyRing, open, parseKeyRing, seal, sidHash } from "./crypto";
import { SessionKeyUnavailableError } from "./errors";

const k = () => randomBytes(32).toString("base64");
const TOKEN: JWT = { sub: "user-1", accessToken: "at", refreshToken: "rt", sid: "a".repeat(64) };

describe("seal/open", () => {
  test("round trip; the first key seals, every listed key opens", () => {
    const oldRing = parseKeyRing(`1:${k()}`);
    const rotated = parseKeyRing(`2:${k()},1:${oldRing.byId.get(1)!.toString("base64")}`);
    const hash = sidHash("a".repeat(64));

    const sealedOld = seal(oldRing, hash, TOKEN);
    expect(sealedOld.keyId).toBe(1);
    // After `new,old` is deployed, rows sealed under the old key still open...
    expect(open(rotated, sealedOld.keyId, hash, sealedOld.ct)).toEqual(TOKEN);
    // ...and new rows use the new key.
    const sealedNew = seal(rotated, hash, TOKEN);
    expect(sealedNew.keyId).toBe(2);
    expect(open(rotated, 2, hash, sealedNew.ct)).toEqual(TOKEN);
    // A fresh nonce per seal: the same token never yields the same ciphertext.
    expect(seal(rotated, hash, TOKEN).ct.equals(sealedNew.ct)).toBe(false);
  });

  test("a ciphertext moved to another session does not open (AAD binds sid_hash and key id)", () => {
    const ring = parseKeyRing(`1:${k()}`);
    const victim = seal(ring, sidHash("a".repeat(64)), TOKEN);
    // An attacker with table write access copies user A's token_ct into their own row.
    expect(open(ring, 1, sidHash("b".repeat(64)), victim.ct)).toBeNull();
  });

  test("an unknown key id raises SessionKeyUnavailableError, never 'no session'", () => {
    const sealer = parseKeyRing(`7:${k()}`);
    const reader = parseKeyRing(`1:${k()}`); // pod rolled out without key 7
    const hash = sidHash("a".repeat(64));
    const { keyId, ct } = seal(sealer, hash, TOKEN);
    expect(() => open(reader, keyId, hash, ct)).toThrow(SessionKeyUnavailableError);
  });

  test("a tampered tag or body reads as no session", () => {
    const ring = parseKeyRing(`1:${k()}`);
    const hash = sidHash("a".repeat(64));
    const { ct } = seal(ring, hash, TOKEN);
    const badTag = Buffer.from(ct);
    badTag[badTag.length - 1] ^= 0x01;
    expect(open(ring, 1, hash, badTag)).toBeNull();
    const badBody = Buffer.from(ct);
    badBody[12] ^= 0x01;
    expect(open(ring, 1, hash, badBody)).toBeNull();
    expect(open(ring, 1, hash, ct.subarray(0, 20))).toBeNull();
  });
});

describe("key configuration", () => {
  test.each([
    ["", /no key/],
    ["1", /<kid>:<base64>/],
    [`0:${k()}`, /1\.\.32767/],
    [`32768:${k()}`, /1\.\.32767/],
    [`x:${k()}`, /1\.\.32767/],
    [`1:${randomBytes(16).toString("base64")}`, /32 bytes/],
    [`1:${k()},1:${k()}`, /listed twice/],
  ])("rejects %j", (spec, message) => {
    expect(() => parseKeyRing(spec)).toThrow(message);
  });

  test("file mode derives a stable kid-0 key from AUTH_SECRET", () => {
    const a = fileModeKeyRing("secret-one");
    const hash = sidHash("a".repeat(64));
    const { keyId, ct } = seal(a, hash, TOKEN);
    expect(keyId).toBe(0);
    // Another process with the same AUTH_SECRET opens it; a different secret does not.
    expect(open(fileModeKeyRing("secret-one"), 0, hash, ct)).toEqual(TOKEN);
    expect(open(fileModeKeyRing("secret-two"), 0, hash, ct)).toBeNull();
  });
});
