import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createSettleHold, createTurnHandoffHold, PARKED_SETTLE_HOLD_MS, SETTLE_HOLD_MS } from './settle-hold';

describe('createSettleHold', () => {
	beforeEach(() => vi.useFakeTimers());
	afterEach(() => vi.useRealTimers());

	const at = (unsettled: boolean, parked = false, sessionId = 's1') => ({ sessionId, unsettled, parked });

	it('turn.completed then turn.parked never shows the turn settled', () => {
		const onExpire = vi.fn();
		const hold = createSettleHold(onExpire);
		expect(hold.update(at(true))).toBe(true);
		// turn.completed: live signals drop, background work speculatively settled.
		expect(hold.update(at(false))).toBe(true);
		vi.advanceTimersByTime(300);
		// turn.parked: the background task is running again.
		expect(hold.update(at(true, true))).toBe(true);
		vi.advanceTimersByTime(SETTLE_HOLD_MS * 2);
		expect(onExpire).not.toHaveBeenCalled();
	});

	it('settles once, after the grace, when the turn really finished', () => {
		const onExpire = vi.fn();
		const hold = createSettleHold(onExpire);
		hold.update(at(true));
		expect(hold.update(at(false))).toBe(true);
		// Re-evaluating with the same input does not restart the grace.
		vi.advanceTimersByTime(SETTLE_HOLD_MS - 100);
		expect(hold.update(at(false))).toBe(true);
		vi.advanceTimersByTime(100);
		expect(onExpire).toHaveBeenCalledTimes(1);
		expect(hold.update(at(false))).toBe(false);
		vi.advanceTimersByTime(PARKED_SETTLE_HOLD_MS);
		expect(onExpire).toHaveBeenCalledTimes(1);
	});
});

describe('createTurnHandoffHold', () => {
	beforeEach(() => vi.useFakeTimers());
	afterEach(() => vi.useRealTimers());

	const at = (latestTurnKey: string | null, unsettled: boolean, parked = false, sessionId = 's1') =>
		({ sessionId, latestTurnKey, unsettled, parked });

	it('keeps the interrupted turn held for the ordinary window when a send opens a newer turn', () => {
		const onExpire = vi.fn();
		const handoff = createTurnHandoffHold(onExpire);
		expect([...handoff.update(at('t1', true))]).toEqual([]);
		// The send lands while t1 is still shown live (its settle hold is running).
		expect([...handoff.update(at('t2', true))]).toEqual(['t1']);
		vi.advanceTimersByTime(SETTLE_HOLD_MS - 1);
		expect(onExpire).not.toHaveBeenCalled();
		vi.advanceTimersByTime(1);
		expect(onExpire).toHaveBeenCalledTimes(1);
		expect([...handoff.update(at('t2', true))]).toEqual([]);
	});

	it('keeps a hand-off that runs out while pinned until the pin lifts (#1147)', () => {
		const onExpire = vi.fn();
		const handoff = createTurnHandoffHold(onExpire);
		handoff.update(at('t1', true));
		// Stop: the "Not sent" rows open a newer turn and the chat rests on them.
		expect([...handoff.update({ ...at('t2', true), pinned: true })]).toEqual(['t1']);
		vi.advanceTimersByTime(PARKED_SETTLE_HOLD_MS);
		expect(onExpire).not.toHaveBeenCalled();
		expect([...handoff.update({ ...at('t2', true), pinned: true })]).toEqual(['t1']);
		// The person moves on (a send): the stopped turn folds now, with no new wait.
		expect([...handoff.update(at('t3', true))]).toEqual(['t2']);
	});

	it('drops hand-offs on a session switch', () => {
		const onExpire = vi.fn();
		const handoff = createTurnHandoffHold(onExpire);
		handoff.update(at('t1', true));
		expect([...handoff.update(at('t2', true))]).toEqual(['t1']);
		expect([...handoff.update(at('x1', false, false, 's2'))]).toEqual([]);
		vi.advanceTimersByTime(PARKED_SETTLE_HOLD_MS);
		expect(onExpire).not.toHaveBeenCalled();
	});
});
