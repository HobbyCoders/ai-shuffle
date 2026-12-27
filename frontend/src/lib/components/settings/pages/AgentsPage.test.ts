import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const transport = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn(), patch: vi.fn() }));

vi.mock('$lib/api/client', () => ({
	api: transport,
	getErrorMessage: (e: { detail?: string }, fallback: string) => e?.detail ?? fallback,
	isApiError: (e: unknown) => typeof e === 'object' && e !== null && 'status' in e && 'detail' in e
}));

import AgentsPage from './AgentsPage.svelte';
import { resourceSync } from '$lib/services/resource-sync';

let instructions: { current: string; default: string; is_customized: boolean };

/** The row's value button, once its data has loaded (it is busy and disabled before). */
async function loadedButton(name: RegExp) {
	return waitFor(() => {
		const button = screen.getByRole('button', { name }) as HTMLButtonElement;
		expect(button.disabled).toBe(false);
		return button;
	});
}

beforeEach(() => {
	vi.clearAllMocks();
	instructions = { current: 'Be careful.', default: 'Default rules.', is_customized: true };
	transport.get.mockImplementation(async (path: string) => {
		if (path === '/settings/security-instructions') return { ...instructions };
		return {};
	});
	transport.put.mockResolvedValue({});
	transport.delete.mockResolvedValue({});
});
afterEach(() => {
	cleanup();
	resourceSync.clear();
});

describe('a failed load inserts nothing between the groups (#1403)', () => {
	it('drops the load error when a later read says owner only, and stays quiet once a read works', async () => {
		let answer: 500 | 403 | 200 = 500;
		transport.get.mockImplementation(async (path: string) => {
			if (path === '/settings/security-instructions') {
				if (answer !== 200) throw { status: answer, detail: answer === 500 ? 'Database unavailable' : 'Forbidden' };
				return { ...instructions };
			}
			return {};
		});
		const { container } = render(AgentsPage);
		await screen.findByRole('button', { name: 'Chat instructions Unavailable' });
		const loadError = /Could not load the chat instructions/;
		await screen.findByText(loadError);

		answer = 403;
		resourceSync.invalidate(['settings']);
		await screen.findByRole('button', { name: 'Chat instructions Only available to the owner' });
		expect(screen.queryByText(loadError)).toBeNull();
		expect(screen.queryByText('Database unavailable')).toBeNull();
		expect(container.querySelector('p.st-msg')).toBeNull();

		answer = 200;
		resourceSync.invalidate(['settings']);
		await loadedButton(/^Chat instructions/);
		expect(screen.queryByText(loadError)).toBeNull();
		expect(screen.queryByRole('alert')).toBeNull();
		expect(container.querySelector('p.st-msg')).toBeNull();
	});
});

describe('chat instructions', () => {
	async function openEditor() {
		await fireEvent.click(await loadedButton(/^Chat instructions/));
		return screen.getByLabelText('Chat instructions', { selector: 'textarea' }) as HTMLTextAreaElement;
	}

	it('saves edits explicitly and refuses an empty text', async () => {
		render(AgentsPage);
		const area = await openEditor();
		expect(area.value).toBe('Be careful.');
		const save = screen.getByRole('button', { name: 'Save changes' }) as HTMLButtonElement;
		expect(save.disabled).toBe(true);
		await fireEvent.input(area, { target: { value: '   ' } });
		expect(screen.getByText('Unsaved changes')).toBeTruthy();
		await fireEvent.click(save);
		expect(screen.getByRole('alert').textContent).toBe('Instructions cannot be empty. Use Revert to restore defaults.');
		expect(transport.put).not.toHaveBeenCalled();
		await fireEvent.input(area, { target: { value: 'Never push to main.' } });
		await fireEvent.click(save);
		await waitFor(() =>
			expect(transport.put).toHaveBeenCalledWith('/settings/security-instructions', { instructions: 'Never push to main.' })
		);
		await waitFor(() => expect(screen.queryByText('Unsaved changes')).toBeNull());
	});

	it('keeps a failed save\'s message visible when a later read says owner only and closes the editor', async () => {
		render(AgentsPage);
		const area = await openEditor();
		transport.put.mockRejectedValueOnce({ status: 500, detail: 'Disk full' });
		await fireEvent.input(area, { target: { value: 'Never push to main.' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
		await screen.findByText('Disk full');
		transport.get.mockRejectedValue({ status: 403, detail: 'Forbidden' });
		resourceSync.invalidate(['settings']);
		await screen.findByRole('button', { name: /^Chat instructions Only available to the owner/ });
		expect(screen.queryByLabelText('Chat instructions', { selector: 'textarea' })).toBeNull();
		expect(screen.getByRole('alert').textContent).toBe('Disk full');
	});

	it('reverts to the default only after confirming', async () => {
		render(AgentsPage);
		const area = await openEditor();
		await fireEvent.click(screen.getByRole('button', { name: 'Revert to default' }));
		expect(screen.getByText('Discard customizations?')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
		expect(transport.delete).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByRole('button', { name: 'Revert to default' }));
		await fireEvent.click(screen.getByRole('button', { name: 'Revert' }));
		await waitFor(() => expect(transport.delete).toHaveBeenCalledWith('/settings/security-instructions'));
		await waitFor(() => expect(area.value).toBe('Default rules.'));
		expect(screen.getByRole('button', { name: /^Chat instructions/ }).textContent).toContain('Default');
		expect(screen.queryByText(/current default/)).toBeNull();
	});

	it('keeps unsaved edits when the instructions change elsewhere, then loads the latest on request', async () => {
		render(AgentsPage);
		const area = await openEditor();
		await fireEvent.input(area, { target: { value: 'My draft' } });
		instructions = { ...instructions, current: 'Changed on another device.' };
		resourceSync.invalidate(['settings']);
		expect(await screen.findByText('Changed elsewhere, your edits kept')).toBeTruthy();
		expect(area.value).toBe('My draft');
		await fireEvent.click(screen.getByRole('button', { name: 'Load latest' }));
		expect(area.value).toBe('Changed on another device.');
	});

	it('follows a change made elsewhere when there are no edits', async () => {
		render(AgentsPage);
		const area = await openEditor();
		instructions = { ...instructions, current: 'Changed on another device.' };
		resourceSync.invalidate(['settings']);
		await waitFor(() => expect(area.value).toBe('Changed on another device.'));
		expect(screen.queryByText('Changed elsewhere, your edits kept')).toBeNull();
	});
});
