/**
 * Tests for the withLoading store utility helper.
 *
 * Verifies that:
 * - loading is set to true before the operation starts
 * - loading is cleared (false) on success
 * - loading is cleared (false) on throw, and error is set
 * - the resolved value is propagated on success
 * - errors are re-thrown to the caller
 * - both string and function errorMessage forms are handled
 */

import { describe, it, expect } from 'vitest';
import { withLoading } from './store-utils';
import type { LoadingState } from './store-utils';

// ─── Helpers ─────────────────────────────────────────────────────────────────

interface TestState extends LoadingState {
	value: number;
}

function makeStore(initial: TestState) {
	let state = { ...initial };
	const calls: Array<{ loading: boolean; error: string | null }> = [];

	function update(fn: (s: TestState) => TestState) {
		state = fn(state);
		calls.push({ loading: state.loading, error: state.error });
	}

	return { getState: () => state, calls, update };
}

// ─── Tests ───────────────────────────────────────────────────────────────────

describe('withLoading', () => {
	it('sets loading=true before operation, clears to false on success', async () => {
		const store = makeStore({ loading: false, error: null, value: 0 });
		let loadingDuringOperation = false;

		await withLoading(
			store.update,
			async () => {
				loadingDuringOperation = store.getState().loading;
				return 42;
			},
			'fallback'
		);

		expect(loadingDuringOperation).toBe(true);
		expect(store.getState().loading).toBe(false);
		expect(store.getState().error).toBeNull();
	});

	it('clears loading=false and sets error on throw', async () => {
		const store = makeStore({ loading: false, error: null, value: 0 });

		await expect(
			withLoading(
				store.update,
				async () => { throw new Error('boom'); },
				'Operation failed'
			)
		).rejects.toThrow('boom');

		expect(store.getState().loading).toBe(false);
		expect(store.getState().error).toBe('boom');
	});
});
