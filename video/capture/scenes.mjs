// Records the demo's screen clips from a running `make lite` stack (LITE_DIR=data/demo).
//   node capture/scenes.mjs library studio settings ...   (no args: all)
import {launch, BASE, STATE} from "./rec.mjs";

const BPI = "01a1d4b9-7776-722e-80c9-c61ea0eef3c7"; // Request for Payment (BPI 2020)
const LITE = "01a1d4b3-ef01-71be-821c-1bae32c73f34"; // Order process (lite)

const go = async (r, url, settle = 3500) => {
  await r.page.goto(url.startsWith("http") ? url : BASE + url, {waitUntil: "load"});
  await r.wait(settle);
};
/** First element whose box satisfies `pred` (for texts that repeat across panels). */
const pick = async (loc, pred) => {
  let hit;
  for (const c of await loc.all()) { const b = await c.boundingBox(); if (b && pred(b)) hit = c; }
  if (!hit) throw new Error("pick: nothing matched");
  return hit; // last match: palette items come after their group header
};

/** MATE AI's open/closed state persists across sessions; most scenes want it closed. */
const closeAI = async (r) => {
  const box = r.page.getByPlaceholder(/Ask MATE AI|Waiting for response/);
  if (!(await box.count())) return;
  const b = await box.first().boundingBox({timeout: 1000}).catch(() => null);
  if (b && b.x + b.width / 2 < 1440) { await r.page.getByRole("button", {name: "Close MATE AI"}).click().catch(() => {}); await r.wait(900); }
};
const DASH = "01a1d5cc-5f87-73f2-b22c-cda1e9acd920"; // "Performance & Bottlenecks", created from the template

// Scenes recorded with the analyst ("normal") look: no Dev/Admin entries, no demo initials.
const NORMAL = new Set(["modules", "ai", "pot", "cv4cdd", "complexity", "dashboard"]);

