// Screen-recording harness for the demo: drives the real app with Playwright and records it
// through Chrome's screencast (crisp JPEG frames, re-timed to 30 fps by ffmpeg). A fake
// cursor is injected because headless Chrome draws none.
import {chromium} from "playwright-core";
import fs from "node:fs";
import path from "node:path";
import {execFileSync} from "node:child_process";

export const BASE = "http://localhost:3000";
const CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const OUT = new URL("../public/clips/", import.meta.url).pathname;
const CURSORS = new URL("../src/cursor/", import.meta.url).pathname;
const TMP = process.env.TMPDIR_REC || "/private/tmp/claude-501/-Users-yannickbrusa-Documents-MATE/c8bf25ad-5241-47ad-87ca-1861158a8e02/scratchpad/frames";

const CURSOR = `
(() => {
  const css = 'nextjs-portal,[data-nextjs-toast],#__next-build-watcher{display:none!important}' +
    '#__cur{position:fixed;left:0;top:0;width:26px;height:26px;z-index:2147483647;pointer-events:none;transition:transform 60ms linear}' +
    '#__cur svg{filter:drop-shadow(0 1px 2px rgba(0,0,0,.35))}' +
    '#__ring{position:fixed;width:44px;height:44px;margin:-22px 0 0 -22px;border-radius:50%;border:2px solid rgba(110,84,210,.75);' +
    'z-index:2147483646;pointer-events:none;opacity:0;transform:scale(.4)}' +
    '#__ring.on{animation:__r .45s ease-out}@keyframes __r{0%{opacity:1;transform:scale(.4)}100%{opacity:0;transform:scale(1.4)}}';
  const init = () => {
    if (document.getElementById('__cur')) return;
    const st = document.createElement('style'); st.textContent = css; document.documentElement.appendChild(st);
    const c = document.createElement('div'); c.id = '__cur';
    c.innerHTML = '<svg width="26" height="26" viewBox="0 0 24 24"><path d="M4 2.5l15.5 9.2-6.9 1.6-3.4 6.4z" fill="#111" stroke="#fff" stroke-width="1.4" stroke-linejoin="round"/></svg>';
    const r = document.createElement('div'); r.id = '__ring';
    document.documentElement.append(c, r);
    const p = JSON.parse(sessionStorage.getItem('__cur') || '[720,420]');
    c.style.transform = 'translate(' + p[0] + 'px,' + p[1] + 'px)';
    if (window.__hideCursor) c.style.display = 'none';
  };
  addEventListener('mousemove', (e) => {
    init(); const c = document.getElementById('__cur');
    c.style.transform = 'translate(' + e.clientX + 'px,' + e.clientY + 'px)';
    sessionStorage.setItem('__cur', JSON.stringify([e.clientX, e.clientY]));
  }, true);
  addEventListener('mousedown', (e) => {
    const r = document.getElementById('__ring'); if (!r) return;
    r.style.left = e.clientX + 'px'; r.style.top = e.clientY + 'px';
    r.classList.remove('on'); void r.offsetWidth; r.classList.add('on');
  }, true);
  if (document.readyState === 'loading') addEventListener('DOMContentLoaded', init); else init();
  // Keep the local checkout path out of the picture.
  const scrub = () => {
    const w = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
    for (let n; (n = w.nextNode());) if (n.nodeValue.includes('/Users/')) n.nodeValue = n.nodeValue.replace(new RegExp('/Users/[^/]+/Documents/MATE/', 'g'), '~/MATE/');
  };
  let q1 = false; const later1 = () => { if (!q1) { q1 = true; setTimeout(() => { q1 = false; scrub(); }, 120); } };
  const watch = () => new MutationObserver(later1).observe(document.documentElement, {subtree: true, childList: true, characterData: true});
  if (document.documentElement) watch(); else addEventListener('DOMContentLoaded', watch);
})();`;

// "Normal" look for the analyst scenes: no developer or admin entries, no demo-user initials.
const NORMAL = `
(() => {
  const css = 'a[href="/dev"],a[href^="/admin"]{display:none!important}';
  const fix = () => {
    if (!document.getElementById('__normal')) {
      const st = document.createElement('style'); st.id = '__normal'; st.textContent = css; document.documentElement.appendChild(st);
    }
    const w = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
    for (let n; (n = w.nextNode());) if (n.nodeValue.trim() === 'DU') n.nodeValue = 'PA';
  };
  // Init scripts run before <html> exists; start once the document is there.
  let q2 = false; const later2 = () => { if (!q2) { q2 = true; setTimeout(() => { q2 = false; fix(); }, 120); } };
  const start = () => { fix(); new MutationObserver(later2).observe(document.documentElement, {subtree: true, childList: true, characterData: true}); };
  if (document.documentElement && document.body) start(); else addEventListener('DOMContentLoaded', start);
})();`;

export const STATE = path.join(TMP, "state.json");

