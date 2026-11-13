import React from "react";
import {AbsoluteFill, Audio, Img, OffthreadVideo, Sequence, getStaticFiles, interpolate, staticFile, useCurrentFrame} from "remotion";
import {Backdrop, C, Caret, INOUT, LogoMark, MONO, Reveal, SANS, mix, tween} from "../ui";
import {colorize} from "../Videos";
import SCRIPT from "./script.json";
import VO from "./vo.json";
import {CODE, CURSORS, TERMINALS} from "./content";
import {FPS, XF, buildTimeline} from "./timeline.mjs";

export {FPS};
type Scene = {id: string; dur: number; vo: string; label?: string; clip?: string; trim?: number; clipAt?: number; min?: number};
type Placed = Scene & {rate: number; from: number; frames: number; start: number; voStart: number};
const SCENES = SCRIPT as Scene[];
const CLIP_LEN = Object.fromEntries(Object.entries(CURSORS).map(([k, v]) => [k, v[v.length - 1][0]]));
export const TIMELINE: Placed[] = buildTimeline(SCENES, VO as Record<string, number>, CLIP_LEN);
const hasFile = (name: string) => getStaticFiles().some((s) => s.name === name);
export const DemoDur = TIMELINE[TIMELINE.length - 1].from + TIMELINE[TIMELINE.length - 1].frames;

const chapterOf = (id: string) => {
  const i = SCENES.findIndex((s) => s.id === id);
  const ch = SCENES.slice(0, i + 1).filter((s) => /^ch\d$/.test(s.id)).length;
  return ch ? `0${ch} ${["Build a module", "Share it", "Use MATE"][ch - 1]}` : "";
};

/* ---------------- screen recording with a camera that follows the cursor ---------------- */

type Cam = {zoom: [number, number][]; fixed?: [number, number]; lead?: number};
const CAMS: Record<string, Cam> = {
  library: {zoom: [[0, 1.12], [2.5, 1.12], [3.5, 1.0], [8.5, 1.0], [10, 1.2]]},
  studio: {zoom: [[0, 1.0], [1, 1.32]]},
  settings: {zoom: [[0, 1.0], [1.5, 1.08]], fixed: [940, 600]},
  pr: {zoom: [[0, 1.2]]},
  temporal: {zoom: [[0, 1.15], [6, 1.15], [8, 1.05]]},
  ai: {zoom: [[0, 1.0], [1.5, 1.25]]},
  complexity: {zoom: [[3.6, 1.0], [5.2, 1.2], [11, 1.2], [19, 1.04]]}, // slow pull-back while the voice-over finishes
  pot: {zoom: [[0, 1.0], [2.5, 1.22]]},
  cv4cdd: {zoom: [[0, 1.15], [9, 1.15], [10.5, 1.3], [18, 1.3], [25, 1.08]]},
};

const at = (keys: [number, number][], t: number) => {
  if (t <= keys[0][0]) return keys[0][1];
  for (let i = 1; i < keys.length; i++) {
    const [t1, v1] = keys[i], [t0, v0] = keys[i - 1];
    if (t < t1) return mix(v0, v1, INOUT((t - t0) / (t1 - t0)));
  }
  return keys[keys.length - 1][1];
};
/** Cursor position at t, averaged over a window so the camera drifts instead of jerking. */
const camCenter = (track: number[][], t: number): [number, number] => {
  const pos = (tt: number) => {
    let i = track.findIndex((p) => p[0] >= tt);
    if (i <= 0) return i === 0 ? [track[0][1], track[0][2]] : [track[track.length - 1][1], track[track.length - 1][2]];
    const a = track[i - 1], b = track[i], k = (tt - a[0]) / Math.max(0.001, b[0] - a[0]);
    return [mix(a[1], b[1], k), mix(a[2], b[2], k)];
  };
  let x = 0, y = 0, n = 0;
  for (let d = -1.0; d <= 0.6; d += 0.1) { const [px, py] = pos(t + d); x += px; y += py; n++; }
  return [x / n, y / n];
};