const SCENES = {
  // How a developer gets from the platform into the Studio of their module.
  async devnav(r) {
    const p = r.page;
    await go(r, `/processes/${LITE}/modules/activity_summary`, 5000);
    await closeAI(r);
    await r.record("devnav", async () => {
      await r.wait(900);
      await r.click(p.locator('a[href="/dev"]').first());
      await p.getByRole("link", {name: "Open Studio"}).first().waitFor({timeout: 60000});
      await r.wait(1800);
      await r.click(p.getByRole("link", {name: "Open Studio"}).first());
      await p.getByText("CARDS & DATA", {exact: false}).first().waitFor({timeout: 60000}).catch(() => {});
      await r.wait(1500);
      // Same log as the Studio scene that follows.
      await r.click(p.getByRole("combobox").first());
      await r.wait(500);
      await r.click(p.getByRole("option", {name: /Order process/}));
      await r.wait(2200);
    });
  },

  // The analyst's start: one process and its library of modules, grouped by purpose.
  async modules(r) {
    const p = r.page;
    await go(r, "/processes", 4000);
    await closeAI(r);
    await r.record("modules", async () => {
      await r.wait(800);
      await r.click(p.getByText("Request for Payment (BPI 2020)", {exact: true}));
      await r.wait(3000);
      await r.move({x: 720, y: 480}, 700);
      await r.scroll(700, 2600);
      await r.wait(1500);
      await r.scroll(-700, 1600);
      await r.wait(800);
    });
  },

  async dashboard(r) {
    const p = r.page;
    await go(r, "/dashboards", 4000);
    await closeAI(r);
    await r.record("dashboard", async () => {
      await r.wait(800);
      await r.click(p.getByText("Performance & Bottlenecks", {exact: true}).first());
      await r.wait(2500);
      await r.click(p.getByRole("combobox").first());
      await r.wait(600);
      await r.click(p.getByRole("option", {name: /Request for Payment/}));
      await r.wait(4500);
      await r.move({x: 700, y: 450}, 900);
      await r.wait(800);
      await r.click(p.getByRole("button", {name: "Edit"}));
      await r.wait(3500);
    });
  },

  // The generated module shows up in the library of a process and opens straight away.
  async library(r) {
    const p = r.page;
    await go(r, "/processes");
    await r.record("library", async () => {
      await r.wait(700);
      await r.click(p.getByText("Order process (lite)", {exact: true}));
      await r.wait(2600);
      await r.move({x: 720, y: 500}, 500);
      await r.scroll(1400, 1600);
      await r.wait(800);
      const card = p.getByText("Activity summary", {exact: true}).first();
      await card.scrollIntoViewIfNeeded();
      await r.wait(600);
      await r.click(card);
      await r.wait(3500);
    });
  },

  // Studio: drop the dataset onto the board, widen it, make it a bar chart, save.
  async studio(r) {
    const p = r.page;
    await go(r, "/dev/studio/activity_summary", 5000);
    await p.getByRole("combobox").first().click();
    await r.wait(400);
    await p.getByRole("option", {name: /Order process/}).click();
    await r.wait(2500);
    await r.record("studio", async () => {
      await r.wait(900);
      const item = await pick(p.getByText("Activity summary", {exact: true}), (b) => b.x < 300 && b.y > 400);
      const n0 = await p.locator(".react-grid-item").count();
      await r.drag(item, {x: 560, y: 650}, 1100);
      await r.wait(1200);
      if ((await p.locator(".react-grid-item").count()) === n0) { await r.click(item); await r.wait(1200); }
      const card = p.locator(".react-grid-item").nth(n0);
      const field = (l) => p.getByText("Layout", {exact: true}).last().locator("xpath=../..")
        .locator("label", {hasText: new RegExp(`^${l}$`)}).locator("xpath=following-sibling::input");
      const setLayout = async (pairs) => {
        for (const [l, v] of pairs) {
          await r.click(field(l), 420);
          await r.wait(150);
          await field(l).fill(v); // typing into a number input keeps a leading 0
          await p.keyboard.press("Tab");
          await r.wait(300);
        }
      };
      // Table to the left half, the new card next to it as a bar chart.
      await r.click(p.locator(".react-grid-item").nth(3).getByText("Activity summary", {exact: true}));
      await r.wait(800);
      await setLayout([["W", "6"]]);
      await r.wait(600);
      await r.click(card);
      await r.wait(900);
      await r.click(p.getByText("Visualization", {exact: true}).last().locator("xpath=following-sibling::button"));
      await r.wait(700);
      await r.click(p.getByRole("option", {name: "Bar chart"}));
      await r.wait(1500);
      await setLayout([["X", "6"], ["Y", "7"], ["W", "6"], ["H", "16"]]);
      await r.wait(1500);
      await r.click(p.getByRole("button", {name: "Save"}));
      await r.wait(1800);
    });
  },

  // Settings: the `top` param from the manifest is a slider on the page; the route reruns.
  async settings(r) {
    const p = r.page;
    await go(r, `/processes/${LITE}/modules/activity_summary`, 5000);
    await r.record("settings", async () => {
      await r.wait(800);
      const thumb = await pick(p.getByRole("slider"), (b) => b.y > 250); // not the filter bar's date range
      const tb = await thumb.boundingBox();
      const track = await thumb.locator("xpath=ancestor::*[@data-slot='slider' or contains(@class,'slider')][1]").boundingBox()
        .catch(() => null);
      const x0 = track ? track.x : tb.x - 200, w = track ? track.width : 900;
      await r.drag(thumb, {x: x0 + (w * 4) / 49, y: tb.y + tb.height / 2}, 1300);
      await r.wait(2200);
      await r.drag(thumb, {x: x0 + (w * 7) / 49, y: tb.y + tb.height / 2}, 900);
      await r.wait(2200);
    });
  },

  // A merged community module on the platform: Temporal Mapper.
  async temporal(r) {
    const p = r.page;
    await go(r, `/processes/${BPI}/modules/temporal_mapper`, 5000);
    await r.record("temporal", async () => {
      await r.wait(900);
      await r.click(p.getByRole("button", {name: "Build map"}));
      await p.getByText(/\d+ states/).first().waitFor({timeout: 120000});
      await r.wait(1200);
      await r.move({x: 900, y: 520}, 700);
      await r.scroll(400, 1400);
      await r.wait(4000);
    });
  },

  // MATE AI on the BPI log: needs an AI provider key under Settings -> AI.
  async ai(r) {
    const p = r.page;
    await go(r, `/processes/${BPI}`, 4000);
    // The panel can come back open with the last conversation: close it and start a fresh chat.
    const box = p.getByPlaceholder(/Ask MATE AI/);
    // The closed panel stays in the DOM, slid off to the right, so "visible" means on-screen.
    const open = async () => {
      if (!(await box.count())) return false;
      const b = await box.boundingBox({timeout: 1000}).catch(() => null);
      return !!b && b.x + b.width / 2 < 1440;
    };
    if (await open()) {
      await p.getByRole("button", {name: "New conversation"}).click().catch(() => {});
      await r.wait(1000);
      await p.getByRole("button", {name: "Close MATE AI"}).click().catch(() => {});
      await r.wait(1200);
    }
    await r.record("ai", async () => {
      await r.wait(900);
      if (!(await open())) await r.click(p.getByRole("button", {name: "Toggle MATE AI"}));
      await r.wait(1500);
      await r.click(box);
      await r.type(process.env.AI_Q || "Payment requests seem to take longer since early 2018. Did the process change, and which modules show it?", 38);
      await r.wait(500);
      await p.keyboard.press("Enter");
      // Done when the composer is free again and the answer has stopped changing for a few seconds.
      await r.wait(2500);
      let last = "", still = 0;
      for (let i = 0; i < 180 && still < 4; i++) {
        await r.wait(1000);
        const busy = await p.getByPlaceholder(/Waiting for response/).count();
        const now = await p.locator("body").innerText();
        still = !busy && now === last ? still + 1 : 0;
        last = now;
      }
      await r.move({x: 1250, y: 450}, 900);
      await r.wait(1800);
      // Follow the assistant's own suggestion into the module.
      const want = new RegExp(process.env.AI_JUMP || "^Performance Over Time$");
      const jump = p.getByRole("button", {name: want}).or(p.getByRole("link", {name: want})).last();
      if (await jump.isVisible().catch(() => false)) { await r.click(jump); await r.wait(3500); }
    });
  },

  // Every module names its sources: the About popover of Complexity.
  async complexity(r) {
    const p = r.page;
    await go(r, `/processes/${BPI}/modules/complexity`, 6000);
    await closeAI(r);
    await r.record("complexity", async () => {
      await r.wait(900);
      await r.move(p.getByText("Variant entropy", {exact: true}), 800);
      await r.wait(700);
      await r.click(p.locator("header").getByRole("button").filter({has: p.locator("svg.lucide-info")}).first());
      await r.wait(1200);
      await r.move(p.getByText("The connection between process complexity", {exact: false}).last(), 900);
      await r.wait(3000);
    });
  },

  async pot(r) {
    const p = r.page;
    await go(r, `/processes/${BPI}/modules/performance_over_time`, 5000);
    await closeAI(r);
    await r.record("pot", async () => {
      await r.wait(800);
      const chart = p.getByText("Avg cycle time over time", {exact: true});
      await chart.scrollIntoViewIfNeeded();
      await r.scroll(260, 700);
      await r.wait(800);
      await r.move({x: 430, y: 560}, 900);
      await r.wait(900);
      await r.move({x: 760, y: 600}, 1500);
      await r.wait(1500);
      await r.move({x: 1000, y: 560}, 1200);
      await r.wait(1500);
    });
  },

  async cv4cdd(r) {
    const p = r.page;
    await go(r, `/processes/${BPI}/modules/cv4cdd`, 5000);
    await closeAI(r);
    await r.record("cv4cdd", async () => {
      await r.wait(1000);
      await r.move(p.getByText("Sudden", {exact: true}).last(), 900);
      await r.wait(1200);
      await r.move({x: 720, y: 600}, 600);
      await r.scroll(420, 1200);
      await r.wait(2500);
      await r.scroll(-420, 900);
      await r.click(p.locator("header").getByRole("button").filter({has: p.locator("svg.lucide-info")}).first());
      await r.wait(1500);
      await r.move(p.getByText("Looking for change", {exact: false}).last(), 900);
      await r.wait(3500);
    });
  },

  async paper(r) {
    const p = r.page;
    await go(r, "https://doi.org/10.1007/978-3-031-70396-6_16", 5000);
    const accept = p.getByRole("button", {name: /accept/i}).first();
    if (await accept.isVisible().catch(() => false)) { await accept.click(); await r.wait(1200); }
    await r.record("paper", async () => {
      await r.wait(2500);
      await r.scroll(500, 2000);
      await r.wait(2000);
    });
  },

  async pr(r) {
    const p = r.page;
    await go(r, "https://github.com/Process-Science-Community/MATE/pull/13", 4000);
    await r.record("pr", async () => {
      await r.wait(2500);
      await r.scroll(700, 2200);
      await r.wait(1500);
      await r.click(p.getByRole("tab", {name: /Files changed/}).first().or(p.getByRole("link", {name: /Files changed/}).first()));
      await r.wait(5000);
    });
  },
};

// Sign in once (demo mode) and reuse the session, so no clip starts on the login screen.
{
  const r = await launch({cursor: false});
  await r.page.goto(BASE + "/", {waitUntil: "load"});
  const enter = r.page.getByRole("button", {name: /Enter demo workspace/});
  if (await enter.isVisible({timeout: 8000}).catch(() => false)) await enter.click();
  await r.page.waitForURL(/\/processes/, {timeout: 60000});
  await r.wait(3000);
  await r.ctx.storageState({path: STATE});
  await r.browser.close();
}

const names = process.argv.slice(2).length ? process.argv.slice(2) : Object.keys(SCENES);
for (const n of names) {
  const r = await launch({normal: NORMAL.has(n)});
  try { await SCENES[n](r); } catch (e) { console.error(n, "FAILED:", e.message.split("\n")[0]); }
  if (process.env.SHOT) await r.page.screenshot({path: `${process.env.SHOT}/${n}.png`});
  await r.browser.close();
}