export async function launch({cursor = true, normal = false} = {}) {
  const browser = await chromium.launch({executablePath: CHROME, args: ["--hide-scrollbars"]});
  const ctx = await browser.newContext({viewport: {width: 1440, height: 810}, deviceScaleFactor: 4 / 3,
    storageState: fs.existsSync(STATE) ? STATE : undefined});
  if (cursor) await ctx.addInitScript(CURSOR);
  if (normal) await ctx.addInitScript(NORMAL);
  const page = await ctx.newPage();
  const cdp = await ctx.newCDPSession(page);
  let pos = {x: 720, y: 420};
  let track = null; // cursor samples while recording: the editor's camera follows them

  const wait = (ms) => page.waitForTimeout(ms);
  const center = async (t) => {
    if ("x" in t) return t;
    await t.scrollIntoViewIfNeeded().catch(() => {});
    const b = await t.boundingBox();
    if (!b) throw new Error("no box for target");
    return {x: b.x + b.width / 2, y: b.y + b.height / 2};
  };
  /** Eased cursor glide, like a hand on a trackpad. */
  const move = async (t, dur = 650) => {
    const to = await center(t);
    const from = {...pos};
    const n = Math.max(8, Math.round(dur / 16));
    for (let i = 1; i <= n; i++) {
      const k = i / n, e = k < 0.5 ? 4 * k * k * k : 1 - Math.pow(-2 * k + 2, 3) / 2;
      const x = from.x + (to.x - from.x) * e, y = from.y + (to.y - from.y) * e;
      await page.mouse.move(x, y);
      if (track && i % 3 === 0) track.push([Date.now() / 1000, x, y]);
      await wait(12);
    }
    pos = to;
  };
  const click = async (t, dur) => {
    await move(t, dur); await wait(140);
    await page.mouse.down(); await wait(80); await page.mouse.up();
  };
  const drag = async (a, b, dur = 900) => {
    await move(a); await wait(120); await page.mouse.down(); await wait(120);
    await move(b, dur); await wait(120); await page.mouse.up();
  };
  const type = async (text, delay = 45) => page.keyboard.type(text, {delay});
  const scroll = async (dy, dur = 900) => {
    const n = Math.round(dur / 16);
    for (let i = 0; i < n; i++) { await page.mouse.wheel(0, dy / n); await wait(16); }
  };

  /** Records everything `fn` does into public/clips/<name>.mp4 (1920x1080, 30 fps). */
  const record = async (name, fn) => {
    const dir = path.join(TMP, name);
    fs.rmSync(dir, {recursive: true, force: true});
    fs.mkdirSync(dir, {recursive: true});
    const frames = [];
    track = [[Date.now() / 1000, pos.x, pos.y]];
    const onFrame = async (e) => {
      frames.push({t: e.metadata.timestamp, data: e.data}); // wall-clock seconds, same clock as Date.now()
      cdp.send("Page.screencastFrameAck", {sessionId: e.sessionId}).catch(() => {});
    };
    cdp.on("Page.screencastFrame", onFrame);
    await cdp.send("Page.startScreencast", {format: "jpeg", quality: 94, maxWidth: 1920, maxHeight: 1080});
    // Nudge one repaint so the first frame exists even on a static page.
    await page.mouse.move(pos.x + 0.5, pos.y); await page.mouse.move(pos.x, pos.y);
    await fn();
    await wait(300);
    const end = Date.now() / 1000;
    await cdp.send("Page.stopScreencast");
    cdp.off("Page.screencastFrame", onFrame);
    // The gap from the last frame to `end` is the final hold.
    let list = "ffconcat version 1.0\n";
    frames.forEach((f, i) => {
      const file = `${String(i).padStart(5, "0")}.jpg`;
      fs.writeFileSync(path.join(dir, file), Buffer.from(f.data, "base64"));
      const next = i + 1 < frames.length ? frames[i + 1].t : Math.max(end, f.t + 0.04);
      list += `file ${file}\nduration ${Math.max(0.001, next - f.t).toFixed(4)}\n`;
    });
    // concat ignores the last entry's duration unless the file repeats; -t then trims the repeat.
    list += `file ${String(frames.length - 1).padStart(5, "0")}.jpg\n`;
    fs.writeFileSync(path.join(dir, "list.txt"), list);
    fs.mkdirSync(OUT, {recursive: true});
    execFileSync("ffmpeg", ["-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", path.join(dir, "list.txt"),
      "-t", (end - frames[0].t).toFixed(3),
      "-vf", "fps=30,scale=1920:1080:flags=lanczos,format=yuv420p", "-c:v", "libx264", "-crf", "15", "-preset", "medium",
      path.join(OUT, `${name}.mp4`)]);
    const t0 = frames[0].t, k = 4 / 3; // CSS px -> video px
    track.push([end, pos.x, pos.y]);
    fs.mkdirSync(CURSORS, {recursive: true});
    fs.writeFileSync(path.join(CURSORS, `${name}.json`),
      JSON.stringify(track.map(([t, x, y]) => [+Math.max(0, t - t0).toFixed(2), Math.round(x * k), Math.round(y * k)])));
    track = null;
    const dur = frames.length ? (end - frames[0].t).toFixed(1) : 0;
    console.log(`${name}: ${frames.length} frames, ${dur}s`);
  };

  return {browser, ctx, page, wait, move, click, drag, type, scroll, record, setPos: (p) => (pos = p)};
}
