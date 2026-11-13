// One timeline for the video (Demo.tsx) and the subtitles (voiceover.mjs): each scene lasts as
// long as the longest of its visual minimum, its screen recording and its voice-over.
export const FPS = 30;
export const XF = 10; // crossfade frames between scenes
export const LEAD = 0.6; // seconds of picture before the voice starts
export const TAIL = 0.9; // seconds of picture after it ends
const MAX_SLOW = 0.8; // a recording may play down to 80% speed to cover a longer voice-over
const MAX_FAST = 1.4; // ...or up to 140% so a short voice-over does not wait for it

/** script: script.json, vo: {id: seconds}, clipLen: {clip: seconds} */
export function buildTimeline(script, vo, clipLen) {
  let at = 0;
  return script.map((s, i) => {
    const len = s.clip ? Math.max(0, (clipLen[s.clip] ?? 0) - (s.trim ?? 0)) : 0;
    const at0 = s.clipAt ?? 0;
    const speech = vo[s.id] ? vo[s.id] + LEAD + TAIL : s.vo ? s.dur : 0;
    // The voice sets the pace; a recording is sped up or slowed down within limits to match it.
    const dur = Math.max(s.min ?? (s.vo ? 0 : s.dur), speech, len ? at0 + len / (s.maxRate ?? MAX_FAST) : 0);
    const rate = len ? Math.min(s.maxRate ?? MAX_FAST, Math.max(MAX_SLOW, len / Math.max(0.1, dur - at0 - 0.3))) : 1;
    const from = Math.max(0, at - (i ? XF : 0));
    const frames = Math.round(dur * FPS) + (i ? XF : 0);
    at = from + frames;
    return {...s, dur, rate, from, frames, start: from / FPS, end: (from + frames) / FPS, voStart: from / FPS + (i ? XF / FPS : 0) + LEAD};
  });
}
