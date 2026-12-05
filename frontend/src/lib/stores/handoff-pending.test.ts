import { afterEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';

vi.mock('$lib/api/sessions', () => ({ getQueuedMove: vi.fn() }));

import { getQueuedMove } from '$lib/api/sessions';
import { beginHandoffPendingRead, handoffPending, recordHandoffPending, refreshHandoffPending, resetHandoffPending } from './handoff-pending';

afterEach(() => {
	vi.useRealTimers();
	resetHandoffPending();
	vi.mocked(getQueuedMove).mockReset();
});

describe('handoff-pending', () => {
	it('records what the owning worker reports, null included', async () => {
		vi.mocked(getQueuedMove).mockResolvedValueOnce({
			busy: { running: false, tasks: [] },
			pending: { handoff_id: 'X', worker: 'DesktopWorker', target_id: 'dev_gaming', by: 'agent', moving: true }
		});
		await refreshHandoffPending('s1', 'a');
		expect(get(handoffPending).s1).toEqual({ known: true, pending: expect.objectContaining({ handoff_id: 'X', target_id: 'dev_gaming' }), seq: expect.any(Number) });
		vi.mocked(getQueuedMove).mockResolvedValueOnce({ busy: { running: false, tasks: [] }, pending: null });
		await refreshHandoffPending('s1', 'b');
		expect(get(handoffPending).s1).toEqual({ known: true, pending: null, seq: expect.any(Number) });
	});

	it('a failed read keeps the previous view, so nothing settles on it', async () => {
		vi.mocked(getQueuedMove).mockRejectedValueOnce(new Error('offline'));
		await refreshHandoffPending('s2', 'a');
		expect(get(handoffPending).s2).toBeUndefined();
	});

	it('an older answer arriving last never replaces a newer one', async () => {
		const moving = { handoff_id: 'X', worker: 'DesktopWorker', target_id: 'dev_gaming', by: 'owner', moving: true };
		let answerOld!: (value: unknown) => void;
		vi.mocked(getQueuedMove).mockReturnValueOnce(new Promise((resolve) => { answerOld = resolve as (value: unknown) => void; }) as never);
		const old = refreshHandoffPending('s4', 'old-owner');
		vi.mocked(getQueuedMove).mockResolvedValueOnce({ busy: { running: false, tasks: [] }, pending: moving });
		await refreshHandoffPending('s4', 'new-owner');
		answerOld({ busy: { running: false, tasks: [] }, pending: null });
		await old;
		expect(get(handoffPending).s4?.pending).toEqual(moving);
		// The move menu's answer is ordered the same way, by when it was sent.
		const menu = beginHandoffPendingRead();
		vi.mocked(getQueuedMove).mockResolvedValueOnce({ busy: { running: false, tasks: [] }, pending: null });
		await refreshHandoffPending('s4', 'later');
		expect(recordHandoffPending('s4', moving, menu)).toBe(false);
		expect(get(handoffPending).s4?.pending).toBeNull();
	});
});
