/**
 * The Rewind confirmation's Back step (closeOnBack) names the transcript row,
 * not the words the rewind request targets: a resent copy of a rewound prompt
 * is a new row, so Forward never shows the old dialog on it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import { flushSync } from 'svelte';

const step = vi.hoisted(() => ({
	options: null as null | { key: () => string | null; isOpen: () => boolean; reopen: () => boolean }
}));
vi.mock('$lib/navigation/close-on-back.svelte', () => ({
	closeOnBack: (_marker: string, options: typeof step.options) => {
		step.options = options;
	}
}));
import MessageActions from './MessageActions.svelte';

beforeEach(() => {
	step.options = null;
});
afterEach(() => {
	cleanup();
	vi.restoreAllMocks();
});

const base = { sessionId: 's1', messageContent: 'hello', messageRole: 'user' as const, userPromptOccurrence: 0 };

describe('MessageActions Rewind Back step', () => {
	it('names its transcript row, so two rows with the same words are two dialogs', () => {
		render(MessageActions, { ...base, rowId: 'row-1' });
		const first = step.options!.key();
		cleanup();
		render(MessageActions, { ...base, rowId: 'row-2' });
		expect(first).toBe('s1|row-1');
		expect(step.options!.key()).toBe('s1|row-2');
	});

	it('has no Forward claim without a row id', () => {
		render(MessageActions, { ...base, messageUuid: 'u-1' });
		expect(step.options!.key()).toBeNull();
	});

	it('Forward reopens the dialog while the row can rewind, and not once it cannot', async () => {
		render(MessageActions, { ...base, rowId: 'row-1' });
		expect(step.options!.isOpen()).toBe(false);
		expect(step.options!.reopen()).toBe(true);
		flushSync();
		await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeNull());
		cleanup();
		render(MessageActions, { ...base, rowId: 'row-1', rewindEligible: false });
		expect(step.options!.reopen()).toBe(false);
	});
});
