import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { writable } from 'svelte/store';
import { page } from '$app/state';
import ComposerLine from './ComposerLine.svelte';
import ComposerToolButton from './ComposerToolButton.svelte';
import { toolButtonLabel, toolMarks, vaultTool } from './composer-tools';
import { activeSession } from '$lib/stores/active-session';
import { sessions } from '$lib/stores/app-data.svelte';
import { vaultSummary } from '$lib/stores/vault';
import { workerInstalls } from '$lib/stores/worker-presence';
import { appHistory, followOverlays, resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';
import '$lib/test-stubs/composer-dom';
vi.mock('$app/navigation', async () => {
	const { page: at } = await import('$app/state');
	const land = async (_url: string, state: App.PageState) => { at.state = state; };
	return { pushState: land, replaceState: land };
});
vi.mock('$lib/stores/active-session', () => ({ activeSession: writable({}) }));
vi.mock('$lib/stores/app-data.svelte', () => ({ projects: writable([]), clusterProjects: writable([]), profiles: writable([{ id: 'agent', name: 'Agent' }]), sessions: writable([]) }));
vi.mock('$lib/stores/git.svelte', () => ({ gitStatus: writable(null) }));
vi.mock('$lib/stores/worker-presence', () => ({ workerInstalls: writable([{ is_self: true, device_name: 'Connected worker' }]), refreshWorkerPresence: vi.fn() }));

const session = activeSession as unknown as ReturnType<typeof writable<any>>;
const rows = sessions as unknown as ReturnType<typeof writable<any[]>>;
const installs = workerInstalls as unknown as ReturnType<typeof writable<any[]>>;
const levels = ['low', 'medium', 'high'].map((value) => ({ value, label: value[0].toUpperCase() + value.slice(1), description: '' }));
const setup = {
	model: 'Opus 5.5', effort: 'High', effortOptions: levels, effortValue: 'high', effortDefault: 'high',
	accessMode: 'default', bypass: false, away: false
};
const reading = { read: true, percent: 62, over: false, used: null, severity: 'neutral' as const, plan: null };
const vault = (over: Record<string, unknown> = {}) => ({
	sessionId: 'saved', pending: 0, items: [], active: 0, saved: 1, error: false, manageable: true, panelId: 'vault-panel', open: vi.fn(), toggle: vi.fn(), ...over
}) as any;
const terminal = (over: Record<string, unknown> = {}) => ({ open: false, toggle: vi.fn(), preload: vi.fn(), disabledReason: null, ...over });

function line(props: Record<string, unknown> = {}) {
	return render(ComposerLine, { newChat: false, sheetOpen: false, onOpenSheet: vi.fn(), setup, usage: reading, ...props } as any);
}
const word = (name: string) => document.querySelector<HTMLButtonElement>(`[data-line="${name}"]`);
const tools = () => [...document.querySelectorAll<HTMLElement>('.tray .tool')].map((tool) => tool.dataset.tool);
const tray = () => document.querySelector<HTMLElement>('.tray');

beforeEach(() => {
	resetAppHistoryForTests();
	page.state = {};
	installs.set([{ is_self: true, device_name: 'Connected worker' }]);
	rows.set([]);
	vaultSummary.set(null);
	session.set({ sessionId: 'saved', profile: 'agent', ownerDeviceName: 'Owner worker', deviceIntent: { name: 'Stale intent' } });
});
afterEach(cleanup);

describe('the status line', () => {
	it('says the model, its effort and how full this chat is, and nothing else', () => {
		const { container } = line({ tasks: { shown: true, running: 3, label: '3 tasks running' } });
		expect([...container.querySelectorAll('.word')].map((el) => el.textContent?.trim())).toEqual(['Opus 5.5', 'High', 'Context 62%']);
		expect(container.querySelector<HTMLElement>('.track i')!.style.transform).toBe('scaleX(0.62)');
		// The number is this chat's context, never the plan: the name says so in full.
		expect(word('usage')!.getAttribute('aria-label')).toBe("Context and usage: this chat's context is 62% full");
	});
	it('names a plan only when the chat has one that is nearly used up', () => {
		line({ usage: { ...reading, plan: { text: 'Plan 6% left', over: false } } });
		expect(word('usage')!.querySelector('.plan')?.textContent).toBe('Plan 6% left');
		expect(word('usage')!.getAttribute('aria-label')).toContain('Plan 6% left');
	});
	it('invents no number: without a reading, over the limit, or with a window nobody knows', () => {
		const said = (usage: unknown) => {
			line({ usage });
			const out = [word('usage')!.textContent!.trim(), document.querySelector<HTMLElement>('.track i')!.style.transform];
			cleanup();
			return out;
		};
		expect(said(null)).toEqual(['Usage', 'scaleX(0)']);
		expect(said({ ...reading, read: false, percent: 0 })).toEqual(['Usage', 'scaleX(0)']);
		expect(said({ ...reading, used: '12k' })).toEqual(['Context 12k', 'scaleX(0)']);
		expect(said({ ...reading, over: true, severity: 'danger' })).toEqual(['Context over limit', 'scaleX(1)']);
	});
	it('opens the model and usage in one tap, and locks both choices with the model', async () => {
		const onOpenSheet = vi.fn();
		const view = line({ onOpenSheet });
		await fireEvent.click(word('model')!);
		await fireEvent.click(word('usage')!);
		expect(onOpenSheet.mock.calls).toEqual([['model'], ['usage']]);
		await view.rerender({ setup: { ...setup, modelLocked: true } } as any);
		expect(word('model')!.getAttribute('aria-label')).toBe('Model: Opus 5.5, locked for this chat');
		expect(word('effort')!.disabled).toBe(true);
	});
	it('puts the effort bar in its own place, and the line back after a pick', async () => {
		const onEffort = vi.fn();
		line({ onEffort });
		await fireEvent.click(word('effort')!);
		const bar = screen.getByRole('slider', { name: 'Reasoning effort' });
		expect(bar.getAttribute('aria-valuetext')).toBe('High');
		await fireEvent.input(bar, { target: { value: '0' } });
		expect(onEffort).not.toHaveBeenCalled();
		await fireEvent.keyDown(bar, { key: 'Enter' });
		expect(onEffort).toHaveBeenCalledExactlyOnceWith('low');
		await waitFor(() => expect(screen.queryByRole('slider')).toBeNull());
	});
	it('lets the one level of a model that names no default be picked', async () => {
		const onEffort = vi.fn();
		const onOpenSheet = vi.fn();
		line({ onEffort, onOpenSheet, setup: { ...setup, effort: 'Default', effortOptions: [levels[2]], effortValue: null, effortDefault: null } });
		expect(word('effort')!.textContent).toBe('Default');
		await fireEvent.click(word('effort')!);
		const only = screen.getByRole('button', { name: 'High', pressed: false });
		// Opened by keyboard (a click with no pointer), so focus goes along.
		expect(document.activeElement).toBe(only);
		await fireEvent.click(only);
		expect(onEffort).toHaveBeenCalledExactlyOnceWith('high');
		expect(onOpenSheet).not.toHaveBeenCalled();
		await waitFor(() => expect(screen.queryByRole('button', { name: 'High', pressed: false })).toBeNull());
	});
	it('has no effort where the model has no levels, and no track on a new chat', () => {
		const { container } = line({ newChat: true, setup: { ...setup, effort: '', effortOptions: [] } });
		expect(word('effort')).toBeNull();
		expect(container.querySelector('.track')).toBeNull();
	});
});

describe('the bolt on the effort bar', () => {
	const fast = { fastEnabled: false, fastPending: false, fastWaitsForNextMessage: false, ultrafastSupported: false, ultrafastEnabled: false, ultrafastBilling: 'api' as const };
	const tiers = { ...fast, ultrafastSupported: true };
	const withSpeed = (speed: Record<string, unknown> | null, over: Record<string, unknown> = {}) => ({ setup: { ...setup, ...over, speed } });
	const bolt = () => screen.getByTestId('speed-bolt') as HTMLButtonElement;
	const bar = () => document.querySelector('.effort');
	const notes = () => [...document.querySelectorAll('.effort [role="status"] p')].map((p) => p.textContent);
	const rest = () => new Promise((done) => setTimeout(done, 500));

	it('turns Fast on and off, and the bar stays open for the next tap', async () => {
		const onToggleFast = vi.fn();
		const onSelectSpeed = vi.fn();
		const handlers = { onToggleFast, onSelectSpeed, onEffort: vi.fn() };
		const view = line({ ...handlers, ...withSpeed(fast) });
		await fireEvent.click(word('effort')!);
		expect(bolt().getAttribute('aria-label')).toBe('Fast mode');
		expect(bolt().getAttribute('aria-pressed')).toBe('false');
		await fireEvent.pointerDown(bolt());
		await fireEvent.click(bolt());
		await view.rerender(withSpeed({ ...fast, fastEnabled: true }) as any);
		expect(bolt().getAttribute('aria-pressed')).toBe('true');
		expect(bolt().querySelectorAll('svg')).toHaveLength(1);
		await rest();
		await fireEvent.click(bolt());
		expect(onToggleFast).toHaveBeenCalledTimes(2);
		expect(onSelectSpeed).not.toHaveBeenCalled();
		expect(handlers.onEffort).not.toHaveBeenCalled();
	});
	it('steps Standard, Fast, Ultrafast, Standard where the route carries Ultrafast', async () => {
		const onSelectSpeed = vi.fn();
		const view = line({ onEffort: vi.fn(), onSelectSpeed, ...withSpeed(tiers) });
		await fireEvent.click(word('effort')!);
		expect(bolt().getAttribute('aria-label')).toBe('Speed: Standard');
		expect(notes()).toEqual([]);
		await fireEvent.click(bolt());
		await view.rerender(withSpeed({ ...tiers, fastEnabled: true }) as any);
		expect(bolt().getAttribute('aria-label')).toBe('Speed: Fast');
		// Read before the tap that picks it.
		expect(notes()).toEqual(['Ultrafast costs several times the Standard price']);
		await fireEvent.click(bolt());
		await view.rerender(withSpeed({ ...tiers, fastEnabled: true, ultrafastEnabled: true, ultrafastBilling: 'plan' }) as any);
		expect(bolt().getAttribute('aria-label')).toBe('Speed: Ultrafast');
		expect(bolt().querySelectorAll('svg')).toHaveLength(2);
		expect(notes()).toEqual(['Ultrafast uses about 8x the plan allowance']);
		await fireEvent.click(bolt());
		expect(onSelectSpeed.mock.calls).toEqual([['fast'], ['ultrafast'], ['standard']]);
		expect(bar()).toBeTruthy();
	});
	it('a second quick tap moves on from the first while the chat still saves it', async () => {
		const onSelectSpeed = vi.fn(() => new Promise<void>(() => {}));
		line({ onEffort: vi.fn(), onSelectSpeed, ...withSpeed(tiers) });
		await fireEvent.click(word('effort')!);
		await fireEvent.click(bolt());
		await fireEvent.click(bolt());
		expect(onSelectSpeed.mock.calls).toEqual([['fast'], ['ultrafast']]);
		expect(bolt().getAttribute('aria-label')).toBe('Speed: Ultrafast');
	});
	it('takes no tap, and claims no speed, while the chat\'s own setting loads', async () => {
		const onToggleFast = vi.fn();
		line({ onEffort: vi.fn(), onToggleFast, ...withSpeed({ ...fast, fastEnabled: true, fastPending: true }) });
		expect(word('effort')!.getAttribute('aria-label')).toBe('Effort: High');
		await fireEvent.click(word('effort')!);
		expect(bolt().disabled).toBe(true);
		expect(bolt().getAttribute('aria-busy')).toBe('true');
		expect(bolt().getAttribute('aria-label')).toBe('Fast mode: loading');
		await fireEvent.click(bolt());
		expect(onToggleFast).not.toHaveBeenCalled();
		expect(notes()).toEqual([]);
	});
	it('a tap on the bolt while a picked level rests keeps the bar open; the pick alone closes it', async () => {
		const onEffort = vi.fn();
		line({ onEffort, onToggleFast: vi.fn(), ...withSpeed(fast) });
		await fireEvent.click(word('effort')!);
		const slider = screen.getByRole('slider', { name: 'Reasoning effort' });
		await fireEvent.input(slider, { target: { value: '0' } });
		await fireEvent.keyDown(slider, { key: 'Enter' });
		await fireEvent.pointerDown(bolt());
		await rest();
		expect(bar()).toBeTruthy();
		await fireEvent.click(bolt());
		await rest();
		expect(bar()).toBeTruthy();
		await fireEvent.keyDown(slider, { key: 'Enter' });
		await waitFor(() => expect(bar()).toBeNull());
	});
	it('says when a change counts from the next message, only while the bar is open', async () => {
		line({ onEffort: vi.fn(), ...withSpeed({ ...fast, fastEnabled: true, fastWaitsForNextMessage: true }) });
		expect(document.body.textContent).not.toContain('next message');
		await fireEvent.click(word('effort')!);
		expect(notes()).toEqual(['Fast costs more', 'Fast mode turns on with your next message. This turn finishes at its current speed.']);
		await fireEvent.keyDown(document.body, { key: 'Escape' });
		await waitFor(() => expect(bar()).toBeNull());
		expect(document.body.textContent).not.toContain('next message');
	});
	it('says the speed in the word and in its name', async () => {
		const view = line({ onEffort: vi.fn(), ...withSpeed(tiers) });
		const said = () => [word('effort')!.textContent!.trim(), word('effort')!.getAttribute('aria-label'), word('effort')!.querySelector<HTMLElement>('.speed-label')!.dataset.speed];
		expect(said()).toEqual(['High', 'Effort: High', 'standard']);
		await view.rerender(withSpeed({ ...tiers, fastEnabled: true }) as any);
		expect(said()).toEqual(['High', 'Effort: High, Fast', 'fast']);
		await view.rerender(withSpeed({ ...tiers, fastEnabled: true, ultrafastEnabled: true }) as any);
		expect(said()).toEqual(['High', 'Effort: High, Ultrafast', 'ultrafast']);
	});
	it('keeps Fast in reach of a model without levels: one word, the same in every speed', async () => {
		const onOpenSheet = vi.fn();
		const onToggleFast = vi.fn();
		const none = { effort: '', effortOptions: [] };
		const view = line({ onEffort: vi.fn(), onOpenSheet, onToggleFast, ...withSpeed(fast, none) });
		expect(word('effort')!.textContent!.trim()).toBe('Speed');
		expect(word('effort')!.getAttribute('aria-label')).toBe('Speed: Standard');
		await fireEvent.click(word('effort')!);
		expect(onOpenSheet).not.toHaveBeenCalled();
		expect(screen.queryByRole('slider')).toBeNull();
		expect(document.activeElement).toBe(bolt());
		await fireEvent.click(bolt());
		expect(onToggleFast).toHaveBeenCalledOnce();
		await view.rerender(withSpeed({ ...fast, fastEnabled: true }, none) as any);
		expect(document.querySelector('.effort .level')!.textContent).toBe('Fast');
		expect(word('effort')!.textContent!.trim()).toBe('Speed');
		expect(word('effort')!.getAttribute('aria-label')).toBe('Speed: Fast');
	});
	it('a level whose choices are not known still opens Setup, unless there is a bolt to show', async () => {
		const onOpenSheet = vi.fn();
		const pinned = { effort: 'minimal', effortOptions: [] };
		const view = line({ onEffort: vi.fn(), onOpenSheet, ...withSpeed(null, pinned) });
		await fireEvent.click(word('effort')!);
		expect(onOpenSheet.mock.calls).toEqual([['setup']]);
		await view.rerender(withSpeed(fast, pinned) as any);
		await fireEvent.click(word('effort')!);
		expect(onOpenSheet).toHaveBeenCalledOnce();
		expect(document.querySelector('.effort .level')!.textContent).toBe('minimal, Standard');
		expect(bolt()).toBeTruthy();
	});
	it('a locked model shows its speed and offers no change; without Fast there is no bolt', async () => {
		const view = line({ onEffort: vi.fn(), ...withSpeed({ ...fast, fastEnabled: true }, { modelLocked: true }) });
		expect(word('effort')!.disabled).toBe(true);
		expect(word('effort')!.getAttribute('aria-label')).toBe('Effort: High, Fast');
		await view.rerender(withSpeed(fast, { modelLocked: true, effort: '', effortOptions: [] }) as any);
		expect(word('effort')).toBeNull();
		await view.rerender(withSpeed({ ...fast, fastEnabled: true }, { modelLocked: true, effort: '', effortOptions: [] }) as any);
		expect([word('effort')!.textContent!.trim(), word('effort')!.getAttribute('aria-label'), word('effort')!.disabled]).toEqual(['Fast', 'Speed: Fast', true]);
		await view.rerender(withSpeed(null) as any);
		await fireEvent.click(word('effort')!);
		expect(screen.getByRole('slider')).toBeTruthy();
		expect(screen.queryByTestId('speed-bolt')).toBeNull();
	});
});

describe('which tools there are', () => {
	const shown = (props: Record<string, unknown>) => {
		line({ toolsOpen: true, ...props });
		const out = tools();
		cleanup();
		return out;
	};
	it('shows each one by its own rule, and never Attach: that has its own button', async () => {
		const all = { onBrowserToggle: vi.fn(), terminal: terminal(), tasks: { shown: true, running: 2, label: '2 tasks' } };
		vaultSummary.set(vault());
		expect(shown(all)).toEqual(['browser', 'terminal', 'vault', 'tasks', 'permission', 'setup']);
		expect(shown({ ...all, tasks: { shown: false, running: 0, label: '' } })).toEqual(['browser', 'terminal', 'vault', 'permission', 'setup']);
		// No browser or terminal for this viewer; the Vault is not on a new chat.
		expect(shown({ newChat: true })).toEqual(['permission', 'setup']);
		vaultSummary.set(vault({ manageable: false }));
		expect(shown({})).toEqual(['permission', 'setup']);
	});
	it('puts a waiting or broken Vault first, where the mark sends the eye', () => {
		const all = { onBrowserToggle: vi.fn(), terminal: terminal() };
		vaultSummary.set(vault({ pending: 2 }));
		expect(shown(all)[0]).toBe('vault');
		vaultSummary.set(vault({ error: true }));
		expect(shown(all)[0]).toBe('vault');
		vaultSummary.set(vault({ active: 1 }));
		expect(shown(all)[0]).toBe('browser');
	});
	it('counts running tasks on Tasks, and names each tool in words', () => {
		vaultSummary.set(vault({ pending: 2 }));
		line({ toolsOpen: true, tasks: { shown: true, running: 12, label: '12 tasks running' } });
		expect(document.querySelector('[data-tool="tasks"] .count')?.textContent).toBe('9+');
		expect(screen.getByRole('button', { name: '12 tasks running. Open the list' })).toBeTruthy();
		expect(screen.getByRole('button', { name: 'Vault: 2 waiting for you' })).toBeTruthy();
		expect(screen.getByRole('button', { name: 'Permission mode: Ask first' })).toBeTruthy();
	});
	it('says why the terminal cannot open here, and still answers a tap', async () => {
		const given = terminal({ disabledReason: 'No terminal on this worker' });
		line({ toolsOpen: true, terminal: given });
		const button = screen.getByRole('button', { name: 'Toggle terminal' });
		expect(document.getElementById(button.getAttribute('aria-describedby')!)?.textContent).toBe('No terminal on this worker');
		await fireEvent.click(button);
		expect(given.toggle).toHaveBeenCalledOnce();
	});
});

describe('the tools coming out and going back', () => {
	it('a tool runs and closes the row', async () => {
		const onOpenSheet = vi.fn();
		const onBrowserToggle = vi.fn();
		const { component } = line({ onOpenSheet, onBrowserToggle });
		for (const [name, done] of [['browser', () => expect(onBrowserToggle).toHaveBeenCalledOnce()], ['permission', () => expect(onOpenSheet).toHaveBeenLastCalledWith('permissions')], ['setup', () => expect(onOpenSheet).toHaveBeenLastCalledWith('setup')]] as const) {
			(component as any).toggleTools();
			await waitFor(() => expect(tray()).toBeTruthy());
			await fireEvent.click(document.querySelector(`[data-tool="${name}"]`)!);
			done();
			await waitFor(() => expect(tray()).toBeNull());
		}
	});
	it('takes the line out of reach while it is open', async () => {
		const { component, container } = line();
		(component as any).toggleTools();
		await waitFor(() => expect(tray()).toBeTruthy());
		expect(container.querySelector<HTMLElement>('.status')!.inert).toBe(true);
		(component as any).toggleTools();
		await waitFor(() => expect(tray()).toBeNull());
		expect(container.querySelector<HTMLElement>('.status')!.inert).toBe(false);
	});
	it.each([
		['Escape', () => fireEvent.keyDown(document.body, { key: 'Escape' })],
		['a tap elsewhere', () => fireEvent.pointerDown(document.body)],
		['Android Back', async () => { await appHistory.settled(); expect(page.state).toEqual({ composerLine: true }); followOverlays({}); }]
	])('%s closes it', async (_name, act) => {
		const { component } = line();
		(component as any).toggleTools();
		await waitFor(() => expect(tray()).toBeTruthy());
		await tick();
		await act();
		await waitFor(() => expect(tray()).toBeNull());
	});
	it('stays open under a tap on the row itself, and another chat starts closed', async () => {
		const { component } = line();
		(component as any).toggleTools();
		await waitFor(() => expect(tray()).toBeTruthy());
		await fireEvent.pointerDown(document.querySelector('[data-tool="setup"]')!);
		await tick();
		expect(tray()!.inert).toBe(false);
		session.set({ sessionId: 'another', profile: 'agent' });
		await waitFor(() => expect(tray()).toBeNull());
	});
	it('opened by keyboard, focus goes along the tools with the arrows and back to the button', async () => {
		const button = document.createElement('button');
		document.body.append(button);
		try {
			const { component } = line({ onBrowserToggle: vi.fn(), toolButton: () => button });
			(component as any).toggleTools(true);
			await waitFor(() => expect(document.activeElement?.getAttribute('data-tool')).toBe('browser'));
			await fireEvent.keyDown(document.activeElement!, { key: 'ArrowRight' });
			expect(document.activeElement?.getAttribute('data-tool')).toBe('permission');
			await fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
			expect(document.activeElement).toBe(button);
		} finally {
			button.remove();
		}
	});
	it('never lets a sideways swipe reach the drawer', () => {
		const { container } = line({ toolsOpen: true });
		expect(tray()!.closest('[data-no-drawer-swipe]')).toBe(container.querySelector('.composer-line'));
	});
});

describe("the tool button's mark", () => {
	const button = (props: Record<string, unknown> = {}) => {
		const { container } = render(ComposerToolButton, { open: false, newChat: false, setup, trayId: 'tools', onToggle: vi.fn(), ...props } as any);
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
	it('says nothing about Bypass, which the permission tool in the row shows', () => {
		expect(button({ setup: { ...setup, bypass: true } })).toMatchObject({ name: 'Tools', marks: [] });
	});
	it('says nothing about work that runs or access that is only active', () => {
		expect(toolMarks(vaultTool(vault({ active: 2 }), false), setup)).toEqual([]);
		expect(toolButtonLabel([])).toBe('Tools');
	});
});

describe('Setup says where the chat runs', () => {
	const setupName = (props: Record<string, unknown> = {}) => {
		line({ toolsOpen: true, ...props });
		const name = document.querySelector('[data-tool="setup"]')!.getAttribute('aria-label');
		cleanup();
		return name;
	};
	it('names the agent and the place', () => {
		expect(setupName()).toBe('Setup: Agent, runs on Owner worker, no project');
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
});
