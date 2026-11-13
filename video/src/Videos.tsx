import React from "react";
import {AbsoluteFill, Sequence, interpolate, useCurrentFrame} from "remotion";
import {Agenda, Backdrop, C, Caption, Fade, Logo, MONO, Rise, SectionOpener, Shot, SANS, useIn} from "./ui";

export const FPS = 30;
const OPEN = 75;

/** 1) Start screen -> animates into the three-part agenda. */
export const IntroDur = 270;
export const Intro: React.FC = () => {
  const f = useCurrentFrame();
  const m = interpolate(f, [100, 140], [0, 1], {extrapolateLeft: "clamp", extrapolateRight: "clamp"});
  const e = m * m * (3 - 2 * m);
  return (
    <Backdrop>
      <AbsoluteFill style={{alignItems: "center", justifyContent: "center", opacity: 1 - e, transform: `translateY(${-e * 120}px) scale(${1 - 0.15 * e})`}}>
        <Rise><Logo size={150} /></Rise>
        <Rise delay={10}><div style={{fontSize: 170, fontWeight: 700, letterSpacing: -8, marginTop: 16}}>MATE</div></Rise>
        <Rise delay={22}><div style={{fontSize: 44, color: C.soft, marginTop: 4}}>A modular process science platform</div></Rise>
        <Rise delay={40}><div style={{fontSize: 26, color: C.muted, marginTop: 36, letterSpacing: 3}}>DEMO PRESENTATION</div></Rise>
      </AbsoluteFill>
      <AbsoluteFill style={{justifyContent: "center", paddingLeft: 240, opacity: e}}>
        <div style={{position: "absolute", top: 90, left: 240, display: "flex", alignItems: "center", gap: 20}}>
          <Logo size={56} /><span style={{fontSize: 40, fontWeight: 700, letterSpacing: -1}}>MATE</span>
        </div>
        {f >= 100 && <Agenda active={-1} delay={116} />}
      </AbsoluteFill>
    </Backdrop>
  );
};

/** Section 1: the platform. */
const S1 = [
  {src: "shot-processes.png", kicker: "Workspace", title: "Import XES, CSV or OCEL logs in one workspace"},
  {src: "shot-modules.png", kicker: "Module library", title: "17 analysis modules, most backed by research"},
  {src: "shot-hero.png", kicker: "MATE AI", title: "Ask questions, get answers grounded in your log"},
];
const SLIDE = 105;
const slides = (items: {src: string; kicker: string; title: string}[]) => (
  <>
    {items.map((s, i) => (
      <Sequence key={s.src} from={OPEN + i * SLIDE} durationInFrames={SLIDE + 6}>
        <Fade dur={SLIDE + 6}>
          <AbsoluteFill style={{alignItems: "center", paddingTop: 70}}><Shot src={s.src} dur={SLIDE} /></AbsoluteFill>
          <Caption kicker={s.kicker} title={s.title} />
        </Fade>
      </Sequence>
    ))}
  </>
);
export const PlatformDur = OPEN + S1.length * SLIDE;
export const Platform: React.FC = () => (
  <Backdrop>
    <Sequence durationInFrames={OPEN}><SectionOpener index={0} dur={OPEN} /></Sequence>
    {slides(S1)}
  </Backdrop>
);