/** A screen recording, optionally trimmed at the start and slowed (rate < 1) to cover a longer voice-over. */
const Clip: React.FC<{name: string; rate?: number; trim?: number}> = ({name, rate = 1, trim = 0}) => {
  const f = useCurrentFrame();
  const t = trim + (f / FPS) * rate; // position in the recording
  if (!hasFile(`clips/${name}.mp4`)) return <Pending name={name} />;
  const ended = t >= (CLIP_LEN[name] ?? 0) - 0.1;
  const cam = CAMS[name] ?? {zoom: [[0, 1]]};
  const s = at(cam.zoom, t);
  const [cx, cy] = cam.fixed ?? (CURSORS[name] ? camCenter(CURSORS[name], t) : [960, 540]);
  // Keep the zoomed frame inside the picture.
  const tx = Math.min(0, Math.max(1920 - 1920 * s, 960 - cx * s));
  const ty = Math.min(0, Math.max(1080 - 1080 * s, 540 - cy * s));
  // Past the recording's end, hold its last frame (a still, since <Freeze> counts frames absolutely).
  const video = !ended
    ? <OffthreadVideo src={staticFile(`clips/${name}.mp4`)} muted playbackRate={rate} startFrom={Math.round(trim * FPS)}
        style={{width: 1920, height: 1080}} />
    : <Img src={staticFile(`stills/${name}-last.png`)} style={{width: 1920, height: 1080}} />;
  return (
    <AbsoluteFill style={{background: "#fff", overflow: "hidden"}}>
      <div style={{transformOrigin: "0 0", transform: `translate(${tx}px, ${ty}px) scale(${s})`}}>
        {video}
      </div>
    </AbsoluteFill>
  );
};

const Pending: React.FC<{name: string}> = ({name}) => (
  <Backdrop>
    <AbsoluteFill style={{alignItems: "center", justifyContent: "center", fontFamily: MONO, fontSize: 40, color: C.muted}}>
      clip "{name}" pending
    </AbsoluteFill>
  </Backdrop>
);

/** Small chapter pill, bottom left, over recordings. */
const Pill: React.FC<{chapter: string; label: string}> = ({chapter, label}) => {
  const f = useCurrentFrame();
  const p = tween(f, 14, 36);
  return (
    <div style={{position: "absolute", left: 40, bottom: 40, display: "flex", alignItems: "center", gap: 14, padding: "14px 24px",
      borderRadius: 14, background: "rgba(20,20,24,.86)", color: "#fff", fontSize: 26, fontWeight: 500,
      opacity: p, transform: `translateY(${(1 - p) * 20}px)`, boxShadow: "0 10px 30px rgba(0,0,0,.18)"}}>
      <span style={{fontFamily: MONO, fontSize: 21, color: "#b4b6c1"}}>{chapter}</span>
      <span style={{width: 1, height: 22, background: "rgba(255,255,255,.25)"}} />
      <span>{label}</span>
    </div>
  );
};

/** Citation card that slides in on the right. */
const Paper: React.FC<{at: number; kicker: string; title: string; authors: string; venue: string; link: string; extra?: string}> =
  ({at: a, kicker, title, authors, venue, link, extra}) => {
    const f = useCurrentFrame();
    const p = tween(f, a, a + 26);
    if (f < a) return null;
    return (
      <div style={{position: "absolute", left: 40, bottom: 118, width: 700, padding: "30px 34px", borderRadius: 20, background: "rgba(255,255,255,.97)",
        boxShadow: "0 2px 6px rgba(23,24,28,.08), 0 30px 80px rgba(23,24,28,.22)", border: `1px solid ${C.line}`,
        transform: `translateX(${-(1 - p) * 780}px)`}}>
        <div style={{fontFamily: MONO, fontSize: 19, letterSpacing: 2, color: C.muted, textTransform: "uppercase"}}>{kicker}</div>
        <div style={{fontSize: 30, fontWeight: 650, lineHeight: 1.25, marginTop: 10, letterSpacing: -0.4}}>{title}</div>
        <div style={{fontSize: 23, color: C.soft, marginTop: 12}}>{authors}</div>
        <div style={{fontSize: 21, color: C.muted, marginTop: 4}}>{venue}</div>
        <div style={{fontFamily: MONO, fontSize: 21, marginTop: 16, color: "#4f46e5"}}>↗ {link}</div>
        {extra && <div style={{fontFamily: MONO, fontSize: 19, marginTop: 6, color: C.muted}}>{extra}</div>}
      </div>
    );
  };

