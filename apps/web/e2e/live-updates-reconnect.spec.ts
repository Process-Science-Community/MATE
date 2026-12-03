import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

/**
 * Live updates survive a dropped stream (docs/k8s/ha/03-bus.md §3.6, step B8).
 *
 *  1. Offline while an import finishes: the events of the gap are replayed on
 *     reconnect (`Last-Event-ID`), so the dock shows the job finished and the
 *     "Imported" toast appears exactly once. `context.setOffline` alone only
 *     fails new requests - Chromium keeps an open stream flowing - so the
 *     browser runs through a local proxy that also cuts its open connections.
 *  2. The api restarts mid-import: its in-process bus gets a new epoch, the
 *     reconnect is answered with `event: reset`, the client re-hydrates and the
 *     dock shows what the server says (the interrupted import failed).
 *
 * Needs a lite stack whose API runs `uvicorn --reload` (`make lite`, `make e2e`):
 * case 2 restarts it by touching a watched source file, as saving one would.
 */

const API = process.env.E2E_API_URL ?? "http://127.0.0.1:8777";
const AUTH = { Authorization: "Bearer demo-access-token" }; // DEMO_ACCESS_TOKEN of the lite API
// A file `uvicorn --reload --reload-dir apps/api/src` watches (cwd is apps/web).
const RELOAD_FILE = path.resolve(process.cwd(), "../api/src/mate/api/__init__.py");
// Large enough that parsing takes several seconds in lite (one job slot).
const CASES = 40_000;

interface Job {
  id: string;
  type: string;
  title: string;
  status: string;
  parent_job_id: string | null;
}

const TERMINAL = new Set(["completed", "failed", "cancelled"]);
const ACTIVE = new Set(["queued", "running", "paused"]);

async function jobs(): Promise<Job[]> {
  const res = await fetch(`${API}/api/v1/jobs?limit=100`, { headers: AUTH });
  if (!res.ok) throw new Error(`GET /jobs: ${res.status}`);
  return (await res.json()) as Job[];
}

async function apiUp(): Promise<boolean> {
  try {
    return (await fetch(`${API}/health`)).ok;
  } catch {
    return false;
  }
}

/**
 * A forwarding HTTP proxy the browser runs through, so a test can drop every
 * open connection (the SSE stream included) and refuse new ones: a real
 * network loss, which `context.setOffline` does not simulate for open streams.
 */
