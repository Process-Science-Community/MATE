import React from "react";
import {AbsoluteFill, Img, interpolate, spring, staticFile, useCurrentFrame, useVideoConfig} from "remotion";

export const C = {
  bg: "#fdfdfd", ink: "#17181c", soft: "#494c57", muted: "#6b6f7d", line: "#e7e8ee", panel: "#f7f7f9",
  lav: "rgba(196,181,253,0.55)", rose: "rgba(247,200,221,0.6)", sky: "rgba(186,210,253,0.45)",
};
export const SANS = '-apple-system, "SF Pro Display", "Helvetica Neue", Arial, sans-serif';
export const MONO = 'ui-monospace, "SF Mono", Menlo, monospace';

export const SECTIONS = ["The platform", "Developing a new module", "Using MATE"];

/** Soft pastel backdrop as on the landing page. */
export const Backdrop: React.FC<{children?: React.ReactNode}> = ({children}) => {
  const f = useCurrentFrame();
  const blob = (x: number, y: number, c: string, s: number) => (
    <div style={{position: "absolute", left: x + Math.sin(f / 90 + s) * 30, top: y + Math.cos(f / 110 + s) * 24,
      width: 900, height: 900, borderRadius: "50%", background: c, filter: "blur(160px)"}} />
  );
  return (
    <AbsoluteFill style={{background: C.bg, fontFamily: SANS, color: C.ink, overflow: "hidden"}}>
      {blob(-250, -300, C.lav, 0)}{blob(1300, -200, C.sky, 2)}{blob(700, 600, C.rose, 4)}
      {children}
    </AbsoluteFill>
  );
};

export const useIn = (delay = 0, damping = 200) => {
  const f = useCurrentFrame();
  const {fps} = useVideoConfig();
  return spring({frame: f - delay, fps, config: {damping}});
};

export const Logo: React.FC<{size: number}> = ({size}) => <Img src={staticFile("mate-icon-black.svg")} style={{width: size, height: size}} />;

/** Fades/slides children up. */
export const Rise: React.FC<{delay?: number; y?: number; children: React.ReactNode; style?: React.CSSProperties}> = ({delay = 0, y = 30, children, style}) => {
  const p = useIn(delay);
  return <div style={{opacity: p, transform: `translateY(${(1 - p) * y}px)`, ...style}}>{children}</div>;
};

export const Fade: React.FC<{dur: number; children: React.ReactNode}> = ({dur, children}) => {
  const f = useCurrentFrame();
  const o = interpolate(f, [dur - 12, dur], [1, 0], {extrapolateLeft: "clamp"});
  return <AbsoluteFill style={{opacity: o}}>{children}</AbsoluteFill>;
};

/** Browser-style frame around a screenshot, with slow zoom. */
export const Shot: React.FC<{src: string; dur: number; from?: string}> = ({src, dur, from = "50% 0%"}) => {
  const f = useCurrentFrame();
  const p = useIn(0, 18);
  const z = interpolate(f, [0, dur], [1, 1.06]);
  return (
    <div style={{width: 1500, height: 780, borderRadius: 20, overflow: "hidden", background: "#fff",
      boxShadow: "0 2px 6px rgba(23,24,28,.06), 0 24px 70px rgba(23,24,28,.16)", border: `1px solid ${C.line}`,
      opacity: p, transform: `translateY(${(1 - p) * 60}px) scale(${0.96 + 0.04 * p})`}}>
      <Img src={staticFile(src)} style={{width: "100%", height: "100%", objectFit: "cover", objectPosition: from, transform: `scale(${z})`, transformOrigin: from}} />
    </div>
  );
};

export const Caption: React.FC<{kicker: string; title: string; delay?: number}> = ({kicker, title, delay = 6}) => (
  <div style={{position: "absolute", left: 0, right: 0, bottom: 56, textAlign: "center"}}>
    <Rise delay={delay}>
      <div style={{fontSize: 22, letterSpacing: 4, textTransform: "uppercase", color: C.muted}}>{kicker}</div>
      <div style={{fontSize: 44, fontWeight: 600, letterSpacing: -1, marginTop: 8}}>{title}</div>
    </Rise>
  </div>
);

/** Agenda list. `active` = index highlighted (or -1 for all equal). */
export const Agenda: React.FC<{active: number; delay?: number; layout?: "list" | "focus"}> = ({active, delay = 0}) => {
  const f = useCurrentFrame();
  const {fps} = useVideoConfig();
  return (
    <div style={{display: "flex", flexDirection: "column", gap: 20}}>
      {SECTIONS.map((s, i) => {
        const p = spring({frame: f - delay - i * 8, fps, config: {damping: 200}});
        const on = active < 0 || active === i;
        return (
          <div key={s} style={{display: "flex", alignItems: "baseline", gap: 28, opacity: p * (on ? 1 : 0.28),
            transform: `translateX(${(1 - p) * 80}px)`}}>
            <span style={{fontFamily: MONO, fontSize: 30, color: C.muted, width: 56}}>{String(i + 1).padStart(2, "0")}</span>
            <span style={{fontSize: 72, fontWeight: 600, letterSpacing: -2}}>{s}</span>
          </div>
        );
      })}
    </div>
  );
};

/** Section opener: agenda dims to the active item, which then grows to a full-screen title. */
export const SectionOpener: React.FC<{index: number; dur: number}> = ({index, dur}) => {
  const f = useCurrentFrame();
  const t = interpolate(f, [34, 62], [0, 1], {extrapolateLeft: "clamp", extrapolateRight: "clamp"});
  const e = t * t * (3 - 2 * t);
  return (
    <Fade dur={dur}>
      <div style={{position: "absolute", left: 240, top: 0, bottom: 0, display: "flex", alignItems: "center", opacity: 1 - e}}>
        <Agenda active={index} />
      </div>
      <AbsoluteFill style={{alignItems: "center", justifyContent: "center", opacity: e, transform: `scale(${0.94 + 0.06 * e})`}}>
        <div style={{fontFamily: MONO, fontSize: 36, color: C.muted}}>{String(index + 1).padStart(2, "0")}</div>
        <div style={{fontSize: 130, fontWeight: 650, letterSpacing: -4, marginTop: 8}}>{SECTIONS[index]}</div>
      </AbsoluteFill>
    </Fade>
  );
};
