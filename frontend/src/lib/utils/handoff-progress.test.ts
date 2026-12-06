import { describe, expect, it } from 'vitest';
import {
	advanceHandoffClock,
	isSlowHandoffStep,
	progressForEpisode,
	readHandoffClock,
	readHandoffProgress
} from './handoff-progress';

const progress = { step: 'install_history.session_events', elapsed_seconds: 23.4, step_elapsed_seconds: 5.6 };

describe('readHandoffProgress', () => {
	it('is null for null, missing or malformed progress', () => {
		expect(readHandoffProgress(null)).toBeNull();
		expect(readHandoffProgress(undefined)).toBeNull();
		expect(readHandoffProgress('install_history')).toBeNull();
		expect(readHandoffProgress({ step: 'decode' })).toBeNull();
		expect(readHandoffProgress({ step: 4, elapsed_seconds: 2 })).toBeNull();
		expect(readHandoffProgress({ step: 'decode', elapsed_seconds: Number.NaN })).toBeNull();
		expect(readHandoffProgress({ step: 'decode', elapsed_seconds: -1 })).toBeNull();
	});

	it('keeps the documented shape, defaulting a missing step time to zero', () => {
		expect(readHandoffProgress(progress)).toEqual(progress);
		expect(readHandoffProgress({ step: 'decode', elapsed_seconds: 3 })).toEqual({ step: 'decode', elapsed_seconds: 3, step_elapsed_seconds: 0 });
	});
});

describe('progressForEpisode', () => {
	const view = (pending: Record<string, unknown> | null) => ({ known: true, pending, seq: 2 });

	it('is null until the receiver reports, and outside sending', () => {
		expect(progressForEpisode({ phase: 'sending', id: 'X' }, null)).toBeNull();
		expect(progressForEpisode({ phase: 'sending', id: 'X' }, { known: false, pending: null })).toBeNull();
		expect(progressForEpisode({ phase: 'sending', id: 'X' }, view(null))).toBeNull();
		expect(progressForEpisode({ phase: 'sending', id: 'X' }, view({ handoff_id: 'X', progress: null }))).toBeNull();
		expect(progressForEpisode({ phase: 'sending', id: 'X' }, view({ handoff_id: 'X' }))).toBeNull();
		for (const phase of ['starting', 'done', 'failed', 'cancelled', 'refused'] as const) {
			expect(progressForEpisode({ phase, id: 'X' }, view({ handoff_id: 'X', progress }))).toBeNull();
		}
	});

	it('reads only the progress of the same move', () => {
		expect(progressForEpisode({ phase: 'sending', id: 'X' }, view({ handoff_id: 'X', progress }))).toEqual(progress);
		expect(progressForEpisode({ phase: 'sending', id: 'X' }, view({ handoff_id: 'Y', progress }))).toBeNull();
		// Older owners omit the id: the one pending move is this one.
		expect(progressForEpisode({ phase: 'sending', id: 'X' }, view({ progress }))).toEqual(progress);
	});
});

describe('advanceHandoffClock', () => {
	const at = (step: string, elapsed: number, stepElapsed: number) => ({ step, elapsed_seconds: elapsed, step_elapsed_seconds: stepElapsed });

	it('is null for null progress', () => {
		expect(advanceHandoffClock(null, null, 1_000)).toBeNull();
		const clock = advanceHandoffClock(null, at('decode', 4, 1), 1_000);
		expect(advanceHandoffClock(clock, null, 2_000)).toBeNull();
	});

	it('keeps counting from when a report was first seen when the same report is read again', () => {
		const first = advanceHandoffClock(null, at('install_history.session_events', 20, 5), 0)!;
		const again = advanceHandoffClock(first, at('install_history.session_events', 20, 5), 3_000)!;
		expect(again).toBe(first);
		expect(readHandoffClock(again, 3_000)).toEqual({ elapsed: 23, stepElapsed: 8 });
	});

	it('never runs the clock backwards on a fresh report', () => {
		const first = advanceHandoffClock(null, at('install_history.session_events', 20, 5), 0)!;
		// Counted to 30 s; the next report says 27 s in the same step.
		const next = advanceHandoffClock(first, at('install_history.session_events', 27, 12), 10_000)!;
		expect(readHandoffClock(next, 10_000)).toEqual({ elapsed: 30, stepElapsed: 15 });
		// A later report runs ahead again and is taken as is.
		const later = advanceHandoffClock(next, at('install_history.session_events', 40, 25), 12_000)!;
		expect(readHandoffClock(later, 12_000)).toEqual({ elapsed: 40, stepElapsed: 25 });
	});

	it('restarts the step time on a new step, and keeps the label and step time between steps', () => {
		const first = advanceHandoffClock(null, at('install_history.session_events', 80, 70), 0)!;
		const between = advanceHandoffClock(first, at('next step', 81, 0), 1_000)!;
		expect(between.step).toBe('install_history.session_events');
		// The previous step's time carries on, so a slow step stays slow.
		expect(readHandoffClock(between, 1_000)).toEqual({ elapsed: 81, stepElapsed: 71 });
		expect(isSlowHandoffStep(readHandoffClock(between, 1_000).stepElapsed)).toBe(true);
		const nextStep = advanceHandoffClock(between, at('install_history.fluid_session_nodes', 82, 1), 2_000)!;
		expect(nextStep.step).toBe('install_history.fluid_session_nodes');
		expect(readHandoffClock(nextStep, 2_000)).toEqual({ elapsed: 82, stepElapsed: 1 });
		// With nothing to keep, a between-steps report shows the generic label.
		expect(advanceHandoffClock(null, at('next step', 3, 0), 0)!.step).toBe('next step');
	});
});
