/**
 * The phone's chat controls (docs/specs/phone-chat-controls.md): the quick bar
 * under the composer and the sheet each of its cells opens. The behaviours the
 * one-panel layout guaranteed (effort and its model default, fast mode only
 * where supported, Away before the first message, the shared searchable model
 * picker with its context limit, one Back entry per sheet) are pinned here
 * against the sheet that now owns each.
 */
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import MobileComposerControlsSheet from '$lib/components/chat/phone/MobileComposerControlsSheet.svelte';
import { platform } from '$lib/stores/platform.svelte';
import '$lib/test-stubs/composer-dom';
import { activeSession } from '$lib/stores/active-session';
import { appMode } from '$lib/stores/sessionMode.svelte';
import { api } from '$lib/api/client';
import { hydrateModelRegistry } from '$lib/constants/models';
import { buildModelPickerCatalog } from '$lib/constants/model-picker';
import { __resetWatches } from '$lib/stores/watches';
import { __resetWatchChats } from '$lib/stores/watch-chats';
import { page } from '$app/state';
import { appHistory, leaveOverlays, resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';

vi.hoisted(() => {
	vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404, json: async () => ({}) }));
});
afterAll(() => vi.unstubAllGlobals());
beforeEach(() => {
	resetAppHistoryForTests();
	platform.set('mobile');
});
afterEach(() => {
	cleanup();
	vi.restoreAllMocks();
	platform.set('desktop');
	appMode.set('code');
	activeSession.newChat();
	__resetWatches();
	__resetWatchChats();
	page.state = {};
	document.querySelectorAll('.mcp-portal').forEach((n) => n.remove());
});

const ACCESS = [
	{ value: 'default', label: 'Ask first', description: 'Confirm before tools' },
	{ value: 'auto', label: 'Auto', description: 'Model decides per tool call' },
	{ value: 'acceptEdits', label: 'Accept Edits', description: 'File edits run without asking' },
	{ value: 'bypassPermissions', label: 'Bypass', description: 'Execute all tools' }
];
const EFFORT = ['low', 'medium', 'high', 'xhigh', 'max'].map((value) => ({
	value, label: value === 'xhigh' ? 'XHigh' : value[0].toUpperCase() + value.slice(1), description: value
}));

function props(overrides: Record<string, unknown> = {}) {
	return {
		open: false,
		onClose: vi.fn(),
		onOpenChange: vi.fn(),
		modelOptions: [
			{ value: 'sonnet', label: 'Sonnet', description: 'Balanced', group: 'Claude', groupKey: 'claude', groupSubtext: 'Pro' },
			{ value: 'opus', label: 'Opus', description: 'Deep', group: 'Claude', groupKey: 'claude', groupSubtext: 'Pro' }
		],
		modelValue: 'opus',
		modelLabel: 'Opus',
		onModelSelect: vi.fn(),
		contextChoice: 'standard' as const,
		onContextChoiceSelect: vi.fn(),
		effortOptions: EFFORT,
		effortValue: 'high',
		effortDefaultValue: 'high',
		onEffortSelect: vi.fn(),
		permissionOptions: ACCESS,
		permissionValue: 'default',
		onPermissionSelect: vi.fn(),
		onToggleAway: vi.fn(),
		awayAvailable: true,
		showSetup: false,
		...overrides
	};
}

const bar = () => screen.getByRole('toolbar', { name: /Quick controls/ });
const cell = (name: RegExp) => within(bar()).getByRole('button', { name });
const panel = () => document.querySelector<HTMLElement>('.mcp')!;
const shownPage = () => document.querySelector<HTMLElement>('.mcp-page.active')?.dataset.page;

/** A finger drag from `from` by (dx, dy), through the window listeners the sheet uses. */
async function drag(target: Element, dx: number, dy: number, from = { x: 100, y: 700 }) {
	await fireEvent.pointerDown(target, { pointerId: 7, button: 0, clientX: from.x, clientY: from.y });
	for (let i = 1; i <= 4; i++) {
		await fireEvent.pointerMove(window, { pointerId: 7, clientX: from.x + (dx * i) / 4, clientY: from.y + (dy * i) / 4 });
	}
	await fireEvent.pointerUp(window, { pointerId: 7, clientX: from.x + dx, clientY: from.y + dy });
}

