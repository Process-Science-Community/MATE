"use client";

/**
 * Live-update stream client (job lifecycle + log-import toasts/drawer).
 *
 * Transport is **Server-Sent Events over `fetch`**, despite the historical
 * `ws` filename – which is kept because `@/lib/ws` is a published module-SDK
 * import alias (see `runtime-externals.json`). Production sits behind a proxy
 * chain (uni edge proxy → Caddy → api) that carries HTTP streaming
 * transparently but drops WS upgrades – the handshake reaches the API as a
 * plain GET and 404s – so the old WebSocket bus silently died in prod. SSE
 * rides the same path Mate AI streaming already uses (`/api/v1/ai/chat`).
 *
 * `subscribeBus` opens `GET /api/v1/events?topic=…` (one per session) for
 * topic-filtered fan-out. `subscribeJob` opens `GET /api/v1/jobs/{id}/stream`
 * for high-frequency progress on a focused job.
 *
 * Auth is the standard `Authorization: Bearer` header (via `rawFetch`), so –
 * unlike the old WS client – the token no longer rides in the URL where it
 * leaked into the API access logs. A `401` that `rawFetch` answered by signing
 * the user out (session confirmed dead) ends the stream; any other `401` is
 * "auth unknown" (store or Keycloak outage) and retries. Both reconnect with full-jitter
 * exponential backoff (capped at 8s) so a transient blip never breaks the
 * pipeline and the clients of a restarting pod don't reconnect in lockstep.
 *
 * Replay (docs/k8s/ha/03-bus.md §3.6, §4.5): durable frames carry
 * `id: <epoch>:<n>`. The last id seen per stream path is kept at module level
 * (so a close + re-subscribe of the same path resumes too) and sent back as
 * `Last-Event-ID`; the server replays what was missed. When it cannot, it
 * answers `event: reset` and the subscriber re-hydrates via `onReset`.
 * `event: drain` (pod shutting down) reconnects at once, after 0-1 s jitter.
 */

import { isSignOutResponse, rawFetch } from "@/lib/api";
import type { BusEnvelope } from "@/lib/api-types";

type Listener<T> = (env: BusEnvelope<T>) => void;

interface Subscription {
  close: () => void;
}

export interface StreamOptions {
  /** The server said the cursor is unusable (api restart, cursor outside the
   * retained window): events were missed and will not be replayed. Re-hydrate. */
  onReset?: () => void;
  /** A stream re-opened after a drop (not called on the first open). */
  onReconnect?: () => void;
}

/** One parsed SSE frame. `event` is `null` for a plain message. */
export interface SseFrame {
  event: string | null;
  id: string | null;
  data: string | null;
  retry: number | null;
}

/** Parse one SSE frame (the text between two blank lines). */
export function parseFrame(frame: string): SseFrame {
  const out: SseFrame = { event: null, id: null, data: null, retry: null };
  const data: string[] = [];
  for (const raw of frame.split("\n")) {
    const line = raw.endsWith("\r") ? raw.slice(0, -1) : raw;
    if (!line || line.startsWith(":")) continue; // comment / keep-alive
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    const value = colon === -1 ? "" : line.slice(colon + 1).replace(/^ /, "");
    if (field === "data") data.push(value);
    else if (field === "event") out.event = value || null;
    else if (field === "id") out.id = value || null;
    else if (field === "retry" && /^\d+$/.test(value)) out.retry = Number(value);
  }
  if (data.length) out.data = data.join("\n");
  return out;
}

/** Pull the `data:` payload out of one SSE message frame; `null` for
 * comment-only frames (`: ping` keep-alives), frames without data lines, and
 * named control events (`event: hello|reset|drain`), which carry no envelope. */
export function frameData(frame: string): string | null {
  const f = parseFrame(frame);
  return f.event === null || f.event === "message" ? f.data : null;
}

const BACKOFF_BASE_MS = 250;
const BACKOFF_FLOOR_MS = 100;
const BACKOFF_CAP_MS = 8000;
const DRAIN_JITTER_MS = 1000;
const DEDUPE_SIZE = 512;

/** Full-jitter reconnect delay: `random(100, min(8000, 250 * 2^attempt))`. */
export function backoffDelay(attempt: number, rand: () => number = Math.random): number {
  const ceil = Math.min(BACKOFF_CAP_MS, BACKOFF_BASE_MS * 2 ** Math.min(attempt, 16));
  return BACKOFF_FLOOR_MS + rand() * (ceil - BACKOFF_FLOOR_MS);
}

/** The ids of the last `size` frames delivered, to drop a replayed duplicate. */
export class IdRing {
  private readonly order: string[] = [];
  private readonly ids = new Set<string>();
  constructor(private readonly size = DEDUPE_SIZE) {}