/* ---------------- terminal and editor ---------------- */

type Step = {cmd: string; out?: string[]; at: number; cwd?: string};
const Terminal: React.FC<{steps: Step[]; title?: string}> = ({steps, title = "zsh — MATE"}) => {
  const f = useCurrentFrame();
  const enter = tween(f, 0, 26);
  const CPS = 26; // typed characters per second
  const rows: React.ReactNode[] = [];
  steps.forEach((s, i) => {
    const t0 = s.at * FPS;
    if (f < t0) return;
    const typed = Math.min(s.cmd.length, Math.floor(((f - t0) / FPS) * CPS));
    const done = t0 + (s.cmd.length / CPS) * FPS + 8;
    const next = steps[i + 1] ? steps[i + 1].at * FPS : Infinity;
    rows.push(
      <div key={`c${i}`} style={{whiteSpace: "pre"}}>
        <span style={{color: "#86efac"}}>{s.cwd ?? "~/MATE"}</span><span style={{color: "#8b8e9b"}}> $ </span>
        <span>{s.cmd.slice(0, typed)}</span>{f < next && (typed < s.cmd.length || !s.out?.length) && <Caret />}
      </div>,
    );
    (s.out ?? []).forEach((l, j) => {
      const p = tween(f, done + j * 2, done + j * 2 + 10);
      if (p > 0) rows.push(
        <div key={`o${i}-${j}`} style={{whiteSpace: "pre", opacity: p, color: l.startsWith("✓") || / passed| valid|is up/.test(l) ? "#86efac" : "#b4b6c1"}}>
          {l || " "}
        </div>,
      );
    });
  });
  return (
    <Backdrop>
      <div style={{position: "absolute", left: 160, top: 120, width: 1600, height: 840, borderRadius: 20, overflow: "hidden", background: "#17181c",
        boxShadow: "0 30px 90px rgba(23,24,28,.35)", opacity: enter, transform: `translateY(${(1 - enter) * 60}px)`}}>
        <div style={{height: 58, background: "#1f2026", display: "flex", alignItems: "center", padding: "0 24px", gap: 10}}>
          {["#ff5f57", "#febc2e", "#28c840"].map((c) => <i key={c} style={{width: 14, height: 14, borderRadius: 7, background: c}} />)}
          <span style={{flex: 1, textAlign: "center", fontFamily: MONO, fontSize: 21, color: "#8b8e9b", marginRight: 70}}>{title}</span>
        </div>
        <div style={{padding: "30px 40px", fontFamily: MONO, fontSize: 29, lineHeight: "46px", color: "#f0f0f4",
          display: "flex", flexDirection: "column", justifyContent: "flex-end", height: 840 - 58 - 60}}>
          {rows}
        </div>
      </div>
    </Backdrop>
  );
};