/**
 * Tap a quick bar cell and let the dock answer: the sheet asks to open
 * (`onOpenChange(true)`) and the owner hands `open` back.
 */
async function openFromBar(name: RegExp, overrides: Record<string, unknown> = {}) {
	const given = props(overrides);
	const view = render(MobileComposerControlsSheet, { props: given });
	await fireEvent.click(cell(name));
	expect(given.onOpenChange).toHaveBeenLastCalledWith(true);
	await view.rerender({ ...given, open: true });
	(given.onOpenChange as ReturnType<typeof vi.fn>).mockClear();
	return { view, given };
}

describe('quick bar', () => {
	it('shows the same three cells in every chat: model, permission, usage', () => {
		render(MobileComposerControlsSheet, { props: props() });
		expect([...bar().querySelectorAll<HTMLElement>('[data-cell]')].map((c) => c.dataset.cell)).toEqual(['model', 'access', 'usage']);
		// The model chip says the level that runs; nothing else lives on the bar.
		expect(cell(/^Model/).getAttribute('aria-label')).toBe('Model: Opus, reasoning effort High');
		expect(cell(/^Permission mode/).getAttribute('aria-label')).toBe('Permission mode: Ask first');
	});

	it('opens Permissions as a list, with Bypass reachable by a deliberate tap', async () => {
		const { given } = await openFromBar(/^Permission mode/, { newChat: true });
		expect(screen.getByRole('dialog', { name: 'Permissions' })).toBe(panel());
		expect(panel().dataset.sheet).toBe('permissions');
		const access = within(panel()).getByRole('radiogroup', { name: 'Tool access' });
		expect(within(access).getAllByRole('radio').map((r) => r.getAttribute('aria-label'))).toEqual(['Ask first', 'Auto', 'Accept edits', 'Bypass']);
		// Each mode says what it does before the tap.
		expect(within(access).getByRole('radio', { name: 'Bypass' }).textContent).toContain('Runs every tool unasked');
		await fireEvent.click(within(access).getByRole('radio', { name: 'Bypass' }));
		expect(given.onPermissionSelect).toHaveBeenCalledExactlyOnceWith('bypassPermissions');
		// A pick closes the sheet: the chip shows the result.
		expect(given.onOpenChange).toHaveBeenLastCalledWith(false);
	});

	it('steps tool access with a swipe but never onto Bypass', async () => {
		const onPermissionSelect = vi.fn();
		const onOpenChange = vi.fn();
		const view = render(MobileComposerControlsSheet, { props: props({ newChat: true, onPermissionSelect, onOpenChange, permissionValue: 'auto' }) });
		await drag(cell(/^Permission mode/), 60, 0);
		expect(onPermissionSelect).toHaveBeenCalledExactlyOnceWith('acceptEdits');
		onPermissionSelect.mockClear();
		await view.rerender(props({ newChat: true, onPermissionSelect, onOpenChange, permissionValue: 'acceptEdits' }));
		await drag(cell(/^Permission mode/), 120, 0);
		expect(onPermissionSelect).not.toHaveBeenCalled();
		// The swipe did not open the sheet either.
		expect(onOpenChange).not.toHaveBeenCalled();
	});

	it('does not step tool access once the chat has started', async () => {
		const onPermissionSelect = vi.fn();
		render(MobileComposerControlsSheet, { props: props({ newChat: false, onPermissionSelect, permissionValue: 'auto' }) });
		await drag(cell(/^Permission mode/), 60, 0);
		expect(onPermissionSelect).not.toHaveBeenCalled();
	});
});

