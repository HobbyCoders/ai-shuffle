import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';

const api = vi.hoisted(() => ({ automations: vi.fn(), watches: vi.fn(), capability: null as unknown }));
vi.mock('$lib/api/automations', () => ({ getAutomations: api.automations }));
vi.mock('$lib/api/pr-watches', () => ({ listPrWatches: api.watches }));
vi.mock('$lib/stores/terminals.svelte', () => ({ terminals: { ensureCapability: vi.fn(), capability: null } }));
vi.mock('$lib/terminal/gating', () => ({ terminalAccess: () => ({ kind: api.capability ? 'ready' : 'hidden' }) }));
vi.mock('$lib/components/deck/lazy/panels', () => ({ preloadPanelForView: vi.fn() }));

import PlacesSheet from './PlacesSheet.svelte';

type TestWindow = Window & { shuffleShell?: unknown };
const worker = () => ({ name: 'Desk' as string | null, trouble: null, label: 'Connected to Desk', onOpen: vi.fn() });
function show(props: Record<string, unknown> = {}) {
	const all = { open: true, isAdmin: true, onClose: vi.fn(), onOpen: vi.fn(), worker: worker(), ...props };
	render(PlacesSheet, { props: all as never });
	return all;
}
const places = () => within(screen.getByRole('navigation', { name: 'Places' })).getAllByRole('button').map((b) => b.querySelector('.nm')?.textContent ?? b.textContent);

beforeEach(() => {
	api.automations.mockReset().mockResolvedValue([]);
	api.watches.mockReset().mockResolvedValue({ watches: [] });
	api.capability = null;
});
afterEach(() => {
	cleanup();
	vi.restoreAllMocks();
	delete window.__SHUFFLE_MOBILE__;
	delete (window as TestWindow).shuffleShell;
});

describe('the menu', () => {
	it('has every place one tap away, in the order of the desktop menu', async () => {
		api.capability = {};
		const { onOpen, onClose } = show();
		expect(places()).toEqual(['Projects', 'Agents', 'Files', 'Notes', 'Pull requests', 'Automations', 'Stats', 'Docs', 'Terminal', 'Settings']);
		await fireEvent.click(screen.getByRole('button', { name: 'Docs' }));
		expect(onOpen.mock.calls[0][0]).toBe('docs');
		expect(onClose).toHaveBeenCalledOnce();
	});

	it('leaves out what this viewer cannot open, and still reaches the app\'s own page', async () => {
		show({ isAdmin: false });
		expect(places()).toEqual(['Projects', 'Agents', 'Files', 'Notes', 'Pull requests', 'Stats', 'Docs']);
		expect(api.automations).not.toHaveBeenCalled();
		expect(api.watches).not.toHaveBeenCalled();
		cleanup();
		const postMessage = vi.fn();
		window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://pc.test', token: 'shc_test', native: { platform: 'android', bridge: 1, capabilities: ['worker-list'] } };
		(window as TestWindow).shuffleShell = { postMessage };
		show({ isAdmin: false });
		await fireEvent.click(screen.getByRole('button', { name: 'This phone' }));
		expect(JSON.parse(postMessage.mock.calls[0][0])).toEqual({ type: 'app-settings', section: 'account' });
	});

	it('has the worker\'s name for a title, which opens the switcher; the dialog keeps its own name', async () => {
		const { worker, onClose } = show();
		expect(screen.getByRole('dialog', { name: 'Places' })).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Connected to Desk. Switch worker' }));
		await waitFor(() => expect(worker.onOpen).toHaveBeenCalledOnce());
		expect(onClose).toHaveBeenCalledOnce();
		cleanup();
		show({ worker: { name: null, trouble: null, label: '', onOpen: vi.fn() } });
		expect(screen.getByRole('dialog', { name: 'Places' })).toBeTruthy();
		expect(screen.queryByRole('button', { name: /Switch worker/ })).toBeNull();
	});

	it('finds a page as the desktop does, and has its one way out where the thumb is', async () => {
		const { onOpen, onClose } = show();
		const field = screen.getByRole('textbox', { name: 'Go to a page' });
		// The keyboard comes up when it is asked for, not with the menu.
		await tick();
		expect(document.activeElement).not.toBe(field);
		await fireEvent.input(field, { target: { value: 'no' } });
		expect(places()).toEqual(['Notes']);
		await fireEvent.keyDown(field, { key: 'Enter' });
		expect(onOpen.mock.calls[0][0]).toBe('notes');
		onClose.mockClear();
		expect(screen.queryByRole('button', { name: 'Close' })).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: 'Close menu' }));
		expect(onClose).toHaveBeenCalledOnce();
	});

	it('gives up its Back step before the switcher takes one', async () => {
		const order: string[] = [];
		const { rerender } = render(PlacesSheet, { props: { open: true, isAdmin: true, onOpen: vi.fn(),
			onClose: () => { order.push('close'); void rerender({ open: false }); void tick().then(() => order.push('closed')); },
			worker: { ...worker(), onOpen: () => order.push('workers') } } as never });
		await fireEvent.click(screen.getByRole('button', { name: 'Connected to Desk. Switch worker' }));
		await waitFor(() => expect(order).toHaveLength(3));
		expect(order).toEqual(['close', 'closed', 'workers']);
	});

	it('says a fact only when there is one, never waits for it, and asks again each time it opens', async () => {
		const failed = { is_enabled: true, status: 'error' }, waiting = { status: 'active', needs_owner: true };
		api.automations.mockResolvedValue([failed, { is_enabled: false, status: 'error' }, { is_enabled: true, status: 'idle' }]);
		api.watches.mockResolvedValue({ watches: [waiting, { status: 'ended', needs_owner: true }, { status: 'active', needs_owner: false }] });
		show();
		expect(places()).toContain('Automations');
		await waitFor(() => expect(screen.getByRole('button', { name: 'Automations 1 failed' })).toBeTruthy());
		expect(screen.getByRole('button', { name: 'Pull requests 1 waiting' })).toBeTruthy();
		cleanup();
		// Repaired on its page, and the worker cannot say how the pull requests are now.
		let late!: (all: unknown[]) => void;
		api.automations.mockReturnValueOnce(new Promise((resolve) => { late = resolve; }));
		api.watches.mockRejectedValue(new TypeError('Failed to fetch'));
		show();
		expect(places()).toEqual(expect.arrayContaining(['Automations', 'Pull requests']));
		expect(document.querySelector('.fact')).toBeNull();
		cleanup();
		api.automations.mockResolvedValue([]);
		show();
		// The answer to an earlier opening says nothing about this one.
		late([failed]);
		await new Promise((resolve) => setTimeout(resolve));
		expect(document.querySelector('.fact')).toBeNull();
	});
});
