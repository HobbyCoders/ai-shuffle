import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import InlineConfirm from './InlineConfirm.svelte';
import SettingRowHarness from '$lib/test-stubs/SettingRowHarness.svelte';

afterEach(cleanup);

describe('InlineConfirm', () => {
	it('cancels with Esc and gives focus back to the trigger', async () => {
		const onConfirm = vi.fn();
		const onCancel = vi.fn();
		render(InlineConfirm, { label: 'Sign out', question: 'Sign out here?', onConfirm, onCancel });
		await fireEvent.click(screen.getByRole('button', { name: 'Sign out' }));
		await fireEvent.keyDown(screen.getByRole('button', { name: 'Cancel' }), { key: 'Escape' });
		expect(screen.queryByText('Sign out here?')).toBeNull();
		expect(onConfirm).not.toHaveBeenCalled();
		expect(onCancel).toHaveBeenCalledOnce();
		await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Sign out' })));
	});

	it('holds the buttons while an async confirm runs', async () => {
		let finish: () => void = () => {};
		const onConfirm = vi.fn(
			() =>
				new Promise<void>((resolve) => {
					finish = resolve;
				})
		);
		render(InlineConfirm, { label: 'Use', question: 'Use this reset?', tone: 'primary', onConfirm });
		await fireEvent.click(screen.getByRole('button', { name: 'Use' }));
		const confirm = screen.getByRole('button', { name: 'Use' }) as HTMLButtonElement;
		expect(confirm.classList.contains('primary')).toBe(true);
		await fireEvent.click(confirm);
		expect(confirm.disabled).toBe(true);
		await fireEvent.click(confirm);
		expect(onConfirm).toHaveBeenCalledOnce();
		finish();
		await waitFor(() => expect(screen.queryByText('Use this reset?')).toBeNull());
	});

	it('is disabled when Settings is read-only', () => {
		render(SettingRowHarness, {
			label: 'Remove',
			readOnly: true,
			confirm: { label: 'Remove', question: 'Remove?', onConfirm: vi.fn() }
		});
		expect((screen.getByRole('button', { name: 'Remove' }) as HTMLButtonElement).disabled).toBe(true);
	});
});
