/**
 * Sealing of stored sessions (docs/k8s/ha/05-web.md §3.3).
 *
 * AES-256-GCM, a fresh 12-byte nonce per seal, layout `nonce || ct || tag`.
 * AAD = "mate.web_session.v1" || u16be(key_id) || sid_hash, so a ciphertext only
 * opens for the session (and key id) it was sealed for: copying another user's
 * row into your own fails the tag check.
 *
 * SESSION_ENCRYPTION_KEYS="<kid>:<base64 32 bytes>[,<kid>:<b64>...]": the first
 * entry seals, every entry opens (zero-downtime rotation: deploy `new,old`, then
 * `new` after the session TTL + pending-write age).
 */
import { createCipheriv, createDecipheriv, createHash, hkdfSync, randomBytes } from "node:crypto";
import type { JWT } from "next-auth/jwt";
import { SessionKeyUnavailableError } from "./errors";

const AAD_PREFIX = Buffer.from("mate.web_session.v1", "utf8");
const NONCE_BYTES = 12;
const TAG_BYTES = 16;
const KEY_BYTES = 32;
const MAX_KID = 32767;

export interface KeyRing {
  /** Seals new data. */
  readonly active: { readonly id: number; readonly key: Buffer };
  /** Opens data sealed under any listed id (the active one included). */
  readonly byId: ReadonlyMap<number, Buffer>;
}

export interface Sealed {
  keyId: number;
  ct: Buffer;
}

/** Parse SESSION_ENCRYPTION_KEYS. Throws on any malformed entry: a typo must stop
 *  the pod at startup, not seal sessions with a wrong key. */
export function parseKeyRing(spec: string): KeyRing {
  const byId = new Map<number, Buffer>();
  let active: KeyRing["active"] | null = null;
  for (const raw of spec.split(",")) {
    const entry = raw.trim();
    if (!entry) continue;
    const colon = entry.indexOf(":");
    if (colon <= 0) throw new Error(`SESSION_ENCRYPTION_KEYS: entry must be <kid>:<base64>`);
    const idText = entry.slice(0, colon);
    const id = Number(idText);
    if (!/^\d+$/.test(idText) || !Number.isInteger(id) || id < 1 || id > MAX_KID) {
      throw new Error(`SESSION_ENCRYPTION_KEYS: key id must be an integer 1..${MAX_KID}`);
    }
    const key = Buffer.from(entry.slice(colon + 1), "base64");
    if (key.length !== KEY_BYTES) {
      throw new Error(`SESSION_ENCRYPTION_KEYS: key ${id} must be ${KEY_BYTES} bytes of base64`);
    }
    if (byId.has(id)) throw new Error(`SESSION_ENCRYPTION_KEYS: key id ${id} listed twice`);
    byId.set(id, key);
    active ??= { id, key };
  }
  if (!active) throw new Error("SESSION_ENCRYPTION_KEYS: no key");
  return { active, byId };
}

/** File mode without SESSION_ENCRYPTION_KEYS: one key derived from AUTH_SECRET, kid 0. */
export function fileModeKeyRing(authSecret: string): KeyRing {
  if (!authSecret) throw new Error("file session store needs SESSION_ENCRYPTION_KEYS or AUTH_SECRET");
  const key = Buffer.from(
    hkdfSync("sha256", authSecret, "mate.web_session.file", "v1", KEY_BYTES),
  );
  return { active: { id: 0, key }, byId: new Map([[0, key]]) };
}

/** The file store's ring. Without SESSION_ENCRYPTION_KEYS: the AUTH_SECRET-derived
 *  kid 0 seals. With them: the first listed key seals, and kid 0 (when AUTH_SECRET
 *  is set) stays decrypt-only, so files sealed before the keys were configured
 *  still open and are re-sealed under the new key on their next write. kid 0 is
 *  never the active key once explicit keys exist. */
export function fileStoreKeyRing(spec: string | undefined, authSecret: string | undefined): KeyRing {
  if (!spec) return fileModeKeyRing(authSecret ?? "");
  const ring = parseKeyRing(spec);
  if (!authSecret) return ring;
  const legacy = fileModeKeyRing(authSecret).active.key;
  return { active: ring.active, byId: new Map([...ring.byId, [0, legacy]]) };
}

/** sha256(utf8(sid)): the only form of the sid that is ever stored. */
export function sidHash(sid: string): Buffer {
  return createHash("sha256").update(sid, "utf8").digest();
}

function aad(keyId: number, hash: Buffer): Buffer {
  const kid = Buffer.alloc(2);
  kid.writeUInt16BE(keyId);
  return Buffer.concat([AAD_PREFIX, kid, hash]);
}

export function seal(ring: KeyRing, hash: Buffer, token: JWT): Sealed {
  const { id, key } = ring.active;
  const nonce = randomBytes(NONCE_BYTES);
  const cipher = createCipheriv("aes-256-gcm", key, nonce);
  cipher.setAAD(aad(id, hash));
  const body = cipher.update(JSON.stringify({ v: 1, token }), "utf8");
  const ct = Buffer.concat([nonce, body, cipher.final(), cipher.getAuthTag()]);
  return { keyId: id, ct };
}

/**
 * Open a sealed token. Throws SessionKeyUnavailableError for a key id this ring
 * lacks (config problem, never "logged out"); returns null for a failed tag or a
 * malformed payload under a known key (tampered or corrupt: no session).
 */
export function open(ring: KeyRing, keyId: number, hash: Buffer, ct: Buffer): JWT | null {
  const key = ring.byId.get(keyId);
  if (!key) throw new SessionKeyUnavailableError(keyId);
  if (ct.length < NONCE_BYTES + TAG_BYTES) return null;
  const nonce = ct.subarray(0, NONCE_BYTES);
  const tag = ct.subarray(ct.length - TAG_BYTES);
  const body = ct.subarray(NONCE_BYTES, ct.length - TAG_BYTES);
  let plain: string;
  try {
    const decipher = createDecipheriv("aes-256-gcm", key, nonce);
    decipher.setAAD(aad(keyId, hash));
    decipher.setAuthTag(tag);
    plain = Buffer.concat([decipher.update(body), decipher.final()]).toString("utf8");
  } catch {
    return null;
  }
  try {
    const parsed = JSON.parse(plain) as { v?: unknown; token?: unknown };
    if (parsed.v !== 1 || typeof parsed.token !== "object" || parsed.token === null) return null;
    return parsed.token as JWT;
  } catch {
    return null;
  }
}
