/**
 * Behavior tests for PendingMessages — the user bubbles for prompts that have
 * been sent but not yet handed to the model. The LAST bubble owns the "Not seen
 * yet" row with Send now + unsend; earlier bubbles only carry the unsend "×".
 */
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/svelte';
import PendingMessages from './PendingMessages.svelte';
import type { QueuedMessage } from '$lib/stores/types';
import { pendingQueue } from '$lib/stores/session/pending-queue';

function makeMessage(over: Partial<QueuedMessage> = {}): QueuedMessage {
	return {
		id: 'q-1',
		content: 'are you there?',
		queuedAt: Date.now(),
		...over
	};
}

function renderPending(messages: QueuedMessage[], extra: { stale?: boolean; ownerName?: string | null; runningTool?: string | null } = {}) {
	const onRemove = vi.fn();
	const onSendNow = vi.fn((_id: string) => true);
	const result = render(PendingMessages, { props: { messages, onRemove, onSendNow, ...extra } });
	return { ...result, onRemove, onSendNow };
}

describe('PendingMessages', () => {
	it('shows a queued answer to the question tray as question and answer pairs', () => {
		const content = 'Answer to your question:\nColour?\nTeal';
		const questionAnswersFor = vi.fn((text: string) => text === content
			? { lead: '', pairs: [{ question: 'Colour?', answer: 'Teal' }] } : null);
		const { container } = render(PendingMessages, { props: {
			messages: [makeMessage({ content }), makeMessage({ id: 'q-2', content: 'plain follow-up' })],
			onRemove: vi.fn(), onSendNow: vi.fn(() => true), questionAnswersFor
		} });
		const pairs = [...container.querySelectorAll('.qa-pair')].map((pair) => [
			pair.querySelector('dt')?.textContent, pair.querySelector('dd')?.textContent
		]);
		expect(pairs).toEqual([['Colour?', 'Teal']]);
		expect(container.textContent).not.toContain('Answer to your question:');
		expect(screen.getByText('plain follow-up')).toBeTruthy();
		expect(screen.getByRole('button', { name: 'Send now' })).toBeTruthy();
	});

	it('shows a recorded attachment as a chip, never its raw upload path (#1313)', () => {
		const path = '/data/uploads/s-1/note.txt';
		const { container } = renderPending([
			makeMessage({ content: `@${path} read @/typed/by/hand please`, uploadPaths: [path] })
		]);
		const text = container.querySelector('.bubble-text')!;
		expect(text.querySelector('.attachment-chip')?.textContent).toBe('note.txt');
		expect(text.textContent).not.toContain(path);
		// Words that merely look like a path stay as typed.
		expect(text.textContent).toContain('read @/typed/by/hand please');
	});

	describe('unsend verdict states (#2275)', () => {
		const statusText = (col: Element) => col.querySelector('.pending-status')?.textContent;

		it('shows "Cancelling…" and disables the controls when every chip is cancelling', async () => {
			const { container, onRemove, onSendNow } = renderPending([
				makeMessage({ id: 'q-1', status: 'cancelling' })
			]);

			expect(statusText(container)).toBe('Cancelling…');
			expect(screen.queryByText('Not seen yet')).toBeNull();
			const sendNow = screen.getByRole('button', { name: 'Send now' }) as HTMLButtonElement;
			const remove = container.querySelector('.pending-remove') as HTMLButtonElement;
			expect(sendNow.disabled).toBe(true);
			expect(remove.disabled).toBe(true);

			await fireEvent.click(sendNow);
			await fireEvent.click(remove);
			expect(onSendNow).not.toHaveBeenCalled();
			expect(onRemove).not.toHaveBeenCalled();
		});

		it('shows "Already sent" with no unsend or Send now controls', () => {
			const { container } = renderPending([
				makeMessage({ id: 'q-1', content: 'first', status: 'delivered' }),
				makeMessage({ id: 'q-2', content: 'second', status: 'delivered' })
			]);

			const statuses = [...container.querySelectorAll('.pending-status')];
			expect(statuses.map((s) => s.textContent)).toEqual(['Already sent', 'Already sent']);
			expect(statuses.every((s) => s.classList.contains('is-delivered'))).toBe(true);
			expect(container.querySelector('.hover-remove')).toBeNull();
			expect(container.querySelector('.pending-remove')).toBeNull();
			expect(screen.queryByRole('button', { name: 'Send now' })).toBeNull();
		});

		it('keeps one enabled Send now on the last actionable chip behind a cancelling or delivered tail', async () => {
			for (const status of ['cancelling', 'delivered'] as const) {
				const { container, onSendNow, onRemove } = renderPending([
					makeMessage({ id: 'q-1', content: 'first' }),
					makeMessage({ id: 'q-2', content: 'second', status })
				]);
				const cols = container.querySelectorAll('.usercol');
				const buttons = screen.getAllByRole('button', { name: 'Send now' }) as HTMLButtonElement[];
				expect(buttons).toHaveLength(1);
				expect(buttons[0].disabled).toBe(false);
				expect(cols[0].contains(buttons[0])).toBe(true);
				expect(cols[0].querySelector('.hover-remove')).toBeNull();
				// The tail keeps only its own (disabled) hover × while cancelling; none once delivered.
				const tailButtons = [...cols[1].querySelectorAll('button')] as HTMLButtonElement[];
				expect(tailButtons.map((b) => [b.classList[0], b.disabled])).toEqual(
					status === 'cancelling' ? [['hover-remove', true]] : []
				);
				await fireEvent.click(cols[0].querySelector('.pending-remove') as HTMLElement);
				await fireEvent.click(buttons[0]);
				expect(onSendNow).toHaveBeenCalledTimes(1);
				expect(onRemove).toHaveBeenCalledWith('q-1');
				cleanup();
			}
		});

		it('retires the delivered bubble without losing Send now on the remaining queue', async () => {
			const SID = 'pending-messages-test';
			pendingQueue.reset(SID, true);
			const a = makeMessage({ id: 'turn-a', content: 'first' });
			const b = makeMessage({ id: 'turn-b', content: 'second' });
			const rows = [a, b];
			pendingQueue.noteAuthoritative(SID, rows);
			const view = renderPending(pendingQueue.reconcile(SID, rows));

			const key = pendingQueue.requestRemoval(SID, b);
			await view.rerender({ messages: pendingQueue.reconcile(SID, rows) });
			expect(statusText(view.container.querySelectorAll('.usercol')[1])).toBe('Cancelling…');
			expect((screen.getByRole('button', { name: 'Send now' }) as HTMLButtonElement).disabled).toBe(false);

			pendingQueue.applyRemovalVerdict(SID, key, 'already_delivered');
			await view.rerender({ messages: pendingQueue.reconcile(SID, rows) });
			expect(view.container.querySelectorAll('.usercol')).toHaveLength(1);
			expect(screen.queryByText('second')).toBeNull();
			expect(screen.getByText('first')).toBeTruthy();
			const sendNow = screen.getByRole('button', { name: 'Send now' }) as HTMLButtonElement;
			expect(sendNow.disabled).toBe(false);
			await fireEvent.click(sendNow);
			expect(view.onSendNow).toHaveBeenCalledTimes(1);
			pendingQueue.reset(SID, true);
		});
	});
});

