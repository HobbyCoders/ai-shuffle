/**
 * The Rewind confirmation's Back step (closeOnBack): the row names its message,
 * and a rewind that went through forgets it, so Forward never shows the dialog
 * on a resent copy with the same words.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const rewind = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/client', async (importOriginal) => ({ ...(await importOriginal<object>()), executeRewind: rewind }));
const step = vi.hoisted(() => ({
	forget: vi.fn(),
	options: null as null | { key: () => string; isOpen: () => boolean; reopen: () => boolean }
}));
vi.mock('$lib/navigation/close-on-back.svelte', () => ({
	closeOnBack: (_marker: string, options: typeof step.options) => {
		step.options = options;
		return { forget: step.forget };
	}
}));
import MessageActions from './MessageActions.svelte';

beforeEach(() => {
	rewind.mockReset();
	step.forget.mockReset();
	step.options = null;
	vi.spyOn(console, 'error').mockImplementation(() => {});
});
afterEach(() => {
	cleanup();
	vi.restoreAllMocks();
});

const base = { sessionId: 's1', messageContent: 'hello', messageRole: 'user' as const, userPromptOccurrence: 0 };
const confirm = async () => {
	await fireEvent.click(screen.getByTitle('Rewind to before this message'));
	await fireEvent.click(screen.getByRole('button', { name: 'Rewind' }));
};

describe('MessageActions Rewind Back step', () => {
	it('names its message, and Forward reopens the dialog while the row can rewind', async () => {
		render(MessageActions, { ...base, messageUuid: 'u-1' });
		expect(step.options!.key()).toBe('s1|u-1');
		expect(step.options!.isOpen()).toBe(false);
		expect(step.options!.reopen()).toBe(true);
		await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeNull());
	});

	it('forgets its message once a rewind went through, so a resent copy is not reopened on Forward', async () => {
		rewind.mockResolvedValue({ success: false, chat_rewound: true });
		render(MessageActions, { ...base, onRewindComplete: vi.fn() });
		await confirm();
		await waitFor(() => expect(step.forget).toHaveBeenCalledOnce());
	});

	it('keeps it when the server refuses: the message is still there', async () => {
		rewind.mockResolvedValue({ success: false, error: 'No checkpoint' });
		render(MessageActions, { ...base });
		await confirm();
		await waitFor(() => expect(screen.getByRole('dialog').textContent).toContain('No checkpoint'));
		expect(step.forget).not.toHaveBeenCalled();
	});
});
