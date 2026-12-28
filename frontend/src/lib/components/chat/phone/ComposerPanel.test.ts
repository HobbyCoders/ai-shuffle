import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { tick } from 'svelte';
import { writable } from 'svelte/store';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { page } from '$app/state';
import { activeSession } from '$lib/stores/active-session';
import { vaultSummary } from '$lib/stores/vault';
import { appHistory, followOverlays, resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';
import ComposerPanel from './ComposerPanel.svelte';
import ComposerToolButton from './ComposerToolButton.svelte';
import { toolButtonLabel, toolMarks, vaultTool } from './composer-tools';
import '$lib/test-stubs/composer-dom';
vi.mock('$app/navigation', async () => {
	const { page: at } = await import('$app/state');
	const land = async (_url: string, state: App.PageState) => { at.state = state; };
	return { pushState: land, replaceState: land };
});
vi.mock('$lib/stores/active-session', () => ({ activeSession: writable({}) }));
vi.mock('$lib/stores/app-data.svelte', () => ({ projects: writable([{ id: 'shop', name: 'Storefront' }]), clusterProjects: writable([]) }));
// The shared selectors have tests of their own; the phone app's tests open them from here.
vi.mock('../ContextPillBar.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('../ProfileSelector.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('../WorkspaceFolderSelector.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));

const session = activeSession as unknown as ReturnType<typeof writable<any>>;
const levels = ['low', 'medium', 'high'].map((value) => ({ value, label: value[0].toUpperCase() + value.slice(1), description: '' }));
const setup = { model: 'Opus 5.5', effort: 'High', effortOptions: levels, effortValue: 'high', effortDefault: 'high', accessMode: 'default', bypass: false, away: false };
const vault = (over: Record<string, unknown> = {}) => ({
	sessionId: 'saved', pending: 0, items: [], active: 0, saved: 1, error: false, manageable: true, panelId: 'vault-panel', open: vi.fn(), toggle: vi.fn(), ...over
}) as any;
const terminal = (over: Record<string, unknown> = {}) => ({ open: false, toggle: vi.fn(), preload: vi.fn(), disabledReason: null, ...over });

function open(props: Record<string, unknown> = {}) {
	return render(ComposerPanel, { id: 'panel', newChat: false, open: true, sheetOpen: false, onOpenSheet: vi.fn(), onToggleAway: vi.fn(), setup, ...props } as any);
}
const panel = () => document.querySelector<HTMLElement>('.composer-panel');
const setting = (name: string) => document.querySelector<HTMLButtonElement>(`[data-setting="${name}"]`);
const tools = () => [...document.querySelectorAll<HTMLElement>('.tool')].map((tool) => tool.dataset.tool);

beforeEach(() => {
	resetAppHistoryForTests();
	page.state = {};
	vaultSummary.set(null);
	session.set({ sessionId: 'saved', profile: 'agent' });
});
afterEach(cleanup);

describe('the tools of a running chat', () => {
	const shown = (props: Record<string, unknown>) => {
		open(props);
		const out = tools();
		cleanup();
		return out;
	};
	it('shows each one by its own rule, and never Attach: that has its own button', () => {
		const all = { onBrowserToggle: vi.fn(), terminal: terminal(), tasks: { shown: true, running: 2, label: '2 tasks' } };
		vaultSummary.set(vault());
		expect(shown(all)).toEqual(['browser', 'terminal', 'vault', 'tasks']);
		expect(shown({ ...all, tasks: { shown: false, running: 0, label: '' } })).toEqual(['browser', 'terminal', 'vault']);
		// No browser or terminal for this viewer; the Vault is not on a new chat.
		expect(shown({ newChat: true })).toEqual([]);
		vaultSummary.set(vault({ manageable: false }));
		expect(shown({})).toEqual([]);
	});
	it('counts running tasks on Tasks, and names each tool in words', () => {
		vaultSummary.set(vault({ pending: 2 }));
		open({ tasks: { shown: true, running: 12, label: '12 tasks running' } });
		expect(document.querySelector('[data-tool="tasks"] .count')?.textContent).toBe('9+');
		expect(screen.getByRole('button', { name: '12 tasks running. Open the list' })).toBeTruthy();
		expect(screen.getByRole('button', { name: 'Vault: 2 waiting for you' })).toBeTruthy();
	});
	it('says why the terminal cannot open here, and still answers a tap', async () => {
		const given = terminal({ disabledReason: 'No terminal on this worker' });
		open({ terminal: given });
		const button = screen.getByRole('button', { name: 'Toggle terminal' });
		expect(document.getElementById(button.getAttribute('aria-describedby')!)?.textContent).toBe('No terminal on this worker');
		await fireEvent.click(button);
		expect(given.toggle).toHaveBeenCalledOnce();
	});
	it('a tool runs and closes the panel', async () => {
		const onBrowserToggle = vi.fn();
		open({ onBrowserToggle });
		await fireEvent.click(document.querySelector('[data-tool="browser"]')!);
		expect(onBrowserToggle).toHaveBeenCalledOnce();
		await waitFor(() => expect(panel()).toBeNull());
	});
});

describe('the settings', () => {
	it('leaves the model, the effort and the usage to the status line in a running chat', () => {
		open();
		expect([setting('model'), setting('usage'), screen.queryByRole('slider')]).toEqual([null, null, null]);
		expect(setting('permissions')).toBeTruthy();
	});
	it('has them on a new chat, with the app\'s own effort bar', async () => {
		const onOpenSheet = vi.fn();
		const onEffort = vi.fn();
		open({ newChat: true, onOpenSheet, onEffort, usage: { left: 'Plan 72% left', plan: null } });
		expect(setting('model')!.textContent).toBe('Opus 5.5');
		expect(setting('usage')!.textContent).toBe('Plan 72% left');
		await fireEvent.click(setting('model')!);
		await fireEvent.click(setting('usage')!);
		expect(onOpenSheet.mock.calls).toEqual([['model'], ['usage']]);
		const bar = screen.getByRole('slider', { name: 'Reasoning effort' });
		await fireEvent.input(bar, { target: { value: '0' } });
		await fireEvent.keyDown(bar, { key: 'Enter' });
		expect(onEffort).toHaveBeenCalledExactlyOnceWith('low');
		expect(panel()).toBeTruthy();
	});
	it('says why the effort cannot be picked', () => {
		const unknown = { ...setup, effort: 'ultra', effortOptions: [], effortNote: 'Not known yet.' };
		open({ newChat: true, setup: unknown });
		expect(setting('effort')?.textContent).toBe('Not known yet.');
		expect(screen.queryByRole('slider')).toBeNull();
	});
	it('opens the permission, and shows Bypass in the danger colour', async () => {
		const onOpenSheet = vi.fn();
		const view = open({ onOpenSheet });
		await fireEvent.click(screen.getByRole('button', { name: 'Permission mode: Ask first' }));
		expect(onOpenSheet).toHaveBeenCalledExactlyOnceWith('permissions');
		expect(panel()).toBeTruthy();
		expect(setting('permissions')!.classList).not.toContain('danger');
		await view.rerender({ setup: { ...setup, accessMode: 'bypassPermissions', bypass: true } } as any);
		expect(setting('permissions')!.classList).toContain('danger');
	});
	it('switches Away in place and says what it does; set for every chat, it is only read', async () => {
		const onToggleAway = vi.fn();
		const view = open({ newChat: true, onToggleAway });
		const away = () => screen.getByRole('switch', { name: /^Away mode/ });
		expect(away().getAttribute('aria-checked')).toBe('false');
		await fireEvent.click(away());
		expect(onToggleAway).toHaveBeenCalledOnce();
		await view.rerender({ setup: { ...setup, away: true } } as any);
		expect(document.getElementById(away().getAttribute('aria-describedby')!)?.textContent).toContain('Approval requests are declined.');
		await view.rerender({ setup: { ...setup, away: true, awayGlobal: true } } as any);
		await fireEvent.click(away());
		expect(onToggleAway).toHaveBeenCalledOnce();
	});
	it('compacts on the second press, never on a double click', async () => {
		const now = vi.spyOn(performance, 'now').mockReturnValue(1000);
		const onCompact = vi.fn();
		open({ onCompact, setup: { ...setup, compact: 'ready' }, usage: { read: true, percent: 62 } });
		expect(setting('compact')!.textContent).toContain('Context 62%');
		await fireEvent.click(setting('compact')!);
		now.mockReturnValue(1100);
		await fireEvent.click(setting('compact')!);
		expect(onCompact).not.toHaveBeenCalled();
		expect(setting('compact')!.getAttribute('aria-label')).toBe('Press again to compact this chat');
		now.mockReturnValue(2000);
		await fireEvent.click(setting('compact')!);
		expect(onCompact).toHaveBeenCalledOnce();
		now.mockRestore();
		await waitFor(() => expect(panel()).toBeNull());
	});
	it('says why it cannot compact now, and is not there where a chat never can', async () => {
		const onCompact = vi.fn();
		const usage = { read: true, percent: 62 };
		const view = open({ onCompact, usage, setup: { ...setup, compact: 'turn' } });
		const press = async () => { await fireEvent.click(setting('compact')!); return setting('compact')!.querySelector('small')!.textContent; };
		expect(await press()).toBe('After this turn');
		await view.rerender({ setup: { ...setup, compact: 'ready' }, usage: { read: false } } as any);
		expect(await press()).toBe('Nothing to compact');
		// A turn that starts takes the question back.
		await view.rerender({ usage } as any);
		expect(await press()).toBe('Compact this chat?');
		await view.rerender({ setup: { ...setup, compact: 'turn' } } as any);
		await view.rerender({ setup: { ...setup, compact: 'ready' } } as any);
		expect(setting('compact')!.querySelector('small')!.textContent).toBe('Context 62%');
		expect(onCompact).not.toHaveBeenCalled();
		await view.rerender({ setup } as any);
		expect(setting('compact')).toBeNull();
	});
	it('says why Send waits for an agent', () => {
		open({ newChat: true, agentNeeded: 'Choose an agent to send' });
		expect(document.querySelector('[data-agent-requirement]')?.textContent).toBe('Choose an agent to send');
	});
});

describe('in and out', () => {
	// Left to the size observer's first report, the words beside the panel were
	// resized while they were being watched: a ResizeObserver loop error.
	it('gives its height to the page as it opens, before any observer reports', () => {
		vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
		const height = vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(252);
		open({ newChat: true });
		expect(panel()!.parentElement!.style.getPropertyValue('--panel-height')).toBe('252px');
		height.mockRestore();
		vi.unstubAllGlobals();
	});
	it.each([
		['Escape', () => fireEvent.keyDown(document.body, { key: 'Escape' })],
		['a tap elsewhere', () => fireEvent.pointerDown(document.body)],
		['Android Back', async () => { await appHistory.settled(); expect(page.state).toEqual({ composerPanel: true }); followOverlays({}); }]
	])('%s closes it', async (_name, act) => {
		const { component } = open({ open: false });
		(component as any).toggle();
		await waitFor(() => expect(panel()).toBeTruthy());
		await new Promise((done) => setTimeout(done, 5));
		await act();
		await waitFor(() => expect(panel()).toBeNull());
	});
	it('stays open under a tap on itself and under a sheet; another chat starts closed', async () => {
		const view = open();
		await fireEvent.pointerDown(setting('permissions')!);
		await view.rerender({ sheetOpen: true } as any);
		await fireEvent.pointerDown(document.body);
		await fireEvent.keyDown(document.body, { key: 'Escape' });
		await tick();
		expect(panel()!.inert).toBe(false);
		await view.rerender({ sheetOpen: false } as any);
		session.set({ sessionId: 'another', profile: 'agent' });
		await waitFor(() => expect(panel()).toBeNull());
	});
	it('opened by keyboard, focus goes into it and back to the button', async () => {
		const button = document.createElement('button');
		document.body.append(button);
		try {
			const { component } = open({ open: false, onBrowserToggle: vi.fn(), toolButton: () => button });
			(component as any).toggle(true);
			await waitFor(() => expect(document.activeElement?.getAttribute('data-tool')).toBe('browser'));
			await fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
			await waitFor(() => expect(document.activeElement).toBe(button));
		} finally {
			button.remove();
		}
	});
	it('never lets a sideways swipe reach the drawer', () => {
		open();
		expect(panel()!.closest('[data-no-drawer-swipe]')).toBeTruthy();
	});
});

describe("the tool button's mark", () => {
	const button = (props: Record<string, unknown> = {}) => {
		const { container } = render(ComposerToolButton, { open: false, newChat: false, setup, panelId: 'panel', onToggle: vi.fn(), ...props } as any);
		const el = container.querySelector<HTMLElement>('[data-tools-toggle]')!;
		const out = { name: el.getAttribute('aria-label'), marks: [...container.querySelectorAll<HTMLElement>('[data-mark]')].map((m) => m.dataset.mark), open: el.getAttribute('aria-expanded') };
		cleanup();
		return out;
	};
	it('carries at most one, the most pressing, and says them all in words', () => {
		expect(button()).toEqual({ name: 'Tools', marks: [], open: 'false' });
		expect(button({ setup: { ...setup, away: true } })).toMatchObject({ name: 'Tools: Away mode is on', marks: ['away'] });
		const both = { ...setup, bypass: true, away: true };
		vaultSummary.set(vault({ error: true }));
		expect(button({ setup: both }).marks).toEqual(['vault-error']);
		vaultSummary.set(vault({ pending: 1 }));
		expect(button({ setup: both })).toMatchObject({ name: 'Tools: the Vault is waiting for you, Away mode is on', marks: ['vault-waiting'] });
		// Open, the tools say it themselves. A new chat has no Vault.
		expect(button({ setup: both, open: true })).toMatchObject({ marks: [], open: 'true' });
		expect(button({ setup: both, newChat: true }).marks).toEqual(['away']);
	});
	it('says nothing about Bypass, which the permission in the panel shows', () => {
		expect(button({ setup: { ...setup, bypass: true } })).toMatchObject({ name: 'Tools', marks: [] });
	});
	it('says nothing about work that runs or access that is only active', () => {
		expect(toolMarks(vaultTool(vault({ active: 2 }), false), setup)).toEqual([]);
		expect(toolButtonLabel([])).toBe('Tools');
	});
});
