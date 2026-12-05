/**
 * The slim chat-open replay builds the same store as the old fat one.
 *
 * The server now sends one compact context-usage snapshot per turn.usage
 * (no nested copy, no gridRows/mcpTools/skills) and merges consecutive
 * subagent text deltas into one subagent.progress frame. Both replays of the
 * same log come from `tests/api/test_events_sse_replay_budget.py`, which fails
 * when this fixture drifts from what the server sends.
 */

import { describe, it, expect } from 'vitest';
import { reduceAll, type V2SessionState, type WireEvent } from './reducer';
import { mapSdkContextUsage } from '$lib/components/chat/context-usage';
import type { SdkContextUsage } from '$lib/api/sessions';
import fixture from './__fixtures__/replay-usage-bloat.json';

const fat = fixture.fat as unknown as WireEvent[];
const slim = fixture.slim as unknown as WireEvent[];

function comparable(state: V2SessionState) {
	const { context_usage: _nested, ...usage } = (state.usage ?? {}) as Record<string, unknown>;
	return {
		...state,
		usage,
		// The bar renders the snapshot through this mapper; nothing else reads it.
		contextUsage: state.contextUsage
			? mapSdkContextUsage(state.contextUsage as unknown as SdkContextUsage)
			: null,
	};
}

describe('slim replay equivalence', () => {
	it('folds to the same store state', () => {
		const a = reduceAll(fat);
		const b = reduceAll(slim);
		expect(comparable(b)).toEqual(comparable(a));
		expect(b.lastSeq).toBe(a.lastSeq);
	});
});
