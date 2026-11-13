// Writes the voice-over script (VOICEOVER.md) and subtitles (out/MATE-Demo.srt) on the exact
// timeline of the MATE-Demo composition (src/demo/timeline.mjs). Run after `node tts.mjs`, which
// measures the spoken length of every scene into src/demo/vo.json.
import fs from "node:fs";
import {FPS, buildTimeline} from "./src/demo/timeline.mjs";

const read = (p) => JSON.parse(fs.readFileSync(new URL(p, import.meta.url)));
const script = read("./src/demo/script.json");
const vo = fs.existsSync(new URL("./src/demo/vo.json", import.meta.url)) ? read("./src/demo/vo.json") : {};
const clipLen = {};
for (const f of fs.readdirSync(new URL("./src/cursor/", import.meta.url))) {
  const track = read(`./src/cursor/${f}`);
  clipLen[f.replace(/\.json$/, "")] = track[track.length - 1][0];
}
const T = buildTimeline(script, vo, clipLen);
const total = T[T.length - 1].end;

const mmss = (t) => `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
const srtT = (t) => new Date(Math.max(0, t) * 1000).toISOString().slice(11, 23).replace(".", ",");

let md = `# MATE demo: voice-over script\n\nTotal ${mmss(total)}. Times are when each line starts in the video.\n` +
  `Edit \`src/demo/script.json\`, then run \`node tts.mjs && node voiceover.mjs\`.\n\n`;
let srt = "", n = 0;
for (const s of T) {
  md += `**${mmss(s.voStart)}** · \`${s.id}\`${s.label ? ` · ${s.label}` : ""}\n\n${s.vo ? `> ${s.vo}` : "_(no voice-over)_"}\n\n`;
  if (!s.vo) continue;
  const parts = s.vo.match(/[^.!?]+[.!?]+(\s|$)/g) ?? [s.vo];
  const words = parts.map((p) => p.trim().split(/\s+/).length), sum = words.reduce((a, b) => a + b, 0);
  const span = vo[s.id] ?? s.dur - 1;
  let t = s.voStart;
  parts.forEach((p, i) => {
    const d = (span * words[i]) / sum;
    srt += `${++n}\n${srtT(t)} --> ${srtT(t + d - 0.04)}\n${p.trim()}\n\n`;
    t += d;
  });
}
fs.writeFileSync(new URL("./VOICEOVER.md", import.meta.url), md);
fs.mkdirSync(new URL("./out/", import.meta.url), {recursive: true});
fs.writeFileSync(new URL("./out/MATE-Demo.srt", import.meta.url), srt);
console.log(`VOICEOVER.md + out/MATE-Demo.srt, ${mmss(total)} (${Math.round(total * FPS)} frames)`);