describe('the sheets', () => {
	it('opens the sheet its cell names, and another cell swaps the body in place', async () => {
		const { view, given } = await openFromBar(/^Model/);
		expect(screen.getByRole('dialog', { name: 'Model' })).toBe(panel());
		expect(cell(/^Model/).getAttribute('aria-expanded')).toBe('true');
		expect(cell(/^Permission mode/).getAttribute('aria-expanded')).toBe('false');
		// The context line asks for Setup while Model is still up.
		await view.rerender({ ...given, open: true, sheet: 'setup' });
		await view.rerender({ ...given, open: false, sheet: null });
		await view.rerender({ ...given, open: true, sheet: 'setup' });
		expect(screen.getByRole('dialog', { name: 'Setup' })).toBe(panel());
		expect(cell(/^Model/).getAttribute('aria-expanded')).toBe('false');
	});

	it('reopened during its closing slide, it starts from the list, not the page it closed on', async () => {
		// Setup on the context line reopens the sheet from outside it: the task
		// list, a page with no way back, must not come back with it.
		const onOpenChange = vi.fn();
		const view = render(MobileComposerControlsSheet, { props: props({ onOpenChange, open: true, sheet: 'tasks' }) });
		await tick();
		expect(shownPage()).toBe('tasks');
		await view.rerender(props({ onOpenChange, open: false, sheet: null }));
		onOpenChange.mockClear();
		await view.rerender(props({ onOpenChange, open: true, sheet: 'setup' }));
		await tick();
		expect(panel().getAttribute('aria-hidden')).toBe('false');
		expect(panel().getAttribute('aria-label')).toBe('Setup');
		expect(shownPage()).toBe('main');
		expect(onOpenChange).not.toHaveBeenCalled();
	});

	it('applies an effort pick from Model and closes', async () => {
		const { given } = await openFromBar(/^Model/);
		const efforts = within(panel()).getByRole('radiogroup', { name: 'Reasoning effort' });
		await fireEvent.click(within(efforts).getByRole('radio', { name: /Low/ }));
		expect(given.onEffortSelect).toHaveBeenCalledExactlyOnceWith('low');
		expect(given.onOpenChange).toHaveBeenLastCalledWith(false);
	});

	it('applies a tool access pick from Permissions and closes', async () => {
		const { given } = await openFromBar(/^Permission mode/);
		const access = within(panel()).getByRole('radiogroup', { name: 'Tool access' });
		await fireEvent.click(within(access).getByRole('radio', { name: 'Accept edits' }));
		expect(given.onPermissionSelect).toHaveBeenCalledExactlyOnceWith('acceptEdits');
		expect(given.onOpenChange).toHaveBeenLastCalledWith(false);
	});

	it('keeps Away locked until the chat has started', async () => {
		const { given } = await openFromBar(/^Permission mode/, { awayAvailable: false });
		const away = within(panel()).getByRole('switch', { name: 'Away mode' });
		expect(away.getAttribute('aria-disabled')).toBe('true');
		expect(away.getAttribute('aria-checked')).toBe('false');
		expect(away.textContent).toContain('Available after the first message');
		await fireEvent.click(away);
		expect(given.onToggleAway).not.toHaveBeenCalled();
	});

	it('turns Away on from Permissions and stays open: a switch is not a pick', async () => {
		const { given } = await openFromBar(/^Permission mode/);
		await fireEvent.click(within(panel()).getByRole('switch', { name: 'Away mode' }));
		expect(given.onToggleAway).toHaveBeenCalledOnce();
		expect(given.onOpenChange).not.toHaveBeenCalled();
	});

	it('offers fast mode only where the model supports it', async () => {
		const onToggleFast = vi.fn();
		const { view, given } = await openFromBar(/^Model/, { fastSupported: true, onToggleFast });
		await fireEvent.click(within(panel()).getByRole('switch', { name: 'Fast mode' }));
		expect(onToggleFast).toHaveBeenCalledOnce();
		// The switch stays on screen: the sheet does not close.
		expect(given.onOpenChange).not.toHaveBeenCalled();
		await view.rerender({ ...given, open: true, fastSupported: false });
		expect(within(panel()).queryByRole('switch', { name: 'Fast mode' })).toBeNull();
	});

	it('shows the app\'s model picker in Model, with its context limit, and closes on a pick', async () => {
		vi.spyOn(api, 'get').mockResolvedValueOnce({
			models: [{ value: 'opus', label: 'Opus', family: 'opus', context_window: 1_000_000 }], default: 'opus', legacy_map: {},
			providers: [{ id: 'codex', name: 'ChatGPT', provider_type: 'chatgpt', default_model: 'gpt-6.1-sol',
				models: [{ id: 'gpt-6.1-sol', label: 'Sol 6.1', context_window: 272_000, context_window_choices: [272_000, 1_000_000] }] }]
		});
		await hydrateModelRegistry();
		const catalog = buildModelPickerCatalog();
		const { given } = await openFromBar(/^Model/, {
			modelOptions: catalog.options, modelGroups: catalog.groups,
			modelValue: 'prov:codex:gpt-6.1-sol', modelLabel: 'Sol 6.1'
		});
		expect(screen.getByRole('dialog', { name: 'Model' })).toBe(panel());
		// The sheet covers the chip: its first card names the model, with the provider's own mark.
		const inUse = panel().querySelector<HTMLElement>('[data-model-in-use]')!;
		expect(inUse.textContent?.trim()).toBe('Sol 6.1');
		expect(inUse.querySelector('svg.provider-glyph')).toBeTruthy();
		// One sheet, no page behind it: the search and the context limit are both here.
		expect(panel().classList.contains('sub')).toBe(false);
		expect(within(panel()).getByRole('textbox', { name: /Search models/i })).toBeTruthy();
		expect(within(panel()).getByRole('button', { name: 'Go to Context limit for Sol 6.1' })).toBeTruthy();
		await fireEvent.click(within(panel()).getByRole('radio', { name: '1M · Extended' }));
		expect(given.onContextChoiceSelect).toHaveBeenLastCalledWith('1m');
		expect(given.onOpenChange).not.toHaveBeenCalled();
		// Escape closes the sheet: there is no list to go back to.
		await fireEvent.keyDown(window, { key: 'Escape' });
		expect(given.onOpenChange).toHaveBeenLastCalledWith(false);
	});

	it('says why a locked model cannot be changed, with nothing to pick', async () => {
		await openFromBar(/^Model/, { modelLocked: true });
		expect(within(panel()).getByTestId('model-locked-note').textContent).toBe('The model is locked for this chat.');
		expect(within(panel()).queryByRole('textbox', { name: /Search models/i })).toBeNull();
		expect(within(panel()).queryByRole('radiogroup', { name: 'Reasoning effort' })).toBeNull();
		expect(cell(/^Model/).getAttribute('aria-label')).toBe('Model: Opus, locked');
	});

	it('tells the context line about the task list with no live watch while a worker is chosen for new ones (#565)', async () => {
		const get = api.get.bind(api);
		vi.spyOn(api, 'get').mockImplementation(((path: string, options?: unknown) =>
			path === '/watches'
				? Promise.resolve({ watches: [], preferred_worker_id: 'dev_laptop' })
				: get(path, options as never)) as typeof api.get);
		activeSession.setDraft('');
		const onTasksChange = vi.fn();
		render(MobileComposerControlsSheet, { props: props({ open: true, sheet: 'tasks', onTasksChange }) });
		await waitFor(() => expect(onTasksChange).toHaveBeenLastCalledWith({ shown: true, running: 0, label: 'Watches: Where new watches run' }));
		// With nothing running the list is the watches': its title says so.
		expect(panel().getAttribute('aria-label')).toBe('Watches');
	});

	// The Tasks button lives on the context line, outside the sheet, so the
	// watches have to load while every sheet is still closed.
	it('loads the watches on a cold store with every sheet closed, so the Tasks button can appear', async () => {
		const get = api.get.bind(api);
		const spy = vi.spyOn(api, 'get').mockImplementation(((path: string, options?: unknown) =>
			path === '/watches'
				? Promise.resolve({ watches: [], preferred_worker_id: 'dev_laptop' })
				: get(path, options as never)) as typeof api.get);
		activeSession.setDraft('');
		const onTasksChange = vi.fn();
		render(MobileComposerControlsSheet, { props: props({ open: false, onTasksChange }) });
		await waitFor(() => expect(onTasksChange).toHaveBeenLastCalledWith({ shown: true, running: 0, label: 'Watches: Where new watches run' }));
		expect(spy.mock.calls.some(([path]) => path === '/watches')).toBe(true);
	});

	// A chat lists the watches it created: another chat's watch gives this chat
	// no Tasks button, and a deleted chat's watch is counted in every chat.
	it('counts only this chat\'s watches and those whose chat was deleted', async () => {
		const watch = (id: string, chat: string) => ({
			id, kind: 'watch', what: id, status: 'active', last_fired_at: null, cost_usd: 0,
			creating_session_id: chat, can_pause: true, can_stop: true
		});
		let list = [watch('theirs', 'chat-elsewhere')];
		const get = api.get.bind(api);
		vi.spyOn(api, 'get').mockImplementation(((path: string, options?: unknown) => {
			if (path === '/watches') return Promise.resolve({ watches: list, preferred_worker_id: null });
			if (path === '/sessions/chat-elsewhere/state') return Promise.resolve({ session_id: 'chat-elsewhere' });
			if (path.startsWith('/sessions/') && path.endsWith('/state')) return Promise.reject({ status: 404, detail: 'Session not found' });
			return get(path, options as never);
		}) as typeof api.get);
		activeSession.setDraft('');
		const onTasksChange = vi.fn();
		const view = render(MobileComposerControlsSheet, { props: props({ open: false, onTasksChange }) });
		await waitFor(() => expect(onTasksChange).toHaveBeenCalled());
		await new Promise((r) => setTimeout(r, 50));
		expect(onTasksChange).not.toHaveBeenCalledWith(expect.objectContaining({ shown: true }));
		view.unmount();
		__resetWatches();
		__resetWatchChats();

		list = [watch('theirs', 'chat-elsewhere'), watch('orphan', 'chat-deleted')];
		render(MobileComposerControlsSheet, { props: props({ open: false, onTasksChange }) });
		await waitFor(() => expect(onTasksChange).toHaveBeenLastCalledWith({ shown: true, running: 0, label: '1 watch: Watching for changes' }));
	});

	// #1526: the marked default is the level that runs: checked, and named on the chip.
	it('checks the model-default effort level and names it while nothing is pinned', async () => {
		await openFromBar(/^Model/, { effortValue: null, effortDefaultValue: 'high' });
		const effort = within(panel()).getByRole('radiogroup', { name: 'Reasoning effort' });
		const checked = within(effort).getAllByRole('radio', { checked: true });
		expect(checked.map((r) => r.textContent?.trim())).toEqual(['High']);
		expect(document.getElementById(checked[0].getAttribute('aria-describedby')!)?.textContent).toBe('Model default');
		// The chip shows the level too, marked as Auto's choice.
		const level = bar().querySelector<HTMLElement>('[data-effort-level]')!;
		expect(level.textContent).toContain('High');
		expect(level.classList.contains('auto')).toBe(true);
		expect(within(panel()).getByRole('button', { name: 'Auto' }).getAttribute('aria-pressed')).toBe('true');
	});

	it('pops its one history entry when it closes (#705)', async () => {
		page.state = { mobileControls: true };
		const { rerender } = render(MobileComposerControlsSheet, { props: props({ open: true, sheet: 'setup' }) });
		await appHistory.settled();
		const back = vi.spyOn(history, 'back').mockImplementation(() => {});
		const go = vi.spyOn(history, 'go').mockImplementation(() => {});
		await rerender(props({ open: false }));
		await waitFor(() => expect(back).toHaveBeenCalledOnce());
		expect(go).not.toHaveBeenCalled();
	});

	it('closes when Android Back pops its entry, without popping again', async () => {
		const onOpenChange = vi.fn();
		render(MobileComposerControlsSheet, { props: props({ open: true, sheet: 'setup', onOpenChange }) });
		await appHistory.settled();
		page.state = { mobileControls: true };
		await tick();
		const back = vi.spyOn(history, 'back').mockImplementation(() => {});
		page.state = {};
		await tick();
		expect(onOpenChange).toHaveBeenLastCalledWith(false);
		expect(back).not.toHaveBeenCalled();
	});

	it('a navigation from inside it (a chat opened) closes it, popping its entry once (#2261)', async () => {
		// "Start your agent" in the Setup sheet's Runs on menu opens the agent's
		// chat: the sheet must leave first, not stay up over the new chat.
		page.state = { mobileControls: true };
		const onOpenChange = vi.fn();
		const view = render(MobileComposerControlsSheet, { props: props({ open: true, sheet: 'setup', onOpenChange }) });
		await appHistory.settled();
		const back = vi.spyOn(history, 'back').mockImplementation(() => {});
		const go = vi.spyOn(history, 'go').mockImplementation(() => {});
		leaveOverlays();
		expect(onOpenChange).toHaveBeenLastCalledWith(false);
		await view.rerender(props({ open: false, onOpenChange }));
		await waitFor(() => expect(back).toHaveBeenCalledOnce());
		expect(go).not.toHaveBeenCalled();
		// Closed, it holds nothing: a later navigation leaves it alone.
		onOpenChange.mockClear();
		leaveOverlays();
		expect(onOpenChange).not.toHaveBeenCalled();
	});
});
