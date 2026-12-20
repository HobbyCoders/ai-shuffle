import { describe, expect, it, vi } from 'vitest';
import source from './voicePlayback.worklet.js?raw';

/** The shipped processor, run with a fake audio thread at `rate` Hz. */
function player(rate = 48000) {
 class Processor { port: any = { onmessage: null, postMessage: vi.fn() }; }
 let Constructor: any;
 new Function('AudioWorkletProcessor', 'sampleRate', 'registerProcessor', source)(Processor, rate, (_name: string, cls: any) => { Constructor = cls; });
 const node = new Constructor();
 const push = (pcm: Int16Array) => node.port.onmessage({ data: { type: 'pcm', pcm: pcm.buffer } });
 /** Render `ms` of output; returns the samples. */
 const render = (ms: number) => {
  const out: number[] = [];
  for (let left = Math.round(rate * ms / 1000); left > 0; left -= 128) {
   const block = new Float32Array(Math.min(128, left));
   node.process([], [[block]]);
   out.push(...block);
  }
  return out;
 };
 const messages = (type: string) => node.port.postMessage.mock.calls.map(([m]: any[]) => m).filter((m: any) => m.type === type);
 return { node, push, render, messages };
}
const frame = (value: number, ms = 100) => new Int16Array(24 * ms).fill(value);
/** `count` frames of `ms` each carrying one continuous ramp (never 0), and the ramp itself. */
function ramp(count: number, ms: number) {
 const all = Int16Array.from({ length: count * 24 * ms }, (_, n) => 1 + (n % 32000));
 return { all, frames: Array.from({ length: count }, (_, k) => all.subarray(k * 24 * ms, (k + 1) * 24 * ms).slice()) };
}
/**
 * Deliver `frames` at `arrivals` (ms) while the device plays in 10 ms steps.
 * Returns every output sample and, per 10 ms step, whether it played speech
 * and whether the player said it was speaking at the end of that step.
 */
function deliver(p: ReturnType<typeof player>, frames: Int16Array[], arrivals: number[], totalMs: number) {
 const out: number[] = [], steps: { sound: boolean; speaking: boolean }[] = [];
 let k = 0;
 for (let t = 0; t < totalMs; t += 10) {
  while (k < frames.length && arrivals[k] <= t) p.push(frames[k++]);
  const chunk = p.render(10);
  for (const v of chunk) out.push(v);
  steps.push({ sound: chunk.some(v => v !== 0), speaking: !!p.messages('speaking').at(-1)?.active });
 }
 return { out, steps };
}