type Pane = {file: string; tab: number; lines: string[]; from: number; to: number; hl?: [number, number, number][]};
const TABS = ["terminal", "manifest.yaml", "module.py"];
/** `stretch` scales the pane timings when the scene runs longer or shorter than designed. */
const Editor: React.FC<{panes: Pane[]; stretch?: number}> = ({panes, stretch = 1}) => {
  const f = useCurrentFrame();
  const t = f / FPS / stretch;
  const enter = tween(f, 0, 26);
  const cur = panes.find((p) => t >= p.from && t < p.to) ?? panes[panes.length - 1];
  return (
    <Backdrop>
      <div style={{position: "absolute", left: 140, top: 90, width: 1640, height: 900, borderRadius: 20, overflow: "hidden", background: "#17181c",
        boxShadow: "0 30px 90px rgba(23,24,28,.35)", opacity: enter, transform: `translateY(${(1 - enter) * 60}px)`}}>
        <div style={{height: 58, background: "#1f2026", display: "flex", alignItems: "center", paddingLeft: 24}}>
          {["#ff5f57", "#febc2e", "#28c840"].map((c) => <i key={c} style={{width: 14, height: 14, borderRadius: 7, background: c, marginRight: 9}} />)}
          <div style={{display: "flex", marginLeft: 30}}>
            {panes.filter((p, i, a) => a.findIndex((q) => q.file === p.file) === i).map((p) => (
              <div key={p.file} style={{padding: "0 26px", fontFamily: MONO, fontSize: 21, lineHeight: "58px",
                color: p.file === cur.file ? "#f0f0f4" : "#6b6f7d", borderBottom: p.file === cur.file ? "2px solid #c4b5fd" : "2px solid transparent"}}>
                modules/activity_summary/{p.file}
              </div>
            ))}
          </div>
        </div>
        {panes.map((p) => {
          const vis = t >= p.from - 0.01 && t < p.to;
          if (!vis) return null;
          const lf = (t - p.from) * FPS;
          return (
            <div key={p.file + p.from} style={{padding: "26px 0", fontFamily: MONO, fontSize: 23, lineHeight: "33px", color: "#f0f0f4"}}>
              {p.lines.map((l, i) => {
                const rp = tween(lf, i * 1.2, i * 1.2 + 12);
                const band = (p.hl ?? []).reduce((acc, [a, b, s]) => (i >= a && i <= b ? Math.max(acc, tween(t, s, s + 0.7, INOUT)) : acc), 0);
                return (
                  <div key={i} style={{position: "relative", whiteSpace: "pre", padding: "0 44px 0 92px", opacity: rp, transform: `translateX(${(1 - rp) * -10}px)`}}>
                    <div style={{position: "absolute", inset: 0, background: "rgba(196,181,253,.17)", transformOrigin: "0 0", transform: `scaleX(${band})`}} />
                    <span style={{position: "absolute", left: 30, width: 44, textAlign: "right", color: "#4a4c55"}}>{i + 1}</span>
                    <span style={{position: "relative"}}>{l ? colorize(l, p.tab) : " "}</span>
                  </div>
                );
              })}
            </div>
          );
        })}
      </div>
    </Backdrop>
  );
};

/* ---------------- title cards ---------------- */

const Intro: React.FC = () => {
  const f = useCurrentFrame();
  const m = tween(f, 150, 190, INOUT);
  const items = ["Build a module", "Share it", "Use modules on a real process"];
  return (
    <Backdrop>
      <div style={{position: "absolute", inset: 0, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center",
        transform: `translateY(${-m * 120}px) scale(${1 - 0.2 * m})`}}>
        <LogoMark size={130} at={0} />
        <div style={{display: "flex", fontSize: 170, fontWeight: 700, letterSpacing: -7, lineHeight: 1.1, marginTop: 20}}>
          {"MATE".split("").map((ch, i) => <Reveal key={i} at={14 + i * 3} dur={30}>{ch}</Reveal>)}
        </div>
        <Reveal at={40}><div style={{fontSize: 48, color: C.soft, letterSpacing: -0.5}}>A modular process science platform</div></Reveal>
      </div>
      <div style={{position: "absolute", left: 0, right: 0, top: 760, display: "flex", justifyContent: "center", gap: 70}}>
        {items.map((s, i) => (
          <Reveal key={s} at={200 + i * 8}>
            <div style={{display: "flex", alignItems: "baseline", gap: 16}}>
              <span style={{fontFamily: MONO, fontSize: 26, color: C.muted}}>0{i + 1}</span>
              <span style={{fontSize: 40, fontWeight: 600, letterSpacing: -1}}>{s}</span>
            </div>
          </Reveal>
        ))}
      </div>
    </Backdrop>
  );
};

