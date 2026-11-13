import React from "react";
import {Img, staticFile, useCurrentFrame} from "remotion";
import {Chapter} from "./Chapter";
import {Backdrop, C, Caret, INOUT, LogoMark, MONO, Reveal, mix, tween} from "./ui";

export const FPS = 30;

/* ---------- shared content blocks ---------- */

type Slide = {src: string; title: string; focus: string; zoom: number};
const SLIDE = 120;

/** Caption line under the chapter header; swaps with a masked drop-out / rise-in. */
const Captions: React.FC<{items: string[]; t0: number; step: number}> = ({items, t0, step}) => (
  <>
    {items.map((t, k) => (
      <Reveal key={t} at={t0 + k * step + 10} out={k < items.length - 1 ? t0 + (k + 1) * step - 4 : undefined}
        style={{position: "absolute", left: 120, top: 104}}>
        <div style={{fontSize: 58, fontWeight: 600, letterSpacing: -1.6, lineHeight: 1.15}}>{t}</div>
      </Reveal>
    ))}
    <Counter n={items.length} t0={t0} step={step} />
  </>
);

/** "01 / 03" at the top right; the current digit rolls like an odometer. */
const Counter: React.FC<{n: number; t0: number; step: number}> = ({n, t0, step}) => {
  const f = useCurrentFrame();
  const p = tween(f, t0 + 6, t0 + 30);
  let k = 0;
  for (let i = 1; i < n; i++) k += tween(f, t0 + i * step - 4, t0 + i * step + 18, INOUT);
  return (
    <div style={{position: "absolute", right: 120, top: 128, fontFamily: MONO, fontSize: 26, color: C.muted, display: "flex", opacity: p}}>
      <div style={{height: 32, overflow: "hidden"}}>
        <div style={{transform: `translateY(${-k * 32}px)`}}>
          {Array.from({length: n}, (_, i) => <div key={i} style={{height: 32, lineHeight: "32px"}}>{String(i + 1).padStart(2, "0")}</div>)}
        </div>
      </div>
      <span style={{lineHeight: "32px"}}>&nbsp;/ {String(n).padStart(2, "0")}</span>
    </div>
  );
};

/** Screenshots in a frame that bleeds off the bottom edge. First rises in, the next ones push in from the right. */
const Screens: React.FC<{items: Slide[]; t0: number}> = ({items, t0}) => {
  const f = useCurrentFrame();
  const enter = tween(f, t0, t0 + 40);
  return (
    <div style={{position: "absolute", left: 120, top: 236, width: 1680, height: 875,
      transform: `translateY(${(1 - enter) * 900}px)`}}>
      {items.map((s, k) => {
        const tk = t0 + k * SLIDE;
        const pin = k === 0 ? 1 : tween(f, tk - 6, tk + 30, INOUT);
        const pout = k === items.length - 1 ? 0 : tween(f, tk + SLIDE - 6, tk + SLIDE + 30, INOUT);
        if (pin === 0 || pout === 1) return null;
        const zoom = mix(1, s.zoom, tween(f, tk + 20, tk + SLIDE + 10, INOUT));
        return (
          <div key={s.src} style={{position: "absolute", inset: 0, borderRadius: 18, overflow: "hidden", background: "#fff",
            border: `1px solid ${C.line}`, boxShadow: "0 2px 6px rgba(23,24,28,.06), 0 30px 80px rgba(23,24,28,.16)",
            transform: `translateX(${(1 - pin) * 1800 - pout * 260}px) scale(${1 - pout * 0.06})`,
            filter: `brightness(${1 - pout * 0.12})`}}>
            <Img src={staticFile(s.src)} style={{width: "100%", display: "block", transformOrigin: s.focus, transform: `scale(${zoom})`}} />
          </div>
        );
      })}
    </div>
  );
};

/* ---------- 01: intro + the platform ---------- */

const PLATFORM: Slide[] = [
  {src: "shot-processes.png", title: "One workspace for every event log", focus: "30% 18%", zoom: 1.12},
  {src: "shot-modules.png", title: "A library of research-backed modules", focus: "35% 35%", zoom: 1.1},
  {src: "shot-hero.png", title: "MATE AI knows your process and the modules", focus: "95% 25%", zoom: 1.22},
];
const I = {morph: 104, agenda: 128, title: 222, header: 290};
export const IntroDur = I.header + 10 + PLATFORM.length * SLIDE;

