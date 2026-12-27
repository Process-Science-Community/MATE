import { expect, test, type Browser, type Page } from "@playwright/test";

/**
 * The flows that must never break, as two ordinary users who signed in through OIDC
 * (e2e/fixtures/oidc.mjs): a file becomes a first result, the result a dashboard, the
 * dashboard something a colleague can open, and only that. `make e2e` runs them.
 */

const API = process.env.E2E_API_URL ?? "http://127.0.0.1:8777";
const ADMIN = { Authorization: "Bearer demo-access-token", "Content-Type": "application/json" };

// Odd column names, semicolons and German dates: what partners' exports look like.
// Twenty cases, because Discovery asks for at least 50 events.
const LOG_NAME = `Orders ${Date.now()}`;
const STEPS = ["Create order", "Check stock", "Ship order"];
const CSV = [
  "Order No.;Step;Finished at;Clerk",
  ...Array.from({ length: 20 }, (_, day) =>
    STEPS.map(
      (step, hour) =>
        `A${day + 1};${step};${String(day + 1).padStart(2, "0")}.03.2026 1${hour}:00:00;Kim`,
    ),
  ).flat(),
].join("\n");

async function adminPost(path: string, body: object) {
  const res = await fetch(`${API}/api/v1/admin${path}`, {
    method: "POST",
    headers: ADMIN,
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`POST ${path}: ${res.status} ${await res.text()}`);
  return res.json();
}

/** A browser of its own, signed in, past the first-run screens (not what is tested here). */
async function signIn(browser: Browser, user: "anna" | "rob"): Promise<Page> {
  const page = await (await browser.newContext()).newPage();
  await page.goto("/login/start?callbackUrl=/modules");
  await page.getByRole("link", { name: user }).click();
  await page.waitForURL("**/modules");
  const session = await (await page.request.get("/api/auth/session")).json();
  const done = await page.request.put(`${API}/api/v1/onboarding`, {
    headers: { Authorization: `Bearer ${session.accessToken}` },
    data: { completed: true, tour_completed: true },
  });
  expect(done.ok()).toBe(true);
  // Every account is asked once, also one that finished the onboarding long ago.
  const headers = { Authorization: `Bearer ${session.accessToken}` };
  const usage = await (await page.request.get(`${API}/api/v1/usage/config`, { headers })).json();
  await page.reload();
  if (usage.notice_required) {
    await page.getByRole("button", { name: "No usage tracking" }).click();
  }
  await expect(page.getByRole("dialog")).toBeHidden();
  return page;
}

async function upload(page: Page, name: string, content: string) {
  await page.goto("/processes/import");
  const input = page.locator('input[type="file"]').first();
  // The server sends the input before React listens to it; a file chosen earlier is lost.
  await expect
    .poll(() => input.evaluate((el) => Object.keys(el).some((key) => key.startsWith("__reactProps"))))
    .toBe(true);
  await input.setInputFiles({ name, mimeType: "application/octet-stream", buffer: Buffer.from(content) });
}

test("a file becomes a result, a dashboard, and something a colleague can open", async ({ browser }) => {
  const anna = await signIn(browser, "anna");
  const rob = await signIn(browser, "rob");
  const team = await adminPost("/teams", { name: `Team ${LOG_NAME}` });
  for (const user of ["e2e-anna", "e2e-rob"]) {
    await adminPost(`/teams/${team.id}/members`, { user_id: user });
  }
  let processPath = "";

  await test.step("import a CSV whose columns the importer places itself", async () => {
    await upload(anna, `${LOG_NAME}.csv`, CSV);
    for (const [role, column] of [
      ["Case ID", "Order No."],
      ["Activity", "Step"],
      ["Timestamp", "Finished at"],
    ]) {
      await expect(anna.getByRole("combobox", { name: `Column for ${role}`, exact: true })).toHaveText(column);
    }
    await anna.getByRole("button", { name: "Confirm mapping" }).click();
    await anna.getByRole("button", { name: "Start import" }).click();
    await expect(anna.getByText("Import complete")).toBeVisible();
    await anna.getByRole("link", { name: "Open process" }).click();
    await anna.waitForURL(/\/processes\/[0-9a-f-]{36}/);
    processPath = new URL(anna.url()).pathname;
  });

  await test.step("the first module shows the process", async () => {
    await anna.goto(`${processPath}/modules/discovery`);
    for (const step of STEPS) {
      // The first discovery of a log is computed now, which takes over half a minute.
      await expect(anna.locator(".react-flow__node", { hasText: step })).toBeVisible({
        timeout: 120_000,
      });
    }
  });

  await test.step("a dashboard from a template keeps its log", async () => {
    await anna.goto("/dashboards");
    await anna.getByRole("button", { name: "Start from template" }).first().click();
    await anna.getByRole("button", { name: /Process Overview/ }).click();
    await anna.waitForURL(/\/dashboards\/[0-9a-f-]{36}/);
    await anna.getByRole("combobox", { name: "Event log" }).click();
    await anna.getByRole("option", { name: LOG_NAME }).click();
    await expect(anna.getByText("Saved", { exact: true })).toBeVisible();
    await anna.reload();
    await expect(anna.getByRole("button", { name: "Activities: 3" })).toBeVisible();
  });

  await test.step("share it with one colleague", async () => {
    await anna.getByRole("button", { name: "Share", exact: true }).click();
    const dialog = anna.getByRole("dialog");
    await dialog.getByRole("combobox", { name: "Member or team to share with" }).click();
    await anna.getByRole("option", { name: /Rob Researcher/ }).click();
    await dialog.getByRole("button", { name: "Share", exact: true }).click();
    await expect(dialog.getByRole("button", { name: "Remove Rob Researcher" })).toBeVisible();
  });

  await test.step("the colleague sees the figures, and nothing else of the owner's", async () => {
    await rob.goto(new URL(anna.url()).pathname);
    await expect(rob.getByText("Shared · read-only")).toBeVisible();
    await expect(rob.getByText(LOG_NAME)).toBeVisible();
    await expect(rob.getByText("Activities", { exact: true })).toBeVisible();
    await expect(rob.locator(".react-flow__node", { hasText: STEPS[0] })).toBeVisible();
    await expect(rob.getByRole("button", { name: "Edit", exact: true })).toHaveCount(0);

    await rob.goto(processPath);
    await expect(rob.getByRole("heading", { name: "Process not found" })).toBeVisible();
  });
});

test("a user can take all their data along", async ({ browser }) => {
  const page = await signIn(browser, "anna");
  await page.goto("/settings/privacy");
  // The API is another origin here, so this also covers what the page's CSP allows.
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export", exact: true }).click();
  expect((await download).suggestedFilename()).toMatch(/^mate-my-data-.*\.zip$/);
});

test("a file that breaks off half way says why and leaves a way on", async ({ browser }) => {
  const name = `Broken ${Date.now()}`;
  // Good enough for the preview, which samples the start; the import itself has to fail.
  const trace = (n: number) =>
    `<trace><string key="concept:name" value="${n}"/>` +
    STEPS.map(
      (step, hour) =>
        `<event><string key="concept:name" value="${step}"/>` +
        `<date key="time:timestamp" value="2026-03-01T1${hour}:00:00Z"/></event>`,
    ).join("") +
    "</trace>";
  const page = await signIn(browser, "anna");
  await upload(page, `${name}.xes`, `<log>${Array.from({ length: 500 }, (_, n) => trace(n)).join("")}<trace><str`);
  await page.getByRole("button", { name: "Confirm mapping" }).click();
  await page.getByRole("button", { name: "Start import" }).click();

  await expect(page.getByText("Import failed", { exact: true })).toBeVisible();
  await expect(page.getByRole("alert").filter({ hasText: /line \d+/ })).toBeVisible();
  await expect(page.getByRole("button", { name: "Try again" })).toBeVisible();

  // Not "importing" for ever: the list has the reason too.
  await page.getByRole("link", { name: "Back to processes" }).click();
  await expect(page.locator("[data-log-id]", { hasText: name }).getByText(/line \d+/)).toBeVisible();
});
