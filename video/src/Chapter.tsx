import React from "react";
import {interpolateColors, useCurrentFrame} from "remotion";
import {C, INOUT, MONO, SECTIONS, mix, tween} from "./ui";

// Three resting states of the active row. Label: x, y, scale. Number: left/top in label units, scale.
const AGENDA = {s: 1, nl: -100, nt: 22, ns: 1};
const TITLE = {x: 240, y: 480, s: 1.7, nl: 2, nt: -42, ns: 0.63}; // 1.7 keeps the longest title inside 1920px
const HEADER = {x: 172, y: 50, s: 0.42, nl: -124, nt: 8, ns: 1.9};

/**
 * The agenda and its chapter title are one set of elements: the agenda lists all three
 * sections, the active row moves and grows into the chapter title, then shrinks into the
 * top-left header that stays over the chapter's content.
 *   tIn: rows reveal   tTitle: active row becomes the title   tHeader: title becomes the header
 */
export const Chapter: React.FC<{index: number; tIn: number; tTitle: number; tHeader: number}> = ({index, tIn, tTitle, tHeader}) => {
  const f = useCurrentFrame();
  const dim = tween(f, tTitle - 26, tTitle - 6);
  const a = tween(f, tTitle, tTitle + 34, INOUT);
  const b = tween(f, tHeader, tHeader + 32, INOUT);
  const m = (k: "s" | "nl" | "nt" | "ns") => mix(mix(AGENDA[k], TITLE[k], a), HEADER[k], b);

  return (
    <>
      {SECTIONS.map((label, i) => {
        const rev = tween(f, tIn + i * 6, tIn + i * 6 + 26);
        const rowY = 394 + i * 110;
        if (i !== index) {
          // Other rows fade back while the active one is picked, then slip away left.
          const gone = tween(f, tTitle + (i > index ? 3 : 0), tTitle + 22, INOUT);
          if (gone === 1) return null;
          return <Row key={label} n={i} label={label} rev={rev} x={240 - gone * 80} y={rowY} s={1}
            nl={AGENDA.nl} nt={AGENDA.nt} ns={1} opacity={(1 - 0.72 * dim) * (1 - gone)} color={C.ink} />;
        }
        return <Row key={label} n={i} label={label} rev={rev}
          x={mix(mix(240, TITLE.x, a), HEADER.x, b)} y={mix(mix(rowY, TITLE.y, a), HEADER.y, b)} s={m("s")}
          nl={m("nl")} nt={m("nt")} ns={m("ns")} opacity={1} color={interpolateColors(b, [0, 1], [C.ink, C.soft])} />;
      })}
    </>
  );
};

const Row: React.FC<{n: number; label: string; rev: number; x: number; y: number; s: number;
  nl: number; nt: number; ns: number; opacity: number; color: string}> =
  ({n, label, rev, x, y, s, nl, nt, ns, opacity, color}) => (
    <div style={{position: "absolute", left: 0, top: 0, opacity, color,
      transform: `translate(${x}px, ${y}px) scale(${s})`, transformOrigin: "0 0"}}>
      <div style={{position: "absolute", left: nl, top: nt, overflow: rev < 1 ? "hidden" : "visible"}}>
        <div style={{fontFamily: MONO, fontSize: 30, color: C.muted, transformOrigin: "0 0",
          transform: `translateY(${(1 - rev) * 120}%) scale(${ns})`}}>{String(n + 1).padStart(2, "0")}</div>
      </div>
      <div style={{overflow: rev < 1 ? "hidden" : "visible"}}>
        <div style={{fontSize: 72, lineHeight: 1.1, fontWeight: 600, letterSpacing: -2, whiteSpace: "nowrap",
          transform: `translateY(${(1 - rev) * 115}%)`}}>{label}</div>
      </div>
    </div>
  );
