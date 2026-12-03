/**
 * The jobs store is monotonic (docs/k8s/ha/03-bus.md step B8): after a
 * reconnect replay, a re-hydrate racing the live stream, or the per-job
 * snapshot racing `/events`, an older event or row must never move a finished
 * job back to active - the dock would show a phantom running import forever.
 */
import { beforeEach, expect, test } from "vitest";
import type { JobDetail } from "@/lib/api-types";
import { selectActiveJobs, useJobsStore } from "./jobs";

const store = () => useJobsStore.getState();
const status = (id: string) => store().byId.get(id)?.status;

const row = (id: string, s: JobDetail["status"]): JobDetail => ({
  id,
  type: "event_log.import",
  title: `Import - ${id}`,
  subtitle: null,
  module_id: null,
  payload_json: {},
  status: s,
  progress_current: 0,
  progress_total: null,
  stage: null,
  message: null,
  error: null,
  rate: null,
  eta_seconds: null,
  priority: 0,
  parent_job_id: null,
  created_at: "2026-01-01T00:00:00",
  started_at: null,
  finished_at: null,
});

let n = 0;
let id = "";
beforeEach(() => {
  id = `job-${++n}`; // `job.cancelled` tombstones ids for the module's lifetime
  store().setAll([]);
});

test("a replayed queued/started/progress event does not reopen a finished job", () => {
  store().applyEvent("job.queued", { id, title: "Import - x" });
  store().applyEvent("job.started", { id });
  store().applyEvent("job.completed", { id });
  for (const topic of ["job.queued", "job.started", "job.progress"]) {
    store().applyEvent(topic, { id, current: 1, total: 2 });
    expect(status(id)).toBe("completed");
  }
  expect(selectActiveJobs(store())).toEqual([]);

  store().applyEvent("job.failed", { id: `${id}-b`, error: "boom" });
  store().applyEvent("job.progress", { id: `${id}-b`, current: 1 });
  expect(status(`${id}-b`)).toBe("failed");
});

test("a stale running snapshot is ignored, a terminal one still applies", () => {
  store().applyEvent("job.completed", { id });
  store().applyEvent("job.snapshot", { ...row(id, "running") });
  expect(status(id)).toBe("completed");

  store().applyEvent("job.queued", { id: `${id}-b` });
  store().applyEvent("job.snapshot", { ...row(`${id}-b`, "failed") });
  expect(status(`${id}-b`)).toBe("failed");
});

test("a GET /jobs snapshot older than a live terminal event keeps the terminal state", () => {
  store().applyEvent("job.queued", { id });
  store().applyEvent("job.completed", { id });
  store().applyEvent("job.queued", { id: `${id}-b` });

  // The snapshot was read before the job finished; it also no longer lists
  // `-b`'s neighbour and does list a job the store never saw.
  store().setAll([row(id, "running"), row(`${id}-new`, "queued")]);

  expect(status(id)).toBe("completed");
  expect(status(`${id}-new`)).toBe("queued");
  expect(status(`${id}-b`)).toBeUndefined(); // the snapshot is authoritative otherwise

  store().setAll([row(`${id}-new`, "failed")]);
  expect(status(`${id}-new`)).toBe("failed");
});

test("a cancelled job is not resurrected by a late event or a stale row", () => {
  store().applyEvent("job.queued", { id });
  store().applyEvent("job.cancelled", { id });
  store().applyEvent("job.progress", { id, current: 3 });
  expect(status(id)).toBeUndefined();
  store().setAll([row(id, "running")]);
  expect(status(id)).toBeUndefined();
  store().setAll([row(id, "cancelled")]);
  expect(status(id)).toBe("cancelled");
});

test("live queue events flip the pause, though they carry no job id", () => {
  store().setPaused(false);
  store().applyEvent("job.queue.paused", { user_id: "u" });
  expect(store().paused).toBe(true);
  store().applyEvent("job.queue.resumed", { user_id: "u" });
  expect(store().paused).toBe(false);
});

test("the queue pause is read from the server: it outlives a reload", async () => {
  store().setPaused(false); // a fresh page: nothing seen on the stream yet
  await store().hydrateQueue(async () => ({ paused: true }));
  expect(store().paused).toBe(true);
  await store().hydrateQueue(async () => ({ paused: false }));
  expect(store().paused).toBe(false);
  await store().hydrateQueue(async () => {
    throw new Error("offline");
  });
  expect(store().paused).toBe(false); // a failed read keeps the last known state
});

test("a queue read older than a live pause/resume event does not undo it", async () => {
  store().setPaused(false);
  let answer: (v: { paused: boolean }) => void = () => {};
  const pending = store().hydrateQueue(
    () =>
      new Promise((resolve) => {
        answer = resolve;
      }),
  );
  store().applyEvent("job.queue.paused", { user_id: "u" }); // lands mid-read
  answer({ paused: false }); // the server answered from before the pause
  await pending;
  expect(store().paused).toBe(true);
});
