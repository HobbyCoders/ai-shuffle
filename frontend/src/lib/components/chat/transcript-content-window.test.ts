import { describe, expect, it } from 'vitest';
import { createTranscriptWindow, dominantReadingIndex, jumpTargetMounted, rowsAround, type TranscriptRange } from './transcript-window';

describe('nested transcript mount budget', () => {
 it('pages older beside a growing reply that fills the budget, which stays while it is on screen', () => {
  let rows = [
   { index: 2, getBoundingClientRect: () => ({ top: -24, bottom: 106 }) },
   { index: 3, getBoundingClientRect: () => ({ top: 106, bottom: 4000 }) }
  ];
  const viewport = { top: 0, bottom: 622 };
  let costs = [1000, 8000, 1000, 2000];
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000,
   getReadingIndex: () => dominantReadingIndex(rows, viewport, row => row.index),
   getVisibleRange: () => rowsAround(rows, viewport, row => row.index) });
  window.onStreamingChange(true);
  expect(window.setItemCount(4)).toEqual({ start: 0, end: 4 });
  window.setItemCount(4, { followTail: false });
  costs = [1000, 8000, 1000, 6000];
  expect(window.setItemCount(4, { followTail: false })).toEqual({ start: 2, end: 4 });
  // One row more than the budget has room for: a step that added none left the
  // reader at a dead end, and dropping the reply moved what they were reading.
  const paged = window.loadOlder();
  expect(paged).toEqual({ start: 1, end: 4 });
  // The running chat then reprices: those rows are still on screen.
  expect(window.setItemCount(4, { followTail: false })).toBe(paged);
  // Once the reply is out of sight the next step lets it go.
  rows = [{ index: 1, getBoundingClientRect: () => ({ top: -100, bottom: 5000 }) }];
  expect(window.loadOlder()).toEqual({ start: 0, end: 3 });
 });
 it.each(['older', 'newer'] as const)('always takes in a row on the way %s and never drops one in sight', way => {
  // Rows of every price, in every arrangement the reader can stand in.
  const prices = [70, 300, 5000, 11_900, 20_000];
  for (let seed = 1; seed <= 400; seed++) {
   let state = seed * 7919;
   const below = (n: number) => (state = (state * 48271) % 2147483647) % n;
   const costs = Array.from({ length: 40 }, () => prices[below(prices.length)]);
   let seen: TranscriptRange = { start: 0, end: 0 };
   const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000, getVisibleRange: () => seen });
   window.setItemCount(costs.length);
   let range = way === 'older' ? window.visibleRange : window.restoreRange({ start: 0, end: 1 });
   for (let steps = 0; way === 'older' ? range.start > 0 : range.end < costs.length; steps++) {
    expect(steps).toBeLessThan(costs.length);
    const from = way === 'older' ? range.start : Math.max(range.start, range.end - 1 - below(3));
    seen = { start: from, end: Math.min(range.end, from + 1 + below(3)) };
    const next = way === 'older' ? window.loadOlder() : window.extendNewer();
    expect(way === 'older' ? next.start < range.start : next.end > range.end).toBe(true);
    expect(next.start <= seen.start && next.end >= seen.end).toBe(true);
    const used = costs.slice(next.start, next.end).reduce((sum, cost) => sum + cost, 0);
    const forced = costs.slice(Math.min(seen.start, next.start), Math.max(seen.end, next.end))
     .reduce((sum, cost) => sum + cost, 0);
    // Over the budget only for the rows in sight and the one next to them.
    if (used > 12000) {
     expect(used).toBe(forced);
     expect(next.end - next.start).toBeLessThanOrEqual(way === 'older' ? seen.end - range.start + 1 : range.end - seen.start + 1);
    }
    range = next;
   }
  }
 });
 it('comes back to the same rows after a visit to another chat, over the budget or not', () => {
  const costs = [300, 300, 70, 20_000, 70, 300];
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000, getReadingIndex: () => 3,
   getVisibleRange: () => ({ start: 3, end: 4 }) });
  window.setItemCount(costs.length);
  window.windowAround(3);
  const saved = window.loadOlder();
  expect(saved).toEqual({ start: 2, end: 4 });
  window.setItemCount(2, { newSession: true });
  window.setItemCount(costs.length, { newSession: true });
  const restored = window.restoreRange(saved);
  expect(restored).toEqual(saved);
  // And the chat's next words do not take them away.
  expect(window.setItemCount(costs.length, { followTail: false })).toBe(restored);
 });
 it('keeps the rows in sight under the outer cap, and an explicit selection before them', () => {
  const window = createTranscriptWindow({ cap: 4, step: 2, getVisibleRange: () => ({ start: 6, end: 9 }) });
  window.setItemCount(10);
  expect(window.loadOlder()).toEqual({ start: 5, end: 9 });
  const selecting = createTranscriptWindow({ cap: 4, step: 2, getVisibleRange: () => ({ start: 6, end: 10 }),
   getPinnedRange: () => ({ start: 6, end: 8 }) });
  selecting.setItemCount(10);
  expect(selecting.loadOlder()).toEqual({ start: 4, end: 8 });
 });
 it('keeps the trailing mounted reply through same-count streaming growth when no viewport is available', () => {
  let costs = [6000, 2000, 2000];
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000 });
  window.onStreamingChange(true);
  expect(window.setItemCount(3)).toEqual({ start: 0, end: 3 });
  window.setItemCount(3, { followTail: false });
  costs = [6000, 2000, 6000];
  expect(window.setItemCount(3, { followTail: false })).toEqual({ start: 1, end: 3 });
  expect(window.selectionLimited).toBe(false);
 });
 it.each([0, 1, 2])('keeps visible reading row %i, not an arbitrary range edge, when content is repriced', reading => {
  let costs = [6000, 2000, 2000];
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000, getReadingIndex: () => reading });
  window.setItemCount(3);
  window.setItemCount(3, { followTail: false });
  costs = [6000, 2000, 6000];
  const range = window.setItemCount(3, { followTail: false });
  expect(range.start).toBeLessThanOrEqual(reading);
  expect(range.end).toBeGreaterThan(reading);
  expect(costs.slice(range.start, range.end).reduce((sum, cost) => sum + cost, 0)).toBeLessThanOrEqual(12000);
  expect(window.selectionLimited).toBe(false);
 });
 it('evicts the offscreen prefix before a visible reply below the first reading row', () => {
  let costs = [6000, 2000, 2000];
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000, getReadingIndex: () => 1 });
  window.setItemCount(3);
  window.setItemCount(3, { followTail: false });
  costs = [6000, 2000, 6000];
  expect(window.setItemCount(3, { followTail: false })).toEqual({ start: 1, end: 3 });
 });
 it('resolves a reading key against the new vector after a prepend and allows explicit navigation away', () => {
  let costs = [6000, 2000, 2000], reading = 2;
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000, getReadingIndex: () => reading });
  window.setItemCount(3);
  window.setItemCount(3, { followTail: false });
  costs = [2000, 6000, 2000, 6000]; reading = 3;
  expect(window.setItemCount(4, { followTail: false })).toEqual({ start: 2, end: 4 });
  expect(window.windowAround(0)).toEqual({ start: 0, end: 3 });
 });
 it('keeps an oversize reading reply intact on its own instead of truncating or evicting it', () => {
  let costs = [6000, 2000, 2000];
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000, getReadingIndex: () => 2 });
  window.setItemCount(3);
  window.setItemCount(3, { followTail: false });
  costs = [6000, 2000, 13000];
  expect(window.setItemCount(3, { followTail: false })).toEqual({ start: 2, end: 3 });
  expect(window.selectionLimited).toBe(false);
 });
 it('uses clipped coverage, ignores unresolved/offscreen rows, and keeps the first equal candidate', () => {
  const row = (index: number, top: number, bottom: number) => ({ index, getBoundingClientRect: () => ({ top, bottom }) });
  const rows = [row(0, -2000, -1), row(1, -2000, 10), row(2, 10, 600), row(-1, 0, 800), row(3, 10, 600)];
  expect(dominantReadingIndex(rows, { top: 0, bottom: 800 }, row => row.index)).toBe(2);
  expect(dominantReadingIndex(rows, { top: 0, bottom: 0 }, row => row.index)).toBeNull();
  expect(dominantReadingIndex([], { top: 0, bottom: 800 }, () => 0)).toBeNull();
 });
 it('protects the reading key when a hidden view resumes after content growth', () => {
  let costs = [6000, 2000, 2000];
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000, getReadingIndex: () => 2 });
  window.setItemCount(3);
  window.setItemCount(3, { followTail: false, hidden: true });
  costs = [6000, 2000, 6000];
  expect(window.setItemCount(3, { followTail: false, hidden: true })).toEqual({ start: 0, end: 3 });
  expect(window.pauseWhenHidden(false)).toEqual({ start: 1, end: 3 });
 });
 it.each([
  { costs: [64, 6000, 64, 9000], previous: { start: 0, end: 3 }, expected: { start: 2, end: 4 }, direction: 'newer' },
  { costs: [9000, 64, 6000, 64], previous: { start: 1, end: 4 }, expected: { start: 0, end: 2 }, direction: 'older' }
 ] as const)('retains the largest affordable overlap when $direction is blocked by a heterogeneous body', ({ costs, previous, expected, direction }) => {
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000 });
  window.setItemCount(costs.length);
  expect(window.restoreRange(previous)).toEqual(previous);
  const next = direction === 'newer' ? window.extendNewer() : window.extendOlder();
  expect(next).toEqual(expected);
  expect(Math.min(previous.end, next.end)).toBeGreaterThan(Math.max(previous.start, next.start));
  expect(costs.slice(next.start, next.end).reduce<number>((sum, cost) => sum + cost, 0)).toBeLessThanOrEqual(12000);
 });
 it('makes progress at an unavoidable disjoint boundary without exceeding the budget', () => {
  const costs = [64, 9000, 9000, 64];
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000 });
  window.setItemCount(costs.length);
  expect(window.restoreRange({ start: 0, end: 2 })).toEqual({ start: 0, end: 2 });
  expect(window.extendNewer()).toEqual({ start: 2, end: 4 });
  expect(window.extendOlder()).toEqual({ start: 0, end: 2 });
 });
 it('atomically resumes with the incoming item vector, including an empty hydration reset', () => {
  let costs = Array(20).fill(1000);
  const window = createTranscriptWindow({ budget: 12000, cost: (i: number) => {
   if (i >= costs.length) throw new Error('charged a leaving-session row');
   return costs[i];
  } });
  window.setItemCount(costs.length);
  window.pauseWhenHidden(true);
  costs = [];
  expect(window.setItemCount(0, { hidden: false })).toEqual({ start: 0, end: 0 });
  costs = Array(40).fill(1000);
  expect(window.setItemCount(costs.length, { hidden: false })).toEqual({ start: 28, end: 40 });
 });
 it('bounds rich content as well as the 120 outer rows across twenty bidirectional shifts', () => {
  const costs = Array.from({ length: 1200 }, (_, i) => i % 3 === 0 ? 2400 : 48);
  const budget = 12000;
  const window = createTranscriptWindow({ cost: (index: number) => costs[index], budget });
  const check = () => {
   const { start, end } = window.visibleRange;
   expect(end - start).toBeLessThanOrEqual(120);
   expect(costs.slice(start, end).reduce((a, b) => a + b, 0)).toBeLessThanOrEqual(budget);
  };
  const original = window.setItemCount(costs.length);
  check();
  for (let i = 0; i < 20; i++) {
   const before = window.visibleRange;
   const next = i % 2 === 0 ? window.extendOlder() : window.extendNewer();
   expect(next).not.toEqual(before);
   expect(Math.min(before.end, next.end)).toBeGreaterThan(Math.max(before.start, next.start));
   check();
  }
  expect(window.toTail()).toEqual(original);
 });
 it('can navigate past a single oversize row without hiding or truncating its content', () => {
  const window = createTranscriptWindow({ budget: 100, cost: (i: number) => i === 50 ? 1000 : 10 });
  window.setItemCount(100);
  const seen = new Set<number>();
  for (let i = 0; i < 120; i++) {
   const range = window.extendOlder();
   for (let n = range.start; n < range.end; n++) seen.add(n);
  }
  expect(seen.has(50)).toBe(true);
  expect(window.visibleRange.start).toBe(0);
  expect(window.windowAround(50)).toEqual({ start: 50, end: 51 });
 });
 it('jumping to a prompt mounts the reply after it even when that reply alone is over the budget', () => {
  // Turn 1 of a long chat: a short prompt, then a six-hour reply.
  const costs = [70, 20000, 70, 300, 70, 300];
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000 });
  window.setItemCount(costs.length);
  expect(window.visibleRange).toEqual({ start: 2, end: 6 });
  // The prompt is never left on its own above "Show newer messages".
  const pair = window.windowAround(0);
  expect(pair).toEqual({ start: 0, end: 2 });
  // A turn ending or a new row arriving in the running chat keeps the pair.
  window.onStreamingChange(true);
  expect(window.setItemCount(costs.length, { followTail: false })).toBe(pair);
  costs.push(70);
  expect(window.setItemCount(costs.length, { followTail: false })).toBe(pair);
  // Paging on from it works as before, and releases it.
  expect(window.extendNewer()).toEqual({ start: 2, end: 7 });
  expect(window.setItemCount(costs.length, { followTail: false })).toEqual({ start: 2, end: 7 });
  expect(window.toTail()).toEqual({ start: 2, end: 7 });
  // The same holds mid-transcript: older rows do not take the reply's place.
  const mid = [300, 70, 20000, 70];
  const later = createTranscriptWindow({ cost: i => mid[i], budget: 12000 });
  later.setItemCount(mid.length);
  expect(later.windowAround(1)).toEqual({ start: 1, end: 3 });
  // A one-row window has no room for it.
  const single = createTranscriptWindow({ cap: 1, cost: i => costs[i], budget: 12000 });
  single.setItemCount(costs.length);
  expect(single.windowAround(0)).toEqual({ start: 0, end: 1 });
 });

 it('a jump to a later prompt keeps its oversize reply while the chat runs on, and through a page above it', () => {
  // Turn 2 has the long reply; the reader is looking at it (row 3).
  let seen = { start: 3, end: 4 };
  const costs = [70, 300, 70, 20000, 70, 300];
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000, getReadingIndex: () => 3, getVisibleRange: () => seen });
  window.setItemCount(costs.length);
  // Jumping to turn 1 stops right before that reply: turn 2's prompt ends the slice.
  const first = window.windowAround(0);
  expect(first).toEqual({ start: 0, end: 3 });
  expect(jumpTargetMounted(first, 0, costs.length)).toBe(true);
  // So a jump to turn 2 may not treat its mounted prompt as arrived.
  expect(jumpTargetMounted(first, 2, costs.length)).toBe(false);
  const pair = window.windowAround(2);
  expect(pair).toEqual({ start: 2, end: 4 });
  expect(jumpTargetMounted(pair, 2, costs.length)).toBe(true);
  // The running chat then reprices: the pair is still what the reader asked for.
  window.onStreamingChange(true);
  costs.push(70);
  expect(window.setItemCount(costs.length, { followTail: false })).toBe(pair);
  // A slight upward scroll brings the row above, and the reply stays in sight.
  expect(window.loadOlder()).toEqual({ start: 1, end: 4 });
  // Out of sight it goes, and repricing no longer holds it.
  seen = { start: 1, end: 2 };
  window.loadOlder();
  costs.push(300);
  const repriced = window.setItemCount(costs.length, { followTail: false });
  expect(repriced.end - repriced.start === 2 && repriced.start === 2).toBe(false);
 });

 it('a jump target counts as mounted only together with the row after it', () => {
  const range = { start: 4, end: 8 };
  expect(jumpTargetMounted(range, 3, 20)).toBe(false);
  expect(jumpTargetMounted(range, 4, 20)).toBe(true);
  expect(jumpTargetMounted(range, 6, 20)).toBe(true);
  expect(jumpTargetMounted(range, 7, 20)).toBe(false);
  expect(jumpTargetMounted(range, 8, 20)).toBe(false);
  // The last row of the transcript has nothing after it to wait for.
  expect(jumpTargetMounted(range, 7, 8)).toBe(true);
  // A row past the end is not there to scroll to.
  expect(jumpTargetMounted(range, 8, 8)).toBe(false);
  expect(jumpTargetMounted({ start: 0, end: 0 }, 0, 0)).toBe(false);
 });

 it('a jump pair from one chat does not hold the same indices of another', () => {
  let costs = [70, 20000, 70, 300];
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000 });
  window.setItemCount(costs.length);
  expect(window.windowAround(0)).toEqual({ start: 0, end: 2 });
  // The view switches to a short chat that follows its tail: same indices.
  costs = [70, 300];
  expect(window.setItemCount(costs.length, { followTail: true })).toEqual({ start: 0, end: 2 });
  // The reader scrolls up there and a third row arrives: it is mounted.
  costs.push(70);
  expect(window.setItemCount(costs.length, { followTail: false })).toEqual({ start: 0, end: 3 });
  // A held pair whose reply has since shrunk under the budget is released too.
  costs = [70, 20000, 70];
  const shrinking = createTranscriptWindow({ cost: i => costs[i], budget: 12000 });
  shrinking.setItemCount(costs.length);
  expect(shrinking.windowAround(0)).toEqual({ start: 0, end: 2 });
  costs[1] = 300;
  costs.push(70);
  expect(shrinking.setItemCount(costs.length, { followTail: false })).toEqual({ start: 0, end: 4 });
 });

 it('pins the selected span in either direction without accumulating mounted history', () => {
  let pinned: TranscriptRange | null = { start: 94, end: 96 };
  const window = createTranscriptWindow({ cap: 8, cost: () => 100, budget: 800, getPinnedRange: () => pinned });
  window.setItemCount(100);
  for (let i = 0; i < 20; i++) {
   const range = i < 10 ? window.loadOlder() : window.extendNewer();
   expect(range.start).toBeLessThanOrEqual(94);
   expect(range.end).toBeGreaterThanOrEqual(96);
   expect(range.end - range.start).toBeLessThanOrEqual(8);
   expect((range.end - range.start) * 100).toBeLessThanOrEqual(800);
  }
  window.windowAround(0);
  expect(window.selectionLimited).toBe(true);
  pinned = null;
  expect(window.windowAround(0)).toEqual({ start: 0, end: 8 });
  expect(window.selectionLimited).toBe(false);
 });
 it('keeps a native selection within budget before preserving a separate reading key', () => {
  let costs = [4000, 1000, 4000], pinned: TranscriptRange | null = null;
  const window = createTranscriptWindow({ cost: i => costs[i], budget: 12000,
   getPinnedRange: () => pinned, getReadingIndex: () => 2 });
  window.setItemCount(3);
  pinned = { start: 0, end: 1 };
  costs = [6000, 1000, 6000];
  const range = window.setItemCount(3, { followTail: false });
  expect(range).toEqual({ start: 0, end: 2 });
  expect(costs.slice(range.start, range.end).reduce((sum, cost) => sum + cost, 0)).toBeLessThanOrEqual(12000);
  expect(window.selectionLimited).toBe(true);
  pinned = null;
  expect(window.windowAround(2)).toEqual({ start: 1, end: 3 });
 });
 it('admits no unselected rows if already-selected content grows beyond the content budget', () => {
  let cost = 20, pinned: TranscriptRange | null = null;
  const window = createTranscriptWindow({ cap: 8, cost: () => cost, budget: 100, getPinnedRange: () => pinned });
  expect(window.setItemCount(20)).toEqual({ start: 15, end: 20 });
  pinned = { start: 17, end: 20 };
  cost = 50;
  expect(window.loadOlder()).toEqual(pinned);
  expect(window.selectionLimited).toBe(true);
  pinned = null;
  expect(window.toTail()).toEqual({ start: 18, end: 20 });
 });
});
