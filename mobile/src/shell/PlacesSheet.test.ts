import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';

const api = vi.hoisted(() => ({ automations: vi.fn(), watches: {} as Record<string, unknown>, capability: null as unknown }));
vi.mock('$lib/api/automations', () => ({ getAutomations: api.automations }));
vi.mock('$lib/stores/pr-watches.svelte', () => ({ prWatches: { load: vi.fn(async () => {}), get byKey() { return api.watches; } } }));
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
	api.watches = {};
	api.capability = null;
});
afterEach(() => {
	cleanup();
	vi.restoreAllMocks();
	delete window.__SHUFFLE_MOBILE__;
	delete (window as TestWindow).shuffleShell;
});

describe('the menu', () => {
	it('has every place one tap away, the most used first', async () => {
		api.capability = {};
		const { onOpen, onClose } = show();
		expect(places()).toEqual(['Projects', 'Agents', 'Files', 'Settings', 'Notes', 'Pull requests', 'Automations', 'Stats', 'Docs', 'Terminal']);
		await fireEvent.click(screen.getByRole('button', { name: 'Docs' }));
		expect(onOpen.mock.calls[0][0]).toBe('docs');
		expect(onClose).toHaveBeenCalledOnce();
	});

	it('leaves out what this viewer cannot open, and still reaches the app\'s own page', async () => {
		show({ isAdmin: false });
		expect(places()).toEqual(['Projects', 'Agents', 'Files', 'Notes', 'Pull requests', 'Stats', 'Docs']);
		expect(api.automations).not.toHaveBeenCalled();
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
		expect(worker.onOpen).toHaveBeenCalledOnce();
		expect(onClose).toHaveBeenCalledOnce();
		cleanup();
		show({ worker: { name: null, trouble: null, label: '', onOpen: vi.fn() } });
		expect(screen.getByRole('dialog', { name: 'Places' })).toBeTruthy();
		expect(screen.queryByRole('button', { name: /Switch worker/ })).toBeNull();
	});

	it('says a fact only when there is one, and never waits for it', async () => {
		show();
		expect(screen.getByRole('button', { name: 'Automations' })).toBeTruthy();
		cleanup();
		// Asked again only once the last answer is a minute old.
		vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 61_000);
		let answer!: (all: unknown[]) => void;
		api.automations.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
		api.watches = { a: { status: 'active', needs_owner: true }, b: { status: 'ended', needs_owner: true }, c: { status: 'active', needs_owner: false } };
		show();
		expect(places()).toContain('Automations');
		expect(screen.getByRole('button', { name: 'Pull requests 1 waiting' })).toBeTruthy();
		answer([{ is_enabled: true, status: 'error' }, { is_enabled: false, status: 'error' }, { is_enabled: true, status: 'idle' }]);
		await waitFor(() => expect(screen.getByRole('button', { name: 'Automations 1 failed' })).toBeTruthy());
	});
});