const ChapterCard: React.FC<{n: number; title: string}> = ({n, title}) => (
  <Backdrop>
    <div style={{position: "absolute", left: 240, top: 400}}>
      <Reveal at={2}><div style={{fontFamily: MONO, fontSize: 40, color: C.muted}}>0{n}</div></Reveal>
      <Reveal at={6} dur={26}><div style={{fontSize: 140, fontWeight: 650, letterSpacing: -5, lineHeight: 1.15}}>{title}</div></Reveal>
    </div>
  </Backdrop>
);

const Synergy: React.FC = () => {
  const f = useCurrentFrame();
  const a = tween(f, 0, 30), b = tween(f, 14, 44), arrow = tween(f, 40, 70, INOUT);
  const card = (src: string, label: string, p: number, x: number, crop: string) => (
    <div style={{position: "absolute", left: x, top: 250, width: 760, opacity: p, transform: `translateY(${(1 - p) * 50}px)`}}>
      <div style={{fontSize: 30, fontWeight: 600, marginBottom: 18}}>{label}</div>
      <div style={{width: 760, height: 470, borderRadius: 18, overflow: "hidden", border: `1px solid ${C.line}`, background: "#fff",
        boxShadow: "0 2px 6px rgba(23,24,28,.06), 0 30px 80px rgba(23,24,28,.16)"}}>
        <Img src={staticFile(src)} style={{width: 1920 * 0.62, objectFit: "cover", transform: crop, transformOrigin: "0 0"}} />
      </div>
    </div>
  );
  return (
    <Backdrop>
      {card("stills/cv4cdd.png", "CV4CDD finds the drift", a, 150, "translate(-60px, -40px)")}
      {card("stills/pot.png", "Performance Over Time shows it", b, 1010, "translate(-60px, -300px)")}
      <div style={{position: "absolute", left: 930, top: 470, width: 60, height: 4, background: C.ink, transformOrigin: "0 50%", transform: `scaleX(${arrow})`}} />
      <div style={{position: "absolute", left: 980, top: 460, width: 0, height: 0, borderTop: "12px solid transparent", borderBottom: "12px solid transparent",
        borderLeft: `18px solid ${C.ink}`, opacity: arrow}} />
      <Reveal at={60} style={{position: "absolute", left: 0, right: 0, top: 860, textAlign: "center"}}>
        <div style={{fontSize: 46, fontWeight: 600, letterSpacing: -1}}>One module’s result, inside another module’s view</div>
      </Reveal>
    </Backdrop>
  );
};

