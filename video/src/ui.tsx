import React from "react";
import {AbsoluteFill, Easing, interpolate, useCurrentFrame} from "remotion";

export const C = {
  bg: "#fdfdfd", ink: "#17181c", soft: "#494c57", muted: "#6b6f7d", line: "#e7e8ee",
  lav: "rgba(196,181,253,0.5)", rose: "rgba(247,200,221,0.5)", sky: "rgba(186,210,253,0.42)",
};
export const SANS = '-apple-system, "SF Pro Display", "Helvetica Neue", Arial, sans-serif';
export const MONO = 'ui-monospace, "SF Mono", Menlo, monospace';
export const SECTIONS = ["The platform", "Developing a new module", "Using MATE"];

export const EXPO = Easing.bezier(0.16, 1, 0.3, 1); // fast start, long settle
export const INOUT = Easing.bezier(0.65, 0, 0.35, 1); // for moves between two resting states
const EXIT = Easing.bezier(0.7, 0, 0.84, 0);

/** 0..1 progress between frames a and b, clamped and eased. */
export const tween = (f: number, a: number, b: number, ease = EXPO) =>
  interpolate(f, [a, b], [0, 1], {easing: ease, extrapolateLeft: "clamp", extrapolateRight: "clamp"});
export const mix = (a: number, b: number, t: number) => a + (b - a) * t;

export const Backdrop: React.FC<{children?: React.ReactNode}> = ({children}) => {
  const f = useCurrentFrame();
  const blob = (x: number, y: number, c: string, s: number) => (
    <div style={{position: "absolute", left: x + Math.sin(f / 140 + s) * 40, top: y + Math.cos(f / 170 + s) * 30,
      width: 1000, height: 1000, borderRadius: "50%", background: c, filter: "blur(180px)"}} />
  );
  return (
    <AbsoluteFill style={{background: C.bg, fontFamily: SANS, color: C.ink, overflow: "hidden"}}>
      {blob(-350, -400, C.lav, 0)}{blob(1250, -300, C.sky, 2)}{blob(600, 650, C.rose, 4)}
      {children}
    </AbsoluteFill>
  );
};

/** Masked line reveal: text rises out of an invisible baseline, and drops out upward at `out`. */
export const Reveal: React.FC<{at: number; out?: number; dur?: number; children: React.ReactNode; style?: React.CSSProperties}> =
  ({at, out, dur = 24, children, style}) => {
    const f = useCurrentFrame();
    const i = tween(f, at, at + dur);
    const o = out === undefined ? 0 : tween(f, out, out + 14, EXIT);
    const settled = i === 1 && o === 0;
    return (
      <div style={{overflow: settled ? "visible" : "hidden", ...style}}>
        <div style={{transform: `translateY(${(1 - i) * 115 - o * 115}%)`, whiteSpace: "nowrap"}}>{children}</div>
      </div>
    );
  };

/** The MATE mark: three outlined squares and one filled one, assembled square by square. */
export const LogoMark: React.FC<{size: number; at?: number}> = ({size, at = -100}) => {
  const f = useCurrentFrame();
  const pos = [[8, 8], [36, 8], [8, 36], [36, 36]];
  return (
    <svg viewBox="0 0 64 64" width={size} height={size} fill="none" style={{display: "block", overflow: "visible"}}>
      {pos.map(([x, y], i) => {
        const p = tween(f, at + i * 5, at + i * 5 + 26);
        const fill = i === 3 ? tween(f, at + 22, at + 34) : 0;
        return (
          <rect key={i} x={x} y={y} width={20} height={20} rx={5.5} stroke="#141414" strokeWidth={2.5}
            fill={`rgba(20,20,20,${fill})`}
            style={{transformBox: "fill-box", transformOrigin: "center", opacity: p > 0 ? 1 : 0,
              transform: `translateY(${(1 - p) * 14}px) scale(${0.4 + 0.6 * p}) rotate(${(1 - p) * -45}deg)`}} />
        );
      })}
    </svg>
  );
};

/** Blinking caret. */
export const Caret: React.FC<{color?: string}> = ({color = "#f0f0f4"}) => {
  const f = useCurrentFrame();
  return <span style={{display: "inline-block", width: "0.55em", height: "1.1em", verticalAlign: "-0.2em", marginLeft: 2,
    background: color, opacity: Math.floor(f / 16) % 2 ? 0 : 0.9}} />;
};