/** Brand lockup: centered start screen, then shrinks into the top-left corner above the agenda. */
const Brand: React.FC = () => {
  const f = useCurrentFrame();
  const m = tween(f, I.morph, I.morph + 34, INOUT);
  const gone = tween(f, I.header - 6, I.header + 12, INOUT);
  return (
    <div style={{opacity: 1 - gone}}>
      <div style={{position: "absolute", left: 0, top: 0, transformOrigin: "0 0",
        transform: `translate(${mix(890, 120, m)}px, ${mix(310, 52, m)}px) scale(${mix(1, 44 / 140, m)})`}}>
        <LogoMark size={140} at={0} />
      </div>
      <div style={{position: "absolute", left: 0, top: 0, transformOrigin: "0 0",
        transform: `translate(${mix(960, 180, m)}px, ${mix(480, 52, m)}px) translateX(${-50 * (1 - m)}%) scale(${mix(1, 40 / 180, m)})`}}>
        <div style={{display: "flex", fontSize: 180, fontWeight: 700, letterSpacing: -7, lineHeight: 1.1}}>
          {"MATE".split("").map((ch, i) => <Reveal key={i} at={14 + i * 3} dur={30}>{ch}</Reveal>)}
        </div>
      </div>
      <Reveal at={36} out={I.morph - 6} style={{position: "absolute", left: 0, right: 0, top: 700, textAlign: "center"}}>
        <div style={{fontSize: 46, color: C.soft, letterSpacing: -0.5}}>A modular process science platform</div>
      </Reveal>
    </div>
  );
};

export const Intro: React.FC = () => (
  <Backdrop>
    <Brand />
    <Chapter index={0} tIn={I.agenda} tTitle={I.title} tHeader={I.header} />
    <Captions items={PLATFORM.map((s) => s.title)} t0={I.header + 10} step={SLIDE} />
    <Screens items={PLATFORM} t0={I.header + 10} />
  </Backdrop>
);

/* ---------- 02: developing a new module ---------- */

type Step = {label: string; caption: string; tab: number; lines: string[]; hl?: number[]};
const TABS = ["terminal", "manifest.yaml", "module.py"];
const STEPS: Step[] = [
  {label: "Scaffold", caption: "One command scaffolds the module", tab: 0,
    lines: ["$ make new ID=my_module", "", "✓ modules/my_module/", "    manifest.yaml", "    module.py", "    layout.json", "    HOW_TO_USE.md", "    tests/"]},
  {label: "Describe", caption: "A manifest with metadata and your citation", tab: 1, hl: [6, 7, 8],
    lines: ["id: my_module", "name: My Module", "requirements:", "  event_log:", "    required_columns: [case_id, activity, timestamp]", "",
      "source:", "  - title: \"Your paper\"", "    url: https://doi.org/…"]},
  {label: "Implement", caption: "A handler class against the typed SDK", tab: 2, hl: [5, 6],
    lines: ["from mate.sdk import Module, ModuleContext, job, route", "", "class MyModule(Module):", "    id = \"my_module\"", "",
      "    @route.post(\"/recount\")", "    @job(progress=True, title=\"Recount\")", "    async def recount(self, ctx: ModuleContext) -> None:",
      "        await ctx.progress.update(0.0, \"Counting activities\")", "        async with ctx.event_log as log:",
      "            rows = await log.duckdb_fetch(SQL)"]},
  {label: "Run", caption: "Run it locally, shape its page in the Studio", tab: 0, hl: [5],
    lines: ["$ make lite MODULES=my_module", "", "lite: waiting for the API on http://127.0.0.1:8000/health",
      "", "  Web          http://localhost:3000", "  Studio       http://localhost:3000/dev", "  API          http://localhost:8000"]},
];
const DSTEP = 140;
const D = {title: 46, header: 118, t0: 128};
export const DevDur = D.t0 + STEPS.length * DSTEP;