/** General path of a contribution: folder -> pull request -> review -> live for everyone, citation attached. */
const Contribution: React.FC = () => {
  const f = useCurrentFrame();
  const steps = [
    {k: "modules/your_method/", t: "One folder", d: "manifest, handler, page, guide, tests"},
    {k: "GitHub", t: "Pull request", d: "against the MATE repository"},
    {k: "MATE team", t: "Review", d: "manifest, tests and guide checked"},
    {k: "mate.uni-muenster.de", t: "Live for every user", d: "with the next deployment"},
  ];
  const W = 380, G = 56, X0 = (1920 - (4 * W + 3 * G)) / 2;
  const active = Math.min(3, Math.floor(Math.max(0, f - 20) / 38));
  const card = tween(f, 175, 205);
  return (
    <Backdrop>
      <Reveal at={2} style={{position: "absolute", left: X0, top: 150}}>
        <div style={{fontSize: 56, fontWeight: 650, letterSpacing: -1.6}}>From your paper to every MATE user</div>
      </Reveal>
      {steps.map((st, i) => {
        const p = tween(f, 12 + i * 38, 40 + i * 38);
        const on = i <= active;
        const line = tween(f, 30 + i * 38, 56 + i * 38, INOUT);
        return (
          <React.Fragment key={st.t}>
            <div style={{position: "absolute", left: X0 + i * (W + G), top: 300, width: W, height: 230, padding: "28px 30px", boxSizing: "border-box",
              borderRadius: 20, background: "#fff", border: `1.5px solid ${on ? C.ink : C.line}`, opacity: p,
              transform: `translateY(${(1 - p) * 40}px)`, boxShadow: "0 2px 6px rgba(23,24,28,.05), 0 20px 50px rgba(23,24,28,.10)"}}>
              <div style={{fontFamily: MONO, fontSize: 20, color: C.muted}}>{String(i + 1).padStart(2, "0")} · {st.k}</div>
              <div style={{fontSize: 40, fontWeight: 650, letterSpacing: -1, marginTop: 18}}>{st.t}</div>
              <div style={{fontSize: 23, color: C.soft, marginTop: 10, lineHeight: 1.3}}>{st.d}</div>
            </div>
            {i < 3 && (
              <div style={{position: "absolute", left: X0 + i * (W + G) + W + 8, top: 412, width: G - 16, height: 3, background: C.ink,
                transformOrigin: "0 50%", transform: `scaleX(${line})`}} />
            )}
          </React.Fragment>
        );
      })}
      <div style={{position: "absolute", left: X0, top: 600, width: 4 * W + 3 * G, padding: "30px 36px", boxSizing: "border-box", borderRadius: 20,
        background: "rgba(255,255,255,.96)", border: `1px solid ${C.line}`, boxShadow: "0 2px 6px rgba(23,24,28,.06), 0 30px 80px rgba(23,24,28,.14)",
        opacity: card, transform: `translateY(${(1 - card) * 40}px)`, display: "flex", alignItems: "center", gap: 40}}>
        <div style={{fontFamily: MONO, fontSize: 20, letterSpacing: 2, color: C.muted, width: 300}}>CITED WHEREVER THE MODULE APPEARS</div>
        <div style={{flex: 1}}>
          <div style={{fontSize: 30, fontWeight: 600}}>Your Name et al. Your paper title. Your venue, 2026.</div>
          <div style={{fontFamily: MONO, fontSize: 22, color: "#4f46e5", marginTop: 8}}>↗ doi.org/10.xxxx/your-paper</div>
        </div>
      </div>
    </Backdrop>
  );
};

