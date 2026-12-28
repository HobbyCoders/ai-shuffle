import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';

const mocks = vi.hoisted(() => ({ ensure: vi.fn(), automations: vi.fn() }));
vi.mock('$lib/api/automations', () => ({ getAutomations: mocks.automations }));
vi.mock('$lib/api/pr-watches', () => ({ listPrWatches: vi.fn().mockResolvedValue({ watches: [] }) }));
vi.mock('$lib/stores/terminals.svelte', () => ({ terminals: { ensureCapability: mocks.ensure, capability: null } }));
vi.mock('$lib/terminal/gating', () => ({ terminalAccess: () => ({ kind: 'hidden' }) }));
vi.mock('$lib/components/deck/lazy/panels', () => ({ preloadPanelForView: vi.fn() }));

import DeskMenu from './DeskMenu.svelte';

let button: HTMLButtonElement;
function show(props: Record<string, unknown> = {}) {
	const all = { anchor: button, isAdmin: true, onClose: vi.fn(), onOpen: vi.fn(), ...props };
	return { ...all, view: render(DeskMenu, { props: all as never }) };
}
const field = () => screen.getByRole('textbox', { name: 'Go to a page' }) as HTMLInputElement;
const places = () => within(screen.getByRole('navigation', { name: 'Places' })).getAllByRole('button').map((b) => b.textContent);

beforeEach(() => {
	mocks.ensure.mockReset();
	mocks.automations.mockReset().mockResolvedValue([]);
	button = document.body.appendChild(document.createElement('button'));
});
afterEach(() => {
	cleanup();
	button.remove();
});

describe('the page menu', () => {
	it('takes the focus, goes to a place, and gives the focus back on Escape', async () => {
		const { onOpen, onClose, view } = show();
		await waitFor(() => expect(document.activeElement).toBe(field()));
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

	it('finds a page by the first letters of any word, and Enter goes to the first one', async () => {
		const { onOpen, onClose } = show();
		await waitFor(() => expect(document.activeElement).toBe(field()));
		await fireEvent.input(field(), { target: { value: 'a' } });
		expect(places()).toEqual(['Agents', 'Automations']);
		await fireEvent.input(field(), { target: { value: 'zz' } });
		expect(screen.getByRole('status').textContent).toBe('No page by that name.');
		await fireEvent.keyDown(field(), { key: 'Enter' });
		expect(onOpen).not.toHaveBeenCalled();
		await fireEvent.input(field(), { target: { value: 'REQ' } });
		await fireEvent.keyDown(field(), { key: 'Enter' });
		expect(onOpen).toHaveBeenCalledExactlyOnceWith('prs');
		expect(onClose).toHaveBeenCalledOnce();
	});

	it('takes letters into the field from a page the arrow keys are on', async () => {
		show();
		await waitFor(() => expect(document.activeElement).toBe(field()));
		await fireEvent.keyDown(field(), { key: 'ArrowUp' });
		expect(document.activeElement?.textContent).toBe('Settings');
		await fireEvent.keyDown(document.activeElement!, { key: 'n' });
		expect(document.activeElement).toBe(field());
	});

	it('says quietly when an automation runs next, unless one has failed', async () => {
		const daily = { is_enabled: true, status: 'idle', trigger_type: 'cron', trigger_config: { expression: '0 6 * * *', timezone: 'UTC' } };
		mocks.automations.mockResolvedValue([daily]);
		const { view } = show();
		await waitFor(() => expect(places().find((p) => p?.startsWith('Automations'))).toMatch(/^Automations (next|tomorrow at) \d/));
		expect(document.querySelector('.fact.waits')).toBeNull();
		view.unmount();
		mocks.automations.mockResolvedValue([daily, { ...daily, status: 'error' }]);
		show();
		await waitFor(() => expect(document.querySelector('.fact.waits')?.textContent).toBe('1 failed'));
	});

	it('leaves out what a viewer cannot open, and never probes for a terminal', () => {
		show({ isAdmin: false });
		expect(places()).toEqual(['Projects', 'Agents', 'Files', 'Notes', 'Pull requests', 'Stats', 'Docs']);
		expect(mocks.ensure).not.toHaveBeenCalled();
	});

	it('checks for updates only when that is allowed', async () => {
		const { view } = show();
		expect(screen.queryByRole('button', { name: 'Check for updates' })).toBeNull();
		const onCheckUpdates = vi.fn();
		await view.rerender({ onCheckUpdates });
		await fireEvent.click(screen.getByRole('button', { name: 'Check for updates' }));
		expect(onCheckUpdates).toHaveBeenCalledOnce();
	});
});
