import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import McpServerForm from './McpServerForm.svelte';
import { focusableWithin } from '$lib/components/ui/focus-trap';
import type { McpServerInfo } from '$lib/api/mcp';

vi.mock('$lib/stores/app-data.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { projects: writable([]) };
});

let opener: HTMLButtonElement;

afterEach(() => {
	cleanup();
	opener?.remove();
});

function press(key: string, shiftKey = false) {
	const event = new KeyboardEvent('keydown', { key, shiftKey, bubbles: true, cancelable: true });
	(document.activeElement ?? document.body).dispatchEvent(event);
	return event;
}

async function openForm(onClose = vi.fn(), server: McpServerInfo | null = null) {
	opener = document.createElement('button');
	opener.textContent = 'Add server';
	document.body.append(opener);
	opener.focus();
	const view = render(McpServerForm, { show: true, server, scope: 'local', onSave: vi.fn(), onClose });
	await tick();
	await Promise.resolve();
	return view;
}

describe('MCP server form as a dialog', () => {
	it('is named by its heading and puts focus in the name field', async () => {
		await openForm();
		const dialog = screen.getByRole('dialog', { name: 'Add MCP Server' });
		expect(dialog.getAttribute('aria-modal')).toBe('true');
		expect(document.activeElement).toBe(dialog.querySelector('#mcp-name'));
	});

	it('keeps Tab inside and leaves the backdrop out of the Tab order', async () => {
		await openForm();
		const dialog = screen.getByRole('dialog');
		const stops = focusableWithin(dialog);
		expect(stops.some((el) => el.classList.contains('backdrop-blur-xs'))).toBe(false);
		stops.at(-1)!.focus();
		expect(press('Tab').defaultPrevented).toBe(true);
		expect(document.activeElement).toBe(stops[0]);
		expect(press('Tab', true).defaultPrevented).toBe(true);
		expect(document.activeElement).toBe(stops.at(-1));
	});

	it('closes on Escape and gives focus back to the opener', async () => {
		const onClose = vi.fn();
		const { rerender } = await openForm(onClose);
		press('Escape');
		expect(onClose).toHaveBeenCalledOnce();
		await rerender({ show: false });
		expect(document.activeElement).toBe(opener);
	});

	it('puts focus in the first editable field when editing, where the name is locked', async () => {
		const onClose = vi.fn();
		await openForm(onClose, { name: 'files', type: 'stdio', command: 'npx', scope: 'local' } as McpServerInfo);
		const dialog = screen.getByRole('dialog', { name: 'Edit MCP Server' });
		expect((dialog.querySelector('#mcp-name') as HTMLInputElement).disabled).toBe(true);
		expect(document.activeElement).toBe(dialog.querySelector('#mcp-command'));
		press('Escape');
		expect(onClose).toHaveBeenCalledOnce();
	});

	it('keeps the keyboard in the dialog after the focused Remove button goes away', async () => {
		const onClose = vi.fn();
		await openForm(onClose);
		const dialog = screen.getByRole('dialog');
		screen.getByRole('button', { name: /add variable/i }).click();
		await tick();
		const remove = dialog.querySelector<HTMLButtonElement>('button[aria-label="Remove variable"]')!;
		remove.focus();
		remove.click();
		await tick();
		await Promise.resolve();
		expect(remove.isConnected).toBe(false);
		expect(document.activeElement).toBe(dialog);
		press('Tab');
		expect(document.activeElement).toBe(focusableWithin(dialog)[0]);
		press('Escape');
		expect(onClose).toHaveBeenCalledOnce();
	});
});
