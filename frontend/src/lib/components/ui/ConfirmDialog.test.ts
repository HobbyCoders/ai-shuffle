/**
 * Keyboard contract for ConfirmDialog: focus moves in on open, Tab stays
 * inside, Escape cancels, Enter confirms — except when a button (e.g. Cancel)
 * has focus, where Enter is that button's own activation — and focus returns
 * to the opener when the dialog closes.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/svelte';
import { tick } from 'svelte';
import ConfirmDialog from './ConfirmDialog.svelte';

async function settle() {
	await tick();
	await Promise.resolve();
}

afterEach(() => {
	cleanup();
	document.body.innerHTML = '';
});

describe('ConfirmDialog keyboard and focus', () => {
	it('Enter on the focused Cancel button does not confirm', async () => {
		const onConfirm = vi.fn();
		render(ConfirmDialog, { props: { open: true, message: 'Sure?', onConfirm, onCancel: vi.fn() } });
		await settle();
		const cancel = screen.getAllByRole('button', { name: 'Cancel' }).find((b) => b.textContent?.trim() === 'Cancel')!;
		cancel.focus();
		await fireEvent.keyDown(cancel, { key: 'Enter' });
		expect(onConfirm).not.toHaveBeenCalled();
	});

	it('Enter outside a button still confirms', async () => {
		const onConfirm = vi.fn();
		render(ConfirmDialog, { props: { open: true, message: 'Sure?', onConfirm, onCancel: vi.fn() } });
		await settle();
		await fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Enter' });
		expect(onConfirm).toHaveBeenCalledTimes(1);
	});
});
