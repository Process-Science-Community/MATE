// Writes the voice-over script (VOICEOVER.md) and subtitles (out/MATE-Demo.srt) from
// src/demo/script.json, on the same timeline as the MATE-Demo composition.
import fs from "node:fs";
const S = JSON.parse(fs.readFileSync(new URL("./src/demo/script.json", import.meta.url)));
const FPS = 30, XF = 10;
let at = 0;
const T = S.map((s, i) => {
  const from = Math.max(0, at - (i ? XF : 0)), frames = Math.round(s.dur * FPS) + (i ? XF : 0);
  at = from + frames;
  return {...s, start: from / FPS, end: (from + frames) / FPS};
});
const mmss = (t) => `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
const srtT = (t) => new Date(t * 1000).toISOString().slice(11, 23).replace(".", ",");

let md = `# MATE demo: voice-over script\n\nTotal ${mmss(at / FPS)}. Each block starts at the time shown; read it in the scene's window.\n` +
  `Pace: about 2.3 words per second. Regenerate with \`node voiceover.mjs\` after editing \`src/demo/script.json\`.\n\n`;
let srt = "", n = 0;
for (const s of T) {
  md += `**${mmss(s.start)}–${mmss(s.end)}** · \`${s.id}\`${s.label ? ` · ${s.label}` : ""}\n\n${s.vo ? `> ${s.vo}` : "_(no voice-over)_"}\n\n`;
  if (!s.vo) continue;
  const parts = s.vo.match(/[^.!?]+[.!?]+/g) ?? [s.vo];
  const words = parts.map((p) => p.trim().split(/\s+/).length), total = words.reduce((a, b) => a + b, 0);
  let t = s.start + 0.4;
  const span = s.end - s.start - 0.8;
  parts.forEach((p, i) => {
    const d = (span * words[i]) / total;
    srt += `${++n}\n${srtT(t)} --> ${srtT(t + d - 0.05)}\n${p.trim()}\n\n`;
    t += d;
  });
}
fs.writeFileSync(new URL("./VOICEOVER.md", import.meta.url), md);
fs.mkdirSync(new URL("./out/", import.meta.url), {recursive: true});
fs.writeFileSync(new URL("./out/MATE-Demo.srt", import.meta.url), srt);
console.log(`VOICEOVER.md + out/MATE-Demo.srt, ${mmss(at / FPS)}`);
