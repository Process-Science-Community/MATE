// Voice-over: synthesizes one MP3 per scene of src/demo/script.json with ElevenLabs and writes
// their lengths to src/demo/vo.json, which the MATE-Demo timeline uses to fit each scene to its audio.
//   node tts.mjs            (only re-synthesizes segments whose text changed)
//   node tts.mjs --force
import fs from "node:fs";
import crypto from "node:crypto";
import {execFileSync} from "node:child_process";

const VOICE = "XrExE9yKIg1WjnnlVkGX"; // Matilda (premade; Gfpl8Yo74Is0W6cPUWWT needs a paid plan)
const MODEL = "eleven_multilingual_v2";
const SETTINGS = {stability: 0.55, similarity_boost: 0.8, style: 0.1, use_speaker_boost: true, speed: 0.97};

const root = new URL("./", import.meta.url);
const OUT = new URL("public/vo/", root);
const key = (() => {
  const env = process.env.ELEVENLABS_API_KEY || process.env.ELVENLABS_API_KEY;
  if (env) return env;
  // The repo's .env spells it ELVENLABS_API_KEY; accept both spellings.
  const file = fs.readFileSync(new URL("../.env", root), "utf8");
  const m = file.match(/^\s*EL(?:E)?VENLABS_API_KEY\s*=\s*"?([^"\n]+)"?/m);
  if (!m) throw new Error("No ElevenLabs key: set ELEVENLABS_API_KEY or ELVENLABS_API_KEY in ../.env");
  return m[1].trim();
})();

const script = JSON.parse(fs.readFileSync(new URL("src/demo/script.json", root)));
const segs = script.filter((s) => s.vo);
const force = process.argv.includes("--force");
fs.mkdirSync(OUT, {recursive: true});

const durations = {};
for (let i = 0; i < segs.length; i++) {
  const s = segs[i];
  const text = s.tts || s.vo;
  const hash = crypto.createHash("sha1").update(JSON.stringify([VOICE, MODEL, SETTINGS, text])).digest("hex").slice(0, 12);
  const mp3 = new URL(`${s.id}.mp3`, OUT), meta = new URL(`${s.id}.json`, OUT);
  const cached = !force && fs.existsSync(mp3) && fs.existsSync(meta) && JSON.parse(fs.readFileSync(meta)).hash === hash;
  if (!cached) {
    const res = await fetch(`https://api.elevenlabs.io/v1/text-to-speech/${VOICE}?output_format=mp3_44100_128`, {
      method: "POST",
      headers: {"xi-api-key": key, "Content-Type": "application/json", Accept: "audio/mpeg"},
      body: JSON.stringify({
        text, model_id: MODEL, voice_settings: SETTINGS,
        // Neighbouring sentences keep intonation continuous across separately rendered scenes.
        previous_text: segs[i - 1]?.tts || segs[i - 1]?.vo, next_text: segs[i + 1]?.tts || segs[i + 1]?.vo,
      }),
    });
    if (!res.ok) throw new Error(`${s.id}: ElevenLabs ${res.status} ${(await res.text()).slice(0, 300)}`);
    fs.writeFileSync(mp3, Buffer.from(await res.arrayBuffer()));
    fs.writeFileSync(meta, JSON.stringify({hash, text}));
  }
  const sec = +execFileSync("ffprobe", ["-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", mp3.pathname]).toString().trim();
  durations[s.id] = +sec.toFixed(3);
  console.log(`${cached ? "cached" : "voiced"}  ${s.id.padEnd(11)} ${sec.toFixed(1)}s`);
}
fs.writeFileSync(new URL("src/demo/vo.json", root), JSON.stringify(durations, null, 1) + "\n");
console.log(`total speech ${Object.values(durations).reduce((a, b) => a + b, 0).toFixed(1)}s -> src/demo/vo.json`);
