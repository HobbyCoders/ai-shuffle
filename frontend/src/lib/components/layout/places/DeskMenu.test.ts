import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';

const mocks = vi.hoisted(() => ({ ensure: vi.fn() }));
vi.mock('$lib/api/automations', () => ({ getAutomations: vi.fn().mockResolvedValue([]) }));
vi.mock('$lib/api/pr-watches', () => ({ listPrWatches: vi.fn().mockResolvedValue({ watches: [] }) }));
vi.mock('$lib/stores/terminals.svelte', () => ({ terminals: { ensureCapability: mocks.ensure, capability: null } }));
vi.mock('$lib/terminal/gating', () => ({ terminalAccess: () => ({ kind: 'hidden' }) }));
vi.mock('$lib/components/deck/lazy/panels', () => ({ preloadPanelForView: vi.fn() }));
vi.mock('$lib/stores/worker-presence', async () => {
	const { readable } = await import('svelte/store');
	return { workerInstalls: readable([{ id: 'a', is_self: true, device_name: 'Desk' }]), refreshWorkerPresence: vi.fn().mockResolvedValue(undefined) };
});

import DeskMenu from './DeskMenu.svelte';

let button: HTMLButtonElement;
function show(props: Record<string, unknown> = {}) {
	const all = { anchor: button, isAdmin: true, onClose: vi.fn(), onOpen: vi.fn(), onWorkers: vi.fn(), ...props };
	return { ...all, view: render(DeskMenu, { props: all as never }) };
}
const places = () => within(screen.getByRole('navigation', { name: 'Places' })).getAllByRole('button').map((b) => b.textContent);

beforeEach(() => {
	mocks.ensure.mockReset();
	button = document.body.appendChild(document.createElement('button'));
});
afterEach(() => {
	cleanup();
	button.remove();
});

describe('the page menu', () => {
	it('takes the focus, goes to a place, and gives the focus back on Escape', async () => {
		const { onOpen, onClose, view } = show();
		await waitFor(() => expect(document.activeElement?.textContent).toBe('Projects'));
		await fireEvent.keyDown(document.activeElement!, { key: 'ArrowDown' });
		expect(document.activeElement?.textContent).toBe('Agents');
		await fireEvent.click(screen.getByRole('button', { name: 'Notes' }));
		expect(onOpen).toHaveBeenCalledExactlyOnceWith('notes');

		onClose.mockClear();
		await fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
		expect(onClose).toHaveBeenCalledOnce();
		await view.rerender({ anchor: null });
		await tick();
		expect(document.activeElement).toBe(button);
		await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Places' })).toBeNull());
	});

	it('leaves out what a viewer cannot open, and never probes for a terminal', () => {
		show({ isAdmin: false });
		expect(places()).toEqual(['Projects', 'Agents', 'Files', 'Notes', 'Pull requests', 'Stats', 'Docs']);
		expect(mocks.ensure).not.toHaveBeenCalled();
		expect(screen.queryByRole('button', { name: /Desk/ })).toBeNull();
	});

	it('opens the workers from its title, and checks for updates only when that is allowed', async () => {
		const { onWorkers, onClose, view } = show();
		await fireEvent.click(screen.getByRole('button', { name: /Desk/ }));
		await waitFor(() => expect(onWorkers).toHaveBeenCalledOnce());
		expect(onClose).toHaveBeenCalled();
		expect(screen.queryByRole('button', { name: 'Check for updates' })).toBeNull();
		const onCheckUpdates = vi.fn();
		await view.rerender({ onCheckUpdates });
		await fireEvent.click(screen.getByRole('button', { name: 'Check for updates' }));
		expect(onCheckUpdates).toHaveBeenCalledOnce();
	});
});
