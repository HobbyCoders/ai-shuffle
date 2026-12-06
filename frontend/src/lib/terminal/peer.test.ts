import { describe, expect, it } from 'vitest';
import { isPeerTarget, localWorkerId, selectable } from './peer';
import type { TerminalTarget } from '$lib/api/terminals';

const row = (over: Partial<TerminalTarget>): TerminalTarget => ({ kind: 'worker', worker_id: 'b', name: 'B', available: false, ...over });

describe('peer target rules', () => {
	it('treats only other worker rows as peers', () => {
		const targets = [row({ worker_id: 'a', available: true }), row({}), { kind: 'ssh', grant_id: 'g', name: 'H', available: true }];
		const local = localWorkerId(targets);
		expect(local).toBe('a');
		expect(targets.map((t) => isPeerTarget(t, local))).toEqual([false, true, false]);
	});

	it('lets the owner pick an available worker only, and only when this browser can sign', () => {
		expect(selectable(row({ available: true }))).toBe(true);
		expect(selectable(row({ available: true }), 'No key here')).toBe(false);
		for (const code of ['peer_offline', 'peer_terminals_disabled', 'peer_unsupported_or_disabled', 'not_supported', 'https_required', 'peer_unavailable']) {
			expect(selectable(row({ reason_code: code }))).toBe(false);
		}
	});
});