describe('voice playback worklet', () => {
 it('drops queued speech on provider barge-in and accepts the next reply', () => {
  const p = player();
  p.push(frame(8000, 500));
  p.render(100);
  p.node.port.onmessage({ data: { type: 'clear' } });
  expect(p.render(100).every(v => v === 0)).toBe(true);
  expect(p.messages('speaking').at(-1)).toEqual({ type: 'speaking', active: false });
  p.push(frame(4000, 100));
  expect(p.render(500).some(v => v !== 0)).toBe(true);
 });
 it('plays the end of a reply to its last sample, even below the jitter target', () => {
  const p = player();
  p.push(frame(8000, 60)); // the short tail of a reply
  const out = p.render(1000);
  expect(out.filter(v => v !== 0)).toHaveLength(60 * 48);
  expect(p.messages('speaking')).toEqual([{ type: 'speaking', active: true }, { type: 'speaking', active: false }]);
 });

 it.each([400, 1500])('sheds only excess silence after a %i ms stall, never the end of a reply', stall => {
  const p = player(96000);
  // A continuous WebRTC track keeps sending 20 ms frames between replies.
  const frames = Array.from({ length: 240 }, (_, k) => frame(
   k < 20 ? 8000 : k === 22 || k === 62 ? 1 : k >= 200 ? 4000 : 0, 20));
  // The end of the first reply lands in the catch-up burst.
  const arrivals = frames.map((_, k) => k < 16 ? k * 20 : Math.max(320 + stall, k * 20));
  const { out } = deliver(p, frames, arrivals, 6500);
  const played = out.filter((_, i) => i % 4 === 0).map(v => v * 32768);
  expect(played.filter(v => v === 8000)).toHaveLength(400 * 24);
  // Even a one-bit sound queued beyond 600 ms of zeros blocks the trim.
  const quietSounds = played.flatMap((v, i) => v === 1 ? [i] : []);
  expect(quietSounds).toHaveLength(40 * 24);
  expect(quietSounds[20 * 24] - quietSounds[0]).toBe(800 * 24);
  expect(played.filter(v => v === 4000)).toHaveLength(800 * 24);
  const lag = played.indexOf(4000) - 200 * 480;
  // A long stall returns to idle rather than raising the underrun target.
  expect(p.node.underruns).toBe(stall === 400 ? 1 : 0);
  expect(lag).toBeGreaterThanOrEqual(p.node.target - 480);
  expect(lag).toBeLessThanOrEqual(p.node.target);
 });

 // A WebRTC track streams 20 ms frames between replies too: digital silence,
 // or the low noise Opus decoding leaves. The queue never runs dry.
 it.each([['digital silence', 0], ['codec noise', 60]])(
  'stops speaking during continuous %s between replies and speaks again for the next', (_name, noise) => {
   const p = player();
   const pcm = (k: number) => {
    // 1 s of speech (with a 140 ms pause inside), 4 s of quiet, 1 s of speech.
    const speech = (k < 50 && !(k >= 20 && k < 27)) || (k >= 250 && k < 300);
    return Int16Array.from({ length: 480 }, (_, n) => speech ? (n % 2 ? 6000 : -6000) : (n % 2 ? noise : -noise));
   };
   const frames = Array.from({ length: 350 }, (_, k) => pcm(k));
   const { steps } = deliver(p, frames, frames.map((_, k) => k * 20), 7100);
   const at = (ms: number) => steps[ms / 10].speaking;
   expect(p.node.underruns).toBe(0);
   expect(p.node.droppedMs).toBe(0);
   // Played continuously from the first frame on: never starved in between.
   expect(['playing', 'buffering']).toContain(p.node.state);
   expect(at(500)).toBe(true); // the short pause inside a reply keeps the grace
   expect(at(1600)).toBe(false); // quiet is playing, so "Hearing you…" can show
   expect(at(4000)).toBe(false);
   expect(at(5600)).toBe(true);
   expect(p.messages('speaking')).toEqual([
    { type: 'speaking', active: true }, { type: 'speaking', active: false },
    { type: 'speaking', active: true }, { type: 'speaking', active: false }]);
   // Off within the grace after the last audible sample, not when the queue empties.
   const offAt = steps.findIndex((s, i) => i > 100 && !s.speaking) * 10;
   expect(offAt).toBeGreaterThan(1000 + 150);
   expect(offAt).toBeLessThan(1000 + 150 + 250 + 60);
  });

 it.each([48000, 44100, 16000])('plays 24 kHz speech at the right speed on a %i Hz device', rate => {
  const p = player(rate);
  p.push(frame(8000, 500));
  const played = p.render(1500).filter(v => v !== 0).length;
  expect(Math.abs(played - rate / 2)).toBeLessThanOrEqual(2);
 });

 it('counts an underrun and holds more audio afterwards', () => {
  const p = player();
  p.push(frame(8000, 200));
  p.render(300); // ran dry
  p.push(frame(8000)); // speech resumes: that gap was an underrun
  p.render(1000);
  expect(p.messages('stats').at(-1)).toMatchObject({ underruns: 1, targetMs: 200 });
 });

 // A provider that sends speech faster than real time (#731): a 27 s reply in
 // 5 s, Grok's observed 37 frames of ~0.73 s over 19 s, and sentences sent in
 // quick clumps with pauses between them.
 const bursts = {
  '27 s in 5 s': { count: 270, ms: 100, at: (k: number) => k * 5000 / 270 },
  'Grok pacing': { count: 37, ms: 730, at: (k: number) => k * 19000 / 37 },
  'sentence clumps': { count: 300, ms: 100, at: (k: number) => Math.floor(k / 60) * 2500 + (k % 60) * 400 / 60 },
 };
 it.each(Object.entries(bursts).flatMap(([name, b]) => [24000, 48000].map(rate => [name, rate, b] as const)))(
  'plays a burst (%s) in full and in order on a %i Hz device', (_name, rate, b) => {
   const p = player(rate);
   const { all, frames } = ramp(b.count, b.ms);
   const seconds = all.length / 24000;
   const { out, steps } = deliver(p, frames, frames.map((_, k) => b.at(k)), (seconds + 2) * 1000);
   const first = out.findIndex(v => v !== 0), last = out.findLastIndex(v => v !== 0);
   const run = out.slice(first, last + 1);
   // One run with no gap, no speed-up and nothing dropped.
   expect(run.length).toBe(all.length * rate / 24000);
   expect(run.every(v => v !== 0)).toBe(true);
   // Every sample, in order (at 48 kHz the in-between outputs are interpolated).
   const played = run.filter((_, i) => i % (rate / 24000) === 0).map(v => Math.round(v * 32768));
   expect(played.findIndex((v, i) => v !== all[i])).toBe(-1);
   expect(p.node.droppedMs).toBe(0);
   expect(p.messages('stats').every((m: any) => m.droppedMs === 0)).toBe(true);
   expect(Math.max(...p.messages('stats').map((m: any) => m.maxLeadMs))).toBeGreaterThan(1000);
   // Speaking from the first sample to the last, then off once.
   expect(steps.filter(s => s.sound).every(s => s.speaking)).toBe(true);
   expect(p.messages('speaking')).toEqual([{ type: 'speaking', active: true }, { type: 'speaking', active: false }]);
  });

 it('still cuts the late clump released after a stall in the middle of a reply', () => {
  const p = player();
  for (let i = 1; i <= 20; i++) { p.push(frame(i * 100)); p.render(100); } // 2 s in real time
  p.render(8000); // the main thread stalls for 8 s; the player runs dry
  for (let i = 21; i <= 120; i++) p.push(frame(i * 100)); // 10 s of speech released at once
  const values = p.render(6000).map(v => Math.round(v * 32768)).filter(v => v > 0 && v % 100 === 0);
  const frames = [...new Set(values)].map(v => v / 100);
  expect(frames).toEqual(Array.from({ length: frames.length }, (_, i) => frames[0] + i));
  expect(frames[0]).toBeGreaterThan(21);
  expect(frames.at(-1)).toBe(120);
  expect(p.node.droppedMs).toBeGreaterThan(5000);
 });
});