describe('PendingMessages — Send now', () => {
	const row = (container: HTMLElement) => container.querySelector('.pending-actions')!.textContent;

	it('names the running tool, without saying the message waits for it alone', async () => {
		const { container, rerender } = renderPending([makeMessage()], { runningTool: 'Bash' });
		expect(container.querySelector('.pending-hint')!.textContent).toBe('Not seen yet · Bash running');
		await rerender({ runningTool: null });
		expect(container.querySelector('.pending-hint')!.textContent).toBe('Not seen yet');
	});

	it('shows it is sending at once, asks once, and rests the unsend', async () => {
		const { container, onSendNow, onRemove } = renderPending(
			[makeMessage({ id: 'local', clientMessageId: 'client-1' })], { runningTool: 'Bash' });
		const button = screen.getByRole('button', { name: 'Send now' }) as HTMLButtonElement;
		await fireEvent.click(button);
		await fireEvent.click(button);
		await fireEvent.click(container.querySelector('.pending-remove')!);
		expect(onSendNow).toHaveBeenCalledExactlyOnceWith('local');
		expect(onRemove).not.toHaveBeenCalled();
		expect(row(container)).toContain('Sending now…');
		expect(button.disabled).toBe(true);
	});

	it('keeps sending when the server confirms the row, and not for a newer message', async () => {
		const { container, onSendNow, rerender } = renderPending([makeMessage({ id: 'local', clientMessageId: 'client-1' })]);
		await fireEvent.click(screen.getByRole('button', { name: 'Send now' }));
		await rerender({ messages: [makeMessage({ id: 'turn-1', clientMessageId: 'client-1' })] });
		expect(row(container)).toContain('Sending now…');
		await rerender({ messages: [
			makeMessage({ id: 'turn-1', clientMessageId: 'client-1' }), makeMessage({ id: 'turn-2', content: 'and this' })
		] });
		await fireEvent.click(screen.getByRole('button', { name: 'Send now' }));
		expect(onSendNow).toHaveBeenLastCalledWith('turn-2');
	});

	it('is never a dead button: a press that went nowhere can be repeated', async () => {
		vi.useFakeTimers();
		try {
			const { onSendNow } = renderPending([makeMessage()]);
			const button = screen.getByRole('button', { name: 'Send now' }) as HTMLButtonElement;
			onSendNow.mockReturnValueOnce(false); // offline
			await fireEvent.click(button);
			expect(button.disabled).toBe(false);
			await fireEvent.click(button);
			expect(button.disabled).toBe(true);
			await vi.advanceTimersByTimeAsync(20_000);
			expect(button.disabled).toBe(false);
		} finally {
			vi.useRealTimers();
		}
	});
});

describe('PendingMessages — unconfirmed queue (#524)', () => {
	it('keeps every bubble and its controls, swapping only the hint and outline', async () => {
		const { container, onRemove, onSendNow } = renderPending(
			[makeMessage({ id: 'q-1', content: 'first' }), makeMessage({ id: 'q-2', content: 'second' })],
			{ stale: true, ownerName: 'ServerWorker' }
		);
		expect(container.querySelectorAll('.bubble')).toHaveLength(2);
		expect(container.querySelector('.pending-messages')?.classList.contains('is-stale')).toBe(true);
		expect(screen.queryByText('Not seen yet')).toBeNull();
		const hint = screen.getByText('Unconfirmed · retrying…');
		expect(hint.getAttribute('title')).toContain("Can't reach ServerWorker");
		const remove = container.querySelector('.pending-remove') as HTMLButtonElement;
		await fireEvent.click(remove);
		expect(onRemove).toHaveBeenCalledWith('q-2');
		await fireEvent.click(screen.getByText('Send now'));
		expect(onSendNow).toHaveBeenCalledTimes(1);
	});

	it('a status verdict still wins over the stale hint', () => {
		renderPending([makeMessage({ status: 'cancelling' })], { stale: true });
		expect(screen.getByText('Cancelling…')).toBeTruthy();
		expect(screen.queryByText('Unconfirmed · retrying…')).toBeNull();
	});
});