const KW = /(@[\w.]+)|("[^"]*")|\b(from|import|class|async|def|await|with|as|None)\b/g;
/** Minimal syntax colouring for the three file kinds shown. */
export const colorize = (line: string, tab: number): React.ReactNode => {
  if (tab === 0) {
    if (line.startsWith("$ ")) return <><span style={{color: "#8b8e9b"}}>$ </span>{line.slice(2)}</>;
    if (line.startsWith("✓")) return <span style={{color: "#86efac"}}>{line}</span>;
    return <span style={{color: "#b4b6c1"}}>{line}</span>;
  }
  if (tab === 1) {
    const m = line.match(/^(\s*-?\s*)([\w]+)(:)(.*)$/);
    if (!m) return line;
    return <>{m[1]}<span style={{color: "#c4b5fd"}}>{m[2]}</span>{m[3]}<span style={{color: m[4].includes("\"") ? "#f7c8dd" : "#f0f0f4"}}>{m[4]}</span></>;
  }
  const out: React.ReactNode[] = [];
  let last = 0;
  for (const mt of line.matchAll(KW)) {
    out.push(line.slice(last, mt.index));
    out.push(<span key={mt.index} style={{color: mt[1] ? "#c4b5fd" : mt[2] ? "#f7c8dd" : "#93b4fd"}}>{mt[0]}</span>);
    last = mt.index! + mt[0].length;
  }
  out.push(line.slice(last));
  return out;
};

/** What one step writes into the editor: commands type out, files write line by line, then key lines get marked. */
const StepBody: React.FC<{s: Step; t: number; end: number}> = ({s, t, end}) => {
  const f = useCurrentFrame();
  const fade = 1 - tween(f, end - 10, end, INOUT);
  const cmd = s.lines[0].startsWith("$ ");
  const typed = cmd ? Math.max(0, Math.floor((f - t) * 1.4)) : 0;
  const cmdLen = cmd ? s.lines[0].length - 2 : 0;
  const after = cmd ? t + Math.ceil(cmdLen / 1.4) + 8 : t;
  const shown = (i: number) => (cmd && i === 0 ? 1 : tween(f, after + i * 3, after + i * 3 + 14));
  const hl = tween(f, after + s.lines.length * 3 + 18, after + s.lines.length * 3 + 40, INOUT);
  const lastVisible = s.lines.reduce((acc, _, i) => (shown(i) > 0 ? i : acc), 0);
  return (
    <div style={{opacity: fade, padding: "36px 44px", fontFamily: MONO, fontSize: 28, lineHeight: "50px", color: "#f0f0f4"}}>
      {s.lines.map((l, i) => {
        const p = shown(i);
        const text = cmd && i === 0 ? "$ " + l.slice(2, 2 + typed) : l;
        const caret = cmd && i === 0 ? typed < cmdLen || f < after : !cmd && i === lastVisible;
        return (
          <div key={i} style={{position: "relative", whiteSpace: "pre", opacity: p, transform: `translateX(${(1 - p) * -12}px)`}}>
            {s.hl?.includes(i) && <div style={{position: "absolute", left: -40, right: -40, top: 0, bottom: 0, background: "rgba(196,181,253,.16)", transformOrigin: "0 0", transform: `scaleX(${hl})`}} />}
            <span style={{position: "relative"}}>{text ? colorize(text, s.tab) : " "}{caret && <Caret />}</span>
          </div>
        );
      })}
    </div>
  );
};

const Editor: React.FC = () => {
  const f = useCurrentFrame();
  const enter = tween(f, D.t0, D.t0 + 40);
  // Which tab is active, as a float, so the underline glides between tabs.
  let tab = STEPS[0].tab;
  for (let k = 1; k < STEPS.length; k++) tab = mix(tab, STEPS[k].tab, tween(f, D.t0 + k * DSTEP - 8, D.t0 + k * DSTEP + 14, INOUT));
  const TW = 210;
  return (
    <div style={{position: "absolute", left: 600, top: 250, width: 1200, height: 690, borderRadius: 18, overflow: "hidden", background: "#17181c",
      boxShadow: "0 30px 80px rgba(23,24,28,.3)", transform: `translateY(${(1 - enter) * 900}px)`}}>
      <div style={{height: 60, background: "#1f2026", display: "flex", alignItems: "center", paddingLeft: 24, position: "relative"}}>
        {["#ff5f57", "#febc2e", "#28c840"].map((c) => <i key={c} style={{width: 14, height: 14, borderRadius: 7, background: c, marginRight: 9}} />)}
        <div style={{display: "flex", marginLeft: 30, position: "relative"}}>
          {TABS.map((t, i) => (
            <div key={t} style={{width: TW, textAlign: "center", fontFamily: MONO, fontSize: 21,
              color: Math.abs(tab - i) < 0.5 ? "#f0f0f4" : "#6b6f7d"}}>{t}</div>
          ))}
          <div style={{position: "absolute", left: tab * TW + 30, width: TW - 60, bottom: -19, height: 2, background: "#c4b5fd"}} />
        </div>
      </div>
      {STEPS.map((s, k) => {
        const t = D.t0 + k * DSTEP + (k === 0 ? 30 : 14);
        const end = k === STEPS.length - 1 ? 1e9 : D.t0 + (k + 1) * DSTEP;
        return f >= t - 1 && f < end ? <StepBody key={k} s={s} t={t} end={end} /> : null;
      })}
    </div>
  );
};

