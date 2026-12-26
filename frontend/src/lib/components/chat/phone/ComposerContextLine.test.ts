import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { writable } from 'svelte/store';
import ComposerContextLine from './ComposerContextLine.svelte';
import { activeSession } from '$lib/stores/active-session';
import { sessions } from '$lib/stores/app-data.svelte';
import { vaultSummary } from '$lib/stores/vault';
import { workerInstalls } from '$lib/stores/worker-presence';
vi.mock('$lib/stores/active-session', () => ({ activeSession: writable({}) }));
vi.mock('$lib/stores/app-data.svelte', () => ({ projects: writable([]), clusterProjects: writable([]), profiles: writable([{ id: 'agent', name: 'Agent' }]), sessions: writable([]) }));
vi.mock('$lib/stores/git.svelte', () => ({ gitStatus: writable(null) }));
vi.mock('$lib/stores/worker-presence', () => ({ workerInstalls: writable([{ is_self: true, device_name: 'Connected worker' }]), refreshWorkerPresence: vi.fn() }));
const session = activeSession as unknown as ReturnType<typeof writable<any>>;
const rows = sessions as unknown as ReturnType<typeof writable<any[]>>;
const installs = workerInstalls as unknown as ReturnType<typeof writable<any[]>>;
const setup = { model: 'Opus 5.6', access: 'Asks first', bypass: false, away: false };
const setupName = (props: Record<string, unknown> = {}) => {
	render(ComposerContextLine, { newChat: false, sheetOpen: false, onOpenSheet: vi.fn(), setup, ...props } as any);
	const name = screen.getByRole('button', { name: /^Setup/ }).getAttribute('aria-label');
	cleanup();
	return name;
};
beforeEach(() => {
	installs.set([{ is_self: true, device_name: 'Connected worker' }]);
	rows.set([]);
	vaultSummary.set(null);
	session.set({ sessionId: 'saved', profile: 'agent', ownerDeviceName: 'Owner worker', deviceIntent: { name: 'Stale intent' } });
});
describe('Setup says what runs the chat', () => {
	it('names the model, the permission, the agent and the place', () => {
		expect(setupName()).toBe('Setup: Opus 5.6, Asks first, Agent, runs on Owner worker, no project');
		expect(setupName({ setup: { ...setup, away: true } })).toContain('Away mode on');
	});
	it('names the current owner, not the connected worker or a stale pick', () => {
		rows.set([{ id: 'saved', device_name: 'Moved owner' }]);
		expect(setupName()).toContain('runs on Moved owner');
		session.set({ sessionId: null, profile: 'agent', deviceIntent: { name: 'Picked worker' } });
		expect(setupName({ newChat: true })).toContain('runs on Picked worker');
	});
	it('calls this worker what the header calls it, and tells container ids apart', () => {
		installs.set([{ is_self: true, device_name: 'abcdef012345' }]);
		rows.set([{ id: 'saved', device_name: 'abcdef012345' }]);
		expect(setupName()).toContain('runs on Local');
		// The row's remote flag wins over a host name both workers happen to share.
		rows.set([{ id: 'saved', device_name: 'abcdef012345', is_remote: true }]);
		expect(setupName()).toContain('runs on Worker abcd');
	});
	it('says why Send waits when there is no agent', () => {
		session.set({ sessionId: 'saved', profile: null });
		expect(setupName({ agentNeeded: 'Choose an agent to send' })).toContain('Choose an agent to send');
	});
	it('marks Bypass and Away on the button itself', () => {
		const marks = (patch: Record<string, unknown>) => {
			const { container } = render(ComposerContextLine, { newChat: false, sheetOpen: false, onOpenSheet: vi.fn(), setup: { ...setup, ...patch } } as any);
			const found = [!!container.querySelector('[data-bypass-badge]'), !!container.querySelector('[data-away-badge]')];
			cleanup();
			return found;
		};
		expect(marks({})).toEqual([false, false]);
		expect(marks({ bypass: true })).toEqual([true, false]);
		expect(marks({ away: true })).toEqual([false, true]);
	});
});
describe('the words on Setup', () => {
	/** A row this wide, with 60px of tools, and 8px for each letter of the words. */
	async function words(width: number, patch: Record<string, unknown> = {}) {
		vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(width);
		vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockImplementation(function (this: HTMLElement) {
			return 60 + 8 * [...this.querySelectorAll('.ccl-word')].reduce((n, el) => n + el.textContent!.length, 0);
		});
		const { container } = render(ComposerContextLine, { newChat: false, sheetOpen: false, onOpenSheet: vi.fn(), setup: { ...setup, model: 'Sonnet 5.5', effort: 'Medium', ...patch } } as any);
		await new Promise((resolve) => setTimeout(resolve));
		const said = [...container.querySelectorAll('.ccl-word')].map((el) => el.textContent);
		const name = container.querySelector('[data-controls-trigger]')!.getAttribute('aria-label');
		cleanup();
		vi.restoreAllMocks();
		return { said, name };
	}
	it('are the model and its effort, and lose the effort first, then the model', async () => {
		expect((await words(200)).said).toEqual(['Sonnet 5.5', 'Medium']);
		expect((await words(150)).said).toEqual(['Sonnet 5.5']);
		expect((await words(100)).said).toEqual([]);
		// Whatever fits, a screen reader hears it all.
		expect((await words(100)).name).toContain('Setup: Sonnet 5.5, Medium effort, Asks first');
	});
	it('are the model alone when it has no effort levels', async () => {
		const { said, name } = await words(200, { effort: '' });
		expect(said).toEqual(['Sonnet 5.5']);
		expect(name).not.toContain('effort');
	});
});
describe('the chat tools', () => {
	const vault = (over: Record<string, unknown> = {}) => ({ sessionId: 'saved', pending: 0, active: 0, saved: 1, error: false, manageable: true, panelId: 'vault-panel', open: vi.fn(), toggle: vi.fn(), ...over });
	it('puts the tools first and Setup last; Tasks joins them only while something runs', () => {
		vaultSummary.set(vault() as any);
		const order = (running: number) => {
			const { container } = render(ComposerContextLine, {
				newChat: false, sheetOpen: false, setup, onOpenSheet: vi.fn(), onBrowserToggle: vi.fn(),
				terminal: { open: false, toggle: vi.fn(), preload: vi.fn(), disabledReason: null }, tasks: { shown: running > 0, running, label: `${running} tasks` }
			});
			const names = [...container.querySelectorAll('button')].map((b) => b.dataset.tool ?? (b.hasAttribute('data-controls-trigger') ? 'setup' : '?'));
			cleanup();
			return names;
		};
		expect(order(2)).toEqual(['browser', 'terminal', 'vault', 'tasks', 'setup']);
		expect(order(0)).toEqual(['browser', 'terminal', 'vault', 'setup']);
	});
	it('toggles the browser and the terminal in one tap and shows which is open', async () => {
		const onBrowserToggle = vi.fn();
		const toggle = vi.fn();
		render(ComposerContextLine, { newChat: false, sheetOpen: false, onBrowserToggle, browserOpen: true, terminal: { open: false, toggle, preload: vi.fn(), disabledReason: 'No terminal on this worker' } });
		const browser = screen.getByRole('button', { name: 'Toggle live browser view' });
		const terminal = screen.getByRole('button', { name: 'Toggle terminal' });
		expect(browser.getAttribute('aria-pressed')).toBe('true');
		expect(terminal.getAttribute('aria-pressed')).toBe('false');
		expect(document.getElementById(terminal.getAttribute('aria-describedby')!)?.textContent).toBe('No terminal on this worker');
		await fireEvent.click(browser);
		await fireEvent.click(terminal);
		expect(onBrowserToggle).toHaveBeenCalledTimes(1);
		expect(toggle).toHaveBeenCalledTimes(1);
	});
	it('shows the Vault only when its panel has something, and opens it', async () => {
		const { container } = render(ComposerContextLine, { newChat: false, sheetOpen: false });
		expect(container.querySelector('[data-tool="vault"]')).toBeNull();
		const summary = vault({ pending: 2 });
		vaultSummary.set(summary as any);
		const button = await screen.findByRole('button', { name: 'Vault: 2 waiting for you' });
		await fireEvent.click(button);
		expect(summary.open).toHaveBeenCalledTimes(1);
		cleanup();
		// Like the desktop chip: not on a new chat.
		const fresh = render(ComposerContextLine, { newChat: true, sheetOpen: false });
		expect(fresh.container.querySelector('[data-tool="vault"]')).toBeNull();
	});
	it('opens the task list from Tasks and Setup from Setup', async () => {
		const onOpenSheet = vi.fn();
		render(ComposerContextLine, { newChat: false, sheetOpen: false, setup, onOpenSheet, tasks: { shown: true, running: 1, label: '1 task running: 1 shell' } });
		await fireEvent.click(screen.getByRole('button', { name: '1 task running: 1 shell. Open the list' }));
		await fireEvent.click(screen.getByRole('button', { name: /^Setup: Opus/ }));
		expect(onOpenSheet.mock.calls).toEqual([['tasks'], ['setup']]);
	});
});
