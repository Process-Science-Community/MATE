/**
 * Live-update client (docs/k8s/ha/03-bus.md §3.6, §4.5, §4.6, step B8): frame
 * parsing, the `Last-Event-ID` cursor, replay dedupe, `reset` / `drain`
 * handling and full-jitter backoff. The stream tests drive the real
 * `subscribeBus` against a scripted `rawFetch`.
 */
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const rawFetch = vi.fn<(path: string, init?: RequestInit) => Promise<Response>>();
vi.mock("@/lib/api", () => ({
  rawFetch: (path: string, init?: RequestInit) => rawFetch(path, init),
  logoutToLogin: vi.fn(async () => {}),
}));

const { IdRing, backoffDelay, frameData, parseFrame, resetStreamCursors, subscribeBus } =
  await import("./ws");

/* ---------------- frame parsing ---------------- */

test("message frames yield their data, with or without an id line", () => {
  expect(frameData('data: {"topic":"job.queued"}')).toBe('{"topic":"job.queued"}');
  expect(frameData('id: local-ab12cd34:7\ndata: {"topic":"x"}')).toBe('{"topic":"x"}');
});

test("control frames and keep-alives yield nothing", () => {
  expect(frameData("event: hello\nid: local-ab12cd34:0\ndata: {}")).toBeNull();
  expect(frameData("event: reset\nid: e:9\ndata: {}")).toBeNull();
  expect(frameData(": ping")).toBeNull();
});

test("parseFrame reads id, event, retry and multi-line data", () => {
  expect(parseFrame("event: reset\nid: local-ab12cd34:9\nretry: 3000\ndata: {}")).toEqual({
    event: "reset",
    id: "local-ab12cd34:9",
    retry: 3000,
    data: "{}",
  });
  expect(parseFrame("id: e:1\ndata: a\ndata: b")).toEqual({
    event: null,
    id: "e:1",
    retry: null,
    data: "a\nb",
  });
  // Ephemeral frames (job.progress) carry no id: they must not clear the cursor.
  expect(parseFrame('data: {"topic":"job.progress"}').id).toBeNull();
  expect(parseFrame("retry: soon").retry).toBeNull();
});

/* ---------------- backoff + dedupe ---------------- */

test("backoff is full jitter between 100 ms and min(8 s, 250 * 2^attempt)", () => {
  expect(backoffDelay(0, () => 0)).toBe(100);
  expect(backoffDelay(0, () => 1)).toBe(250);
  expect(backoffDelay(3, () => 1)).toBe(2000);
  expect(backoffDelay(30, () => 1)).toBe(8000);
  // Two clients of the same dying pod must not come back in lockstep.
  expect(backoffDelay(4, () => 0.1)).not.toBe(backoffDelay(4, () => 0.9));
});

test("IdRing reports a repeat among the last N ids and forgets older ones", () => {
  const ring = new IdRing(2);
  expect(ring.seen("e:1")).toBe(false);
  expect(ring.seen("e:1")).toBe(true);
  ring.seen("e:2");
  ring.seen("e:3"); // evicts e:1
  expect(ring.seen("e:3")).toBe(true);
  expect(ring.seen("e:1")).toBe(false);
});

/* ---------------- the stream ---------------- */

const enc = new TextEncoder();

/** An SSE response that sends `frames` and then ends (a dropped connection). */
function sse(...frames: string[]): Response {
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      for (const f of frames) c.enqueue(enc.encode(`${f}\n\n`));
      c.close();
    },
  });
  return new Response(body, { headers: { "Content-Type": "text/event-stream" } });
}

const msg = (id: string | null, topic: string) =>
  `${id ? `id: ${id}\n` : ""}data: ${JSON.stringify({ topic, payload: {}, ts: 0, ...(id ? { id } : {}) })}`;

/** Script `rawFetch`: one response per open; afterwards connections hang. */
function script(...responses: Response[]) {
  rawFetch.mockImplementation(async (_path, init) => {
    const next = responses.shift();
    if (next) return next;
    return new Promise<Response>((_, reject) =>
      init?.signal?.addEventListener("abort", () => reject(new Error("aborted"))),
    );
  });
}

const lastEventId = (call: number) =>
  (rawFetch.mock.calls[call]?.[1]?.headers as Record<string, string> | undefined)?.[
    "Last-Event-ID"
  ];

beforeEach(() => {
  vi.useFakeTimers();
  rawFetch.mockReset();
  resetStreamCursors();
});
afterEach(() => {
  vi.useRealTimers();
});

test("a reconnect resumes from the last id and drops replayed duplicates", async () => {
  script(
    sse("event: hello\nid: E:4\ndata: {}", msg("E:5", "job.queued"), msg(null, "job.progress")),
    // Server replays from the cursor; E:5 overlaps what was already delivered.
    sse(msg("E:5", "job.queued"), msg("E:6", "job.completed")),
  );
  const seen: string[] = [];
  const onReconnect = vi.fn();
  const sub = subscribeBus(["job.*"], (env) => seen.push(env.id ?? env.topic), { onReconnect });

  await vi.advanceTimersByTimeAsync(10_000);
  sub.close();

  expect(lastEventId(0)).toBeUndefined(); // first open: no cursor -> hello
  expect(lastEventId(1)).toBe("E:5"); // the progress frame (no id) kept the cursor
  expect(seen).toEqual(["E:5", "job.progress", "E:6"]);
  expect(onReconnect).toHaveBeenCalledTimes(1);
});

test("reset calls onReset and moves the cursor to the new epoch", async () => {
  script(
    sse(msg("OLD:7", "job.started")),
    sse("event: reset\nid: NEW:0\ndata: {}"),
  );
  const onReset = vi.fn();
  const onMessage = vi.fn();
  const sub = subscribeBus(["job.*"], onMessage, { onReset });

  await vi.advanceTimersByTimeAsync(10_000);
  sub.close();

  expect(lastEventId(1)).toBe("OLD:7");
  expect(onReset).toHaveBeenCalledTimes(1);
  expect(onMessage).toHaveBeenCalledTimes(1); // the reset frame is not an envelope
  expect(lastEventId(2)).toBe("NEW:0");
});

test("drain leaves a still-open stream and reconnects within a second, with the cursor", async () => {
  // The draining pod keeps the connection open: the client must not wait for it.
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      c.enqueue(enc.encode(`${msg("E:2", "job.queued")}\n\nevent: drain\ndata: {}\n\n`));
    },
  });
  script(new Response(body));
  const sub = subscribeBus(["job.*"], () => {});
  await vi.advanceTimersByTimeAsync(0);
  expect(rawFetch).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(1000);
  sub.close();

  expect(rawFetch).toHaveBeenCalledTimes(2);
  expect(lastEventId(1)).toBe("E:2");
});

test("a re-subscribe of the same stream resumes from its cursor", async () => {
  script(sse(msg("E:3", "log.ready")));
  const first = subscribeBus(["job.*", "log.ready"], () => {});
  await vi.advanceTimersByTimeAsync(0);
  first.close(); // e.g. the jobs provider's effect re-running on a mute toggle

  const second = subscribeBus(["job.*", "log.ready"], () => {});
  await vi.advanceTimersByTimeAsync(0);
  second.close();

  expect(lastEventId(rawFetch.mock.calls.length - 1)).toBe("E:3");
});