/** Step list left of the editor; a marker slides to the active step. */
const Steps: React.FC = () => {
  const f = useCurrentFrame();
  let k = 0;
  for (let i = 1; i < STEPS.length; i++) k += tween(f, D.t0 + i * DSTEP - 8, D.t0 + i * DSTEP + 14, INOUT);
  return (
    <div style={{position: "absolute", left: 120, top: 290}}>
      {STEPS.map((s, i) => {
        const near = Math.max(0, 1 - Math.abs(k - i));
        return (
          <Reveal key={s.label} at={D.t0 + 8 + i * 5} style={{height: 92}}>
            <div style={{display: "flex", alignItems: "baseline", gap: 18, paddingTop: 14, opacity: 0.35 + 0.65 * near}}>
              <span style={{fontFamily: MONO, fontSize: 24, color: C.muted}}>{String(i + 1).padStart(2, "0")}</span>
              <span style={{fontSize: 40, fontWeight: 600, letterSpacing: -1}}>{s.label}</span>
            </div>
          </Reveal>
        );
      })}
    </div>
  );
};

export const Develop: React.FC = () => (
  <Backdrop>
    <Chapter index={1} tIn={0} tTitle={D.title} tHeader={D.header} />
    <Captions items={STEPS.map((s) => s.caption)} t0={D.t0} step={DSTEP} />
    <Steps />
    <Editor />
  </Backdrop>
);

/* ---------- 03: using MATE ---------- */

const USING: Slide[] = [
  {src: "shot-dashboard.png", title: "Compose module results into dashboards", focus: "45% 45%", zoom: 1.12},
  {src: "shot-crossmodule.png", title: "Modules build on each other’s results", focus: "50% 88%", zoom: 1.12},
  {src: "shot-mate-ai.png", title: "Ask where the process loses time", focus: "95% 22%", zoom: 1.25},
];
const U = {title: 46, header: 118, t0: 128};
export const UsingDur = U.t0 + USING.length * SLIDE;
export const Using: React.FC = () => (
  <Backdrop>
    <Chapter index={2} tIn={0} tTitle={U.title} tHeader={U.header} />
    <Captions items={USING.map((s) => s.title)} t0={U.t0} step={SLIDE} />
    <Screens items={USING} t0={U.t0} />
  </Backdrop>
);

/* ---------- 04: end screen ---------- */

const URL = "mate.uni-muenster.de";
export const OutroDur = 180;
export const Outro: React.FC = () => {
  const f = useCurrentFrame();
  const pill = tween(f, 34, 58);
  const typed = Math.max(0, Math.floor((f - 44) * 0.9));
  return (
    <Backdrop>
      <div style={{position: "absolute", inset: 0, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center"}}>
        <LogoMark size={110} at={0} />
        <div style={{display: "flex", gap: 30, marginTop: 34, fontSize: 112, fontWeight: 700, letterSpacing: -4, lineHeight: 1.12}}>
          {["Try", "MATE", "yourself"].map((w, i) => <Reveal key={w} at={12 + i * 5} dur={30}>{w}</Reveal>)}
        </div>
        <div style={{marginTop: 44, padding: "22px 44px", borderRadius: 16, background: "#141414", color: "#fff", fontFamily: MONO, fontSize: 52,
          opacity: pill, transform: `translateY(${(1 - pill) * 24}px) scale(${0.94 + 0.06 * pill})`}}>
          {/* fixed width in ch so the text grows left to right without re-centering */}
          <span style={{display: "inline-block", width: `${URL.length + 1}ch`}}>
            {URL.slice(0, typed)}<Caret color="#fff" />
          </span>
        </div>
      </div>
    </Backdrop>
  );
};