async function startProxy() {
  const sockets = new Set<net.Socket>();
  let offline = false;
  const target = (raw: string) => {
    const url = new URL(raw);
    // `localhost` may resolve to ::1 first; the lite API listens on 127.0.0.1.
    return { host: url.hostname === "localhost" ? "127.0.0.1" : url.hostname, port: Number(url.port || 80), path: `${url.pathname}${url.search}` };
  };
  const server = http.createServer((req, res) => {
    const t = target(req.url ?? "");
    const up = http.request({ ...t, method: req.method, headers: req.headers }, (ur) => {
      res.writeHead(ur.statusCode ?? 502, ur.headers);
      ur.pipe(res);
    });
    up.on("error", () => res.destroy());
    res.on("close", () => up.destroy()); // the client went away: so does the upstream
    req.pipe(up);
  });
  // WebSockets (next dev HMR) go through a proxy as a CONNECT tunnel.
  server.on("connect", (req, socket, head) => {
    const [host, port] = (req.url ?? "").split(":");
    const up = net.connect(Number(port || 80), host === "localhost" ? "127.0.0.1" : host, () => {
      socket.write("HTTP/1.1 200 Connection Established\r\n\r\n");
      up.write(head);
      up.pipe(socket);
      socket.pipe(up);
    });
    up.on("error", () => socket.destroy());
    socket.on("error", () => up.destroy());
    socket.on("close", () => up.destroy());
  });
  server.on("connection", (socket) => {
    if (offline) return void socket.destroy();
    sockets.add(socket);
    socket.on("close", () => sockets.delete(socket));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as net.AddressInfo;
  return {
    server: `http://127.0.0.1:${port}`,
    cut() {
      offline = true;
      for (const socket of sockets) socket.destroy();
    },
    restore() {
      offline = false;
    },
    close: () => new Promise<void>((resolve) => server.close(() => resolve())),
  };
}

/** A CSV event log with a unique name, so its import job is easy to find. */
function bigLog(tag: string): string {
  const activities = ["register", "check credit", "check stock", "approve", "ship", "invoice"];
  const lines = ["case_id,activity,timestamp,resource"];
  for (let c = 0; c < CASES; c++) {
    const day = String(1 + (c % 28)).padStart(2, "0");
    activities.forEach((a, i) => {
      lines.push(`case-${c},${a},2026-01-${day}T${String(i).padStart(2, "0")}:00:00+00:00,r${c % 7}`);
    });
  }
  const file = path.join(os.tmpdir(), `${tag}-${Date.now()}.csv`);
  fs.writeFileSync(file, `${lines.join("\n")}\n`);
  return file;
}

/** Sign in through the demo login and open `target`. */
async function signIn(page: Page, target: string) {
  await page.goto(target);
  const demo = page.getByRole("button", { name: "Enter demo workspace" });
  await page.waitForURL((u) => !u.pathname.startsWith("/login")).catch(() => {});
  if (await demo.isVisible().catch(() => false)) await demo.click();
  await page.waitForURL((u) => !u.pathname.startsWith("/login"));
  if (new URL(page.url()).pathname !== target) await page.goto(target);
}

/** Pick `file` on the import page and start the import; returns its job. */
async function startImport(page: Page, file: string): Promise<Job> {
  await signIn(page, "/processes/import");
  const chooser = page.waitForEvent("filechooser");
  await page.getByText("Drop an event log here or click to choose a file").click();
  await (await chooser).setFiles(file);
  await page.getByRole("button", { name: "Confirm mapping" }).click();
  await page.getByRole("button", { name: "Start import" }).click();

  const name = path.basename(file, ".csv");
  let job: Job | undefined;
  await expect
    .poll(async () => {
      job = (await jobs()).find((j) => j.type === "event_log.import" && j.title.includes(name));
      return job?.status;
    })
    .toBe("running");
  return job as Job;
}

/** Every `GET /events` the page opens, with the cursor it resumed from. */
function watchEventStreams(page: Page): (string | undefined)[] {
  const cursors: (string | undefined)[] = [];
  page.on("request", (req) => {
    if (new URL(req.url()).pathname === "/api/v1/events") cursors.push(req.headers()["last-event-id"]);
  });
  return cursors;
}

/** Count each Sonner toast reading "Imported" once, however briefly it shows. */
async function countImportedToasts(page: Page) {
  await page.addInitScript(() => {
    const seen = new WeakSet<Element>();
    (window as unknown as { __imported: number }).__imported = 0;
    new MutationObserver(() => {
      for (const el of document.querySelectorAll("[data-sonner-toast]")) {
        if (!seen.has(el) && el.textContent?.includes("Imported")) {
          seen.add(el);
          (window as unknown as { __imported: number }).__imported += 1;
        }
      }
    }).observe(document, { childList: true, subtree: true, characterData: true });
  });
  return () => page.evaluate(() => (window as unknown as { __imported: number }).__imported);
}

/** The dock agrees with the server once every job of this import is settled. */
async function expectDockMatchesServer(page: Page, importJob: Job) {
  let family: Job[] = [];
  await expect
    .poll(
      async () => {
        family = (await jobs()).filter((j) => j.id === importJob.id || j.parent_job_id === importJob.id);
        return family.length > 0 && family.every((j) => TERMINAL.has(j.status));
      },
      { timeout: 180_000 },
    )
    .toBe(true);
  const active = (await jobs()).filter((j) => ACTIVE.has(j.status)).length;

  // Sidebar jobs button: "N active jobs" while the store holds an active job.
  await expect(page.getByRole("button", { name: /active jobs$/ })).toHaveCount(active ? 1 : 0);
  const parent = family.find((j) => j.id === importJob.id) as Job;
  await page.getByRole("button", { name: "Open jobs drawer" }).first().click();
  const drawer = page.getByRole("dialog");
  await drawer.getByRole("tab", { name: "All" }).click();
  await drawer.getByPlaceholder("Filter by title or job id").fill(importJob.id);
  await expect(drawer.getByLabel(`Status: ${parent.status}`).first()).toBeVisible();
  await expect(drawer.getByLabel(/Status: (queued|running|paused)/)).toHaveCount(0);
  return parent;
}

test("offline while an import finishes: replayed on reconnect, one toast", async ({ playwright, baseURL }) => {
  const proxy = await startProxy();
  const browser = await playwright.chromium.launch({ proxy: { server: proxy.server } });
  const context = await browser.newContext({ baseURL, reducedMotion: "reduce" });
  const page = await context.newPage();
  const toasts = await countImportedToasts(page);
  const streams = watchEventStreams(page);
  const file = bigLog("reconnect-offline");

  try {
    const job = await startImport(page, file);
    await context.setOffline(true);
    proxy.cut();
    // Offline for 3 s and until the import has finished server-side, so its
    // lifecycle events can only reach the page through the replay.
    const offlineAt = Date.now();
    await expect
      .poll(async () => TERMINAL.has((await jobs()).find((j) => j.id === job.id)?.status ?? ""), {
        timeout: 180_000,
      })
      .toBe(true);
    await page.waitForTimeout(Math.max(0, 3_000 - (Date.now() - offlineAt)));
    const before = streams.length;
    proxy.restore();
    await context.setOffline(false);

    const parent = await expectDockMatchesServer(page, job);
    expect(parent.status).toBe("completed");
    // The reconnect resumed from the cursor of this epoch, so nothing was lost.
    const resumed = streams.slice(before).filter((c): c is string => !!c);
    expect(resumed.length).toBeGreaterThan(0);
    await expect.poll(toasts).toBe(1);
    console.log(`offline: /events opened ${streams.length}x, Last-Event-ID: ${JSON.stringify(streams)}`);
  } finally {
    await browser.close();
    await proxy.close();
    fs.rmSync(file, { force: true });
  }
});

test("api restart mid-import: reset, re-hydrate, dock correct", async ({ page }) => {
  const streams = watchEventStreams(page);
  const file = bigLog("reconnect-restart");

  const job = await startImport(page, file);
  // Wait until the stream holds a cursor of the current epoch (the hello frame
  // or an import event), then restart the API under it.
  await expect.poll(() => streams.length).toBeGreaterThan(0);
  const before = streams.length;
  const now = new Date();
  fs.utimesSync(RELOAD_FILE, now, now);
  // The new process fails the import it found `running` (it cannot resume it).
  await expect
    .poll(async () => ((await apiUp()) ? (await jobs()).find((j) => j.id === job.id)?.status : ""), {
      timeout: 180_000,
    })
    .toBe("failed");

  const parent = await expectDockMatchesServer(page, job);
  expect(TERMINAL.has(parent.status)).toBe(true);
  // The page came back with its pre-restart cursor; the new epoch answers `reset`.
  const resumed = streams.slice(before).filter((c): c is string => !!c);
  expect(resumed.length).toBeGreaterThan(0);
  console.log(`restart: /events opened ${streams.length}x, Last-Event-ID: ${JSON.stringify(streams)}`);
  fs.rmSync(file, { force: true });
});
