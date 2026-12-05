import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import WorkerMenuList from './WorkerMenuList.svelte';

afterEach(cleanup);

const rows = [
	{ id: 'local', label: 'Local', online: true, disabled: false, title: 'Run here', checked: true },
	{ id: 'a', label: 'ServerWorker', online: true, disabled: false, title: 'Run on ServerWorker', note: null },
	{ id: 'b', label: 'linux-worker', online: false, disabled: true, title: 'linux-worker is offline', note: 'offline' }
];

describe('WorkerMenuList', () => {
	it('keeps blocked rows focusable, announces their reason and never activates them', async () => {
		const onSelect = vi.fn();
		render(WorkerMenuList, { items: rows, onSelect });
		const blocked = screen.getByRole('menuitem', { name: 'linux-worker offline' }) as HTMLButtonElement;
		// Not natively disabled, so keyboard users can reach it and hear why.
		expect(blocked.disabled).toBe(false);
		blocked.focus();
		expect(document.activeElement).toBe(blocked);
		expect(blocked.getAttribute('aria-disabled')).toBe('true');
		const reason = document.getElementById(blocked.getAttribute('aria-describedby')!);
		expect(reason?.textContent).toBe('linux-worker is offline');
		expect(reason?.hidden).toBe(true);
		expect(blocked.title).toBe('linux-worker is offline');
		expect(blocked.hasAttribute('aria-checked')).toBe(false);
		await fireEvent.click(blocked);
		await fireEvent.keyDown(blocked, { key: 'Enter' });
		await fireEvent.keyDown(blocked, { key: ' ' });
		expect(onSelect).not.toHaveBeenCalled();
		// Rows that are not blocked carry no reason.
		const unraid = screen.getByRole('menuitem', { name: 'ServerWorker' });
		expect(unraid.hasAttribute('aria-describedby')).toBe(false);
		await fireEvent.click(unraid);
		expect(onSelect).toHaveBeenCalledExactlyOnceWith(rows[1]);
	});

	it('locks every row while a move is running', () => {
		render(WorkerMenuList, { items: rows, locked: true, onSelect: vi.fn() });
		for (const item of screen.getAllByRole('menuitem')) expect((item as HTMLButtonElement).disabled).toBe(true);
	});
});