  /** Record `id`; `true` when it was already among the last `size`. */
  seen(id: string): boolean {
    if (this.ids.has(id)) return true;
    this.ids.add(id);
    this.order.push(id);
    if (this.order.length > this.size) this.ids.delete(this.order.shift() as string);
    return false;
  }
}

/** Last `id:` seen per stream path. Module-level so a re-subscribe of the same
 * path (e.g. the jobs provider's effect re-running on a mute toggle) resumes
 * instead of losing what happened in between. */
const cursors = new Map<string, string>();

/** Test hook: forget every stream's cursor. */
export function resetStreamCursors(): void {
  cursors.clear();
}

/**
 * Open an SSE stream and dispatch each parsed envelope. Reconnects with backoff
 * unless `closed`, `rawFetch` signed the user out on a `401`, or the status is in `stopOn`.
 */
function subscribeSse<T>(
  path: string,
  onMessage: Listener<T>,
  opts: StreamOptions & { stopOn?: number[] } = {},
): Subscription {
  let attempt = 0;
  let closed = false;
  let opened = false;
  let retryHint: number | null = null;
  let controller: AbortController | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;
  const delivered = new IdRing();

  const schedule = (delay: number) => {
    if (closed) return;
    timer = setTimeout(() => void open(), delay);
  };

  const reconnect = () => {
    // A server `retry:` hint raises the floor of the jittered delay.
    const delay = backoffDelay(attempt);
    attempt += 1;
    schedule(retryHint !== null ? Math.max(delay, retryHint) : delay);
  };

  const open = async () => {
    timer = null;
    if (closed) return;
    const ctrl = new AbortController();
    controller = ctrl;

    const headers: Record<string, string> = { Accept: "text/event-stream" };
    const cursor = cursors.get(path);
    if (cursor) headers["Last-Event-ID"] = cursor;

    let res: Response;
    try {
      res = await rawFetch(path, { headers, cache: "no-store", signal: ctrl.signal });
    } catch {
      reconnect(); // network error before headers – retry
      return;
    }

    if (res.status === 401) {
      // rawFetch has already signed out a confirmed-dead session (through the
      // server-side /logout route): stop. Any other 401 is "auth unknown" (the
      // session store or Keycloak is briefly down, docs/k8s/ha/05-web.md §3.5):
      // keep the session and retry with the usual backoff; never sign out here.
      if (isSignOutResponse(res)) return;
      reconnect();
      return;
    }
    if (opts.stopOn?.includes(res.status)) return;
    if (!res.ok || !res.body) {
      reconnect();
      return;
    }
    attempt = 0; // connected – reset backoff
    if (opened) opts.onReconnect?.();
    opened = true;

    let drained = false;
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    try {
      read: for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let sep: number;
        // SSE frames are separated by a blank line.
        while ((sep = buf.indexOf("\n\n")) !== -1) {
          const frame = parseFrame(buf.slice(0, sep));
          buf = buf.slice(sep + 2);
          if (frame.retry !== null) retryHint = frame.retry;
          if (frame.id !== null) cursors.set(path, frame.id);
          if (frame.event === "drain") {
            drained = true;
            ctrl.abort();
            break read;
          }
          if (frame.event === "reset") {
            opts.onReset?.();
            continue;
          }
          if (frame.event !== null && frame.event !== "message") continue; // hello, unknown
          if (frame.data === null) continue;
          if (frame.id !== null && delivered.seen(frame.id)) continue;
          try {
            onMessage(JSON.parse(frame.data) as BusEnvelope<T>);
          } catch (err) {
            console.error("sse.parse_error", err);
          }
        }
      }
    } catch {
      // Aborted (close) or a mid-stream blip – fall through to reconnect.
    }
    if (drained) {
      // The pod is going away on purpose: reconnect (elsewhere) right away,
      // spread over a second so its clients don't arrive in lockstep.
      attempt = 0;
      schedule(Math.random() * DRAIN_JITTER_MS);
      return;
    }
    reconnect();
  };

  void open();

  return {
    close: () => {
      closed = true;
      if (timer !== null) clearTimeout(timer);
      controller?.abort();
    },
  };
}

export function subscribeBus<T = Record<string, unknown>>(
  topics: string[],
  onMessage: Listener<T>,
  opts?: StreamOptions,
): Subscription {
  const qs = topics.map((t) => `topic=${encodeURIComponent(t)}`).join("&");
  return subscribeSse(`/api/v1/events${qs ? `?${qs}` : ""}`, onMessage, opts);
}

export function subscribeJob<T = Record<string, unknown>>(
  jobId: string,
  onMessage: Listener<T>,
  opts?: StreamOptions,
): Subscription {
  // 404 = job not found; don't retry.
  return subscribeSse(`/api/v1/jobs/${encodeURIComponent(jobId)}/stream`, onMessage, {
    ...opts,
    stopOn: [404],
  });
}
