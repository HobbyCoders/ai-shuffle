/**
 * PendingStatusAnnouncer is the single screen-reader channel for unsend
 * verdicts (#2275). It sits outside the transcript log, so it must announce
 * each transition itself — including a withdrawal, whose chip disappears.
 */
import { describe, it, expect, afterEach } from 'vitest';
import { render, cleanup } from '@testing-library/svelte';
import PendingStatusAnnouncer from './PendingStatusAnnouncer.svelte';
import type { QueuedMessage } from '$lib/stores/types';
import { pendingQueue } from '$lib/stores/session/pending-queue';

const msg = (id: string, status?: QueuedMessage['status']): QueuedMessage => ({
	id,
	content: id,
	queuedAt: 1,
	status
});

afterEach(() => cleanup());

function setup(initial: QueuedMessage[], sessionId = 's1') {
	const view = render(PendingStatusAnnouncer, { props: { messages: initial, sessionId } });
	const region = view.container.querySelector('[role="status"]') as HTMLElement;
	return { ...view, region, text: () => region.textContent?.replace(/ /g, '') };
}

describe('PendingStatusAnnouncer', () => {
	it('stays silent on ordinary queue churn and on a session switch', async () => {
		const { rerender, text } = setup([msg('a', 'cancelling')]);
		await rerender({ messages: [msg('a', 'cancelling'), msg('b')], sessionId: 's1' });
		await rerender({ messages: [msg('b')], sessionId: 's1' });
		expect(text()).toBe('Message withdrawn');
		await rerender({ messages: [msg('x', 'delivered')], sessionId: 's2' });
		expect(text()).toBe('');
		await rerender({ messages: [], sessionId: 's2' });
		expect(text()).toBe('');
	});

	describe('optimistic → authoritative rename through the real store', () => {
		const SID = 'announcer-rename';

		for (const [verdict, words] of [
			['withdrawn', 'Message withdrawn'],
			['not_found', 'Message not found. Text recovered.'],
			['already_delivered', 'Message already sent'],
			['receipt', 'Message already sent']
		] as const) {
			it(`stays silent across the rename, then announces ${verdict}`, async () => {
				pendingQueue.reset(SID, true);
				try {
					const local = { ...msg('client-c'), clientMessageId: 'client-c' };
					pendingQueue.noteOptimistic(SID, local.id);
					const view = setup(pendingQueue.reconcile(SID, [local]), SID);

					const key = pendingQueue.requestRemoval(SID, local);
					await view.rerender({ messages: pendingQueue.reconcile(SID, [local]), sessionId: SID });
					expect(view.text()).toBe('Cancelling message…');
					const beforeRename = view.region.textContent;

					// The server row arrives: new id, same client identity, still cancelling.
					const server = { ...local, id: 'turn-c' };
					pendingQueue.noteAuthoritative(SID, [server]);
					const renamed = pendingQueue.reconcile(SID, [server]);
					expect(renamed).toEqual([{ ...server, status: 'cancelling' }]);
					await view.rerender({ messages: renamed, sessionId: SID });
					expect(view.region.textContent).toBe(beforeRename);

					if (verdict === 'receipt') pendingQueue.noteDelivered(SID, local.content, 'live-turn', true, key);
					else pendingQueue.applyRemovalVerdict(SID, key, verdict);
					const terminal = pendingQueue.reconcile(SID, [server]);
					expect(terminal).toEqual([]);
					await view.rerender({ messages: terminal, sessionId: SID });
					expect(view.text()).toBe(words);
				} finally {
					pendingQueue.reset(SID, true);
				}
			});
		}
	});
});

describe('PendingStatusAnnouncer — unconfirmed queue (#524)', () => {
	it('says once when the queue goes unconfirmed and once when it is confirmed again', async () => {
		const view = render(PendingStatusAnnouncer, { props: { messages: [msg('a')], sessionId: 's1', stale: false } });
		const region = view.container.querySelector('[role="status"]') as HTMLElement;
		const text = () => region.textContent?.replace(/\u00a0/g, '');
		expect(text()).toBe('');
		await view.rerender({ messages: [msg('a')], sessionId: 's1', stale: true });
		expect(text()).toBe("Queued messages can't be confirmed right now. Retrying.");
		await view.rerender({ messages: [msg('a')], sessionId: 's1', stale: false });
		expect(text()).toBe('Queued messages confirmed.');
	});

	it('stays silent while there is nothing on screen to vouch for', async () => {
		const view = render(PendingStatusAnnouncer, { props: { messages: [], sessionId: 's1', stale: true } });
		const region = view.container.querySelector('[role="status"]') as HTMLElement;
		expect(region.textContent).toBe('');
		await view.rerender({ messages: [], sessionId: 's1', stale: false });
		expect(region.textContent).toBe('');
	});
});