/** Section 2: developing a module (terminal + code). */
const Code: React.FC<{title: string; lines: string[]; start: number; speed?: number}> = ({title, lines, start, speed = 2.2}) => {
  const f = useCurrentFrame();
  const p = useIn(start - 10, 18);
  const total = lines.join("\n").length;
  const n = Math.max(0, Math.floor((f - start) * speed * 2));
  let shown = Math.min(n, total);
  const out: string[] = [];
  for (const l of lines) { out.push(l.slice(0, Math.max(0, shown))); shown -= l.length + 1; }
  return (
    <div style={{width: 1180, borderRadius: 18, overflow: "hidden", background: "#17181c", opacity: p, transform: `translateY(${(1 - p) * 40}px)`,
      boxShadow: "0 24px 70px rgba(23,24,28,.28)"}}>
      <div style={{padding: "16px 24px", background: "#222328", color: "#8b8e9b", fontFamily: MONO, fontSize: 22, display: "flex", gap: 10, alignItems: "center"}}>
        {["#ff5f57", "#febc2e", "#28c840"].map((c) => <i key={c} style={{width: 14, height: 14, borderRadius: 7, background: c}} />)}
        <span style={{marginLeft: 16}}>{title}</span>
      </div>
      <pre style={{margin: 0, padding: "32px 40px", fontFamily: MONO, fontSize: 32, lineHeight: 1.55, color: "#f0f0f4", minHeight: 360}}>
        {out.map((l, i) => <div key={i} style={{whiteSpace: "pre"}}>{l || " "}</div>)}
      </pre>
    </div>
  );
};
const D2 = [
  {kicker: "1 · Scaffold", title: "One command creates the module", file: "terminal", lines: ["$ make new ID=my_module PANEL=1", "", "✓ modules/my_module/", "  manifest.yaml  module.py  layout.json  panel/"]},
  {kicker: "2 · Describe", title: "A manifest carries metadata and your citation", file: "manifest.yaml", lines: ["id: my_module", "name: My Module", "category: advanced", "requirements:", "  event_log:", "    required_columns: [case_id, activity, timestamp]", "source:", "  - title: \"Your paper\"", "    url: https://doi.org/..."]},
  {kicker: "3 · Implement", title: "A handler class against the typed SDK", file: "module.py", lines: ["class MyModule(Module):", "    id = \"my_module\"", "", "    @route.post(\"/recount\")", "    @job(progress=True)", "    async def recount(self, ctx):", "        await ctx.progress.update(0.5, \"Counting\")"]},
  {kicker: "4 · Run", title: "Preview it live in lite dev mode and the Studio", file: "terminal", lines: ["$ make lite MODULES=my_module", "", "web   http://localhost:3000", "module registered, no restart needed"]},
];
const D2SLIDE = 150;
export const DevDur = OPEN + D2.length * D2SLIDE;
export const Develop: React.FC = () => (
  <Backdrop>
    <Sequence durationInFrames={OPEN}><SectionOpener index={1} dur={OPEN} /></Sequence>
    {D2.map((s, i) => (
      <Sequence key={i} from={OPEN + i * D2SLIDE} durationInFrames={D2SLIDE + 6}>
        <Fade dur={D2SLIDE + 6}>
          <AbsoluteFill style={{alignItems: "center", paddingTop: 150}}><Code title={s.file} lines={s.lines} start={14} /></AbsoluteFill>
          <Caption kicker={s.kicker} title={s.title} />
        </Fade>
      </Sequence>
    ))}
  </Backdrop>
);

/** Section 3: using MATE. */
const S3 = [
  {src: "shot-dashboard.png", kicker: "Dashboards", title: "Compose module widgets into shared dashboards"},
  {src: "shot-crossmodule.png", kicker: "Cross-module", title: "Import a log once, run any module on it"},
  {src: "shot-mate-ai.png", kicker: "MATE AI", title: "From raw event log to defensible insight"},
];
export const UsingDur = OPEN + S3.length * SLIDE;
export const Using: React.FC = () => (
  <Backdrop>
    <Sequence durationInFrames={OPEN}><SectionOpener index={2} dur={OPEN} /></Sequence>
    {slides(S3)}
  </Backdrop>
);

/** End screen. */
export const OutroDur = 180;
export const Outro: React.FC = () => (
  <Backdrop>
    <AbsoluteFill style={{alignItems: "center", justifyContent: "center", fontFamily: SANS}}>
      <Rise><Logo size={110} /></Rise>
      <Rise delay={8}><div style={{fontSize: 110, fontWeight: 700, letterSpacing: -4, marginTop: 20}}>Try MATE yourself</div></Rise>
      <Rise delay={22}>
        <div style={{marginTop: 40, padding: "22px 52px", borderRadius: 16, background: "#141414", color: "#fff", fontSize: 54, fontFamily: MONO}}>mate.uni-muenster.de</div>
      </Rise>
      <Rise delay={36}><div style={{fontSize: 30, color: C.muted, marginTop: 36}}>Import an event log. See your process in minutes.</div></Rise>
    </AbsoluteFill>
  </Backdrop>
);