const URL = "mate.uni-muenster.de";
const Outro: React.FC = () => {
  const f = useCurrentFrame();
  const wip = tween(f, 0, 30);
  const m = tween(f, 130, 165, INOUT);
  const pill = tween(f, 190, 214);
  const typed = Math.max(0, Math.floor((f - 200) * 0.9));
  return (
    <Backdrop>
      <div style={{position: "absolute", inset: 0, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center",
        opacity: 1 - m, transform: `translateY(${-m * 60}px)`}}>
        <Reveal at={4}><div style={{fontFamily: MONO, fontSize: 30, letterSpacing: 3, color: C.muted}}>WORK IN PROGRESS</div></Reveal>
        <Reveal at={12} dur={28}><div style={{fontSize: 96, fontWeight: 700, letterSpacing: -3.5, marginTop: 18, opacity: wip}}>MATE keeps evolving.</div></Reveal>
      </div>
      {f >= 140 && (
        <div style={{position: "absolute", inset: 0, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center"}}>
          <LogoMark size={100} at={140} />
          <div style={{display: "flex", gap: 26, marginTop: 30, fontSize: 92, fontWeight: 700, letterSpacing: -3.5, lineHeight: 1.12}}>
            {["Try", "MATE", "or", "contribute"].map((w, i) => <Reveal key={w} at={152 + i * 5} dur={28}>{w}</Reveal>)}
          </div>
          <div style={{marginTop: 42, padding: "22px 44px", borderRadius: 16, background: "#141414", color: "#fff", fontFamily: MONO, fontSize: 52,
            opacity: pill, transform: `translateY(${(1 - pill) * 24}px) scale(${0.94 + 0.06 * pill})`}}>
            <span style={{display: "inline-block", width: `${URL.length + 1}ch`}}>{URL.slice(0, typed)}<Caret color="#fff" /></span>
          </div>
          <Reveal at={250} style={{marginTop: 30}}>
            <div style={{fontFamily: MONO, fontSize: 28, color: C.muted}}>github.com/Process-Science-Community/MATE</div>
          </Reveal>
        </div>
      )}
    </Backdrop>
  );
};

/* ---------------- assembly ---------------- */

const body = (s: (typeof TIMELINE)[number]) => {
  const pill = s.label ? <Pill chapter={chapterOf(s.id)} label={s.label} /> : null;
  switch (s.id) {
    case "intro": return <Intro />;
    case "ch1": return <ChapterCard n={1} title="Build a module" />;
    case "ch2": return <ChapterCard n={2} title="Share it" />;
    case "ch3": return <ChapterCard n={3} title="Use MATE" />;
    case "setup": case "scaffold": case "test": case "push": return <><Terminal steps={TERMINALS[s.id]} />{pill}</>;
    case "code": return <><Editor panes={CODE.code} stretch={s.dur / 21} />{pill}</>;
    case "settings": return (
      <>
        <Sequence durationInFrames={Math.round(s.clipAt! * FPS)}><Editor panes={CODE.settings} /></Sequence>
        <Sequence from={Math.round(s.clipAt! * FPS) - XF}><Fade><Clip name="settings" rate={s.rate} /></Fade></Sequence>
        {pill}
      </>
    );
    case "synergy": return <><Synergy />{pill}</>;
    case "contrib": return <><Contribution />{pill}</>;
    case "outro": return <Outro />;
    default: return (
      <>
        <Clip name={s.clip!} rate={s.rate} trim={s.trim} />
        {pill}
        {s.id === "complexity" && <Paper at={Math.round(177 / s.rate)} kicker="Implements" title="The connection between process complexity of event sequences and models discovered by process mining"
          authors="A. Augusto, J. Mendling, M. Vidgof, B. Wurm" venue="Information Sciences 598, 2022" link="doi.org/10.1016/j.ins.2022.03.072" />}
        {s.id === "cv4cdd" && <Paper at={Math.round(330 / s.rate)} kicker="Implements" title="Looking for Change: A Computer Vision Approach for Concept Drift Detection in Process Mining"
          authors="A. Kraus, H. van der Aa" venue="BPM 2024, LNCS, Springer" link="doi.org/10.1007/978-3-031-70396-6_16"
          extra="data: huggingface.co/datasets/pm-science/cv4cdd_4d" />}
        {s.id === "temporal" && <Paper at={150} kicker="Contributed via pull request #13" title="Temporal Mapper: Transition networks in simulated and real neural dynamics"
          authors="M. Zhang, S. Chowdhury, M. Saggar" venue="Network Neuroscience 7(2), 2023" link="doi.org/10.1162/netn_a_00301" />}
      </>
    );
  }
};

const Fade: React.FC<{children: React.ReactNode}> = ({children}) => {
  const f = useCurrentFrame();
  return <AbsoluteFill style={{opacity: interpolate(f, [0, XF], [0, 1], {extrapolateRight: "clamp"})}}>{children}</AbsoluteFill>;
};

export const Demo: React.FC = () => (
  <AbsoluteFill style={{background: C.bg, fontFamily: SANS, color: C.ink}}>
    {TIMELINE.map((s) => (
      <Sequence key={s.id} from={s.from} durationInFrames={s.frames} name={s.id}>
        <Fade>{body(s)}</Fade>
        {hasFile(`vo/${s.id}.mp3`) && (VO as Record<string, number>)[s.id] && (
          <Sequence from={Math.round((s.voStart - s.start) * FPS)} name={`vo:${s.id}`}>
            <Audio src={staticFile(`vo/${s.id}.mp3`)} />
          </Sequence>
        )}
      </Sequence>
    ))}
  </AbsoluteFill>
);
