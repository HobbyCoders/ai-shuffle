/**
 * The phone's chat controls (#1816): the quick bar under the composer and
 * the Chat controls panel it opens. Replaces the tests of the old in-place
 * sheet; the behaviours that sheet guaranteed (locked voice model, effort
 * explanation, fast mode only where supported, Away before the first message,
 * the shared searchable model picker with its context window, Escape going
 * back before closing) are pinned again here against the new layout.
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
import { vaultSummary, type VaultSummary } from '$lib/stores/vault';
import { page } from '$app/state';
import { appHistory, resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';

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

/** A finger drag from `from` by (dx, dy), through the window listeners the sheet uses. */
async function drag(target: Element, dx: number, dy: number, from = { x: 100, y: 700 }) {
	await fireEvent.pointerDown(target, { pointerId: 7, button: 0, clientX: from.x, clientY: from.y });
	for (let i = 1; i <= 4; i++) {
		await fireEvent.pointerMove(window, { pointerId: 7, clientX: from.x + (dx * i) / 4, clientY: from.y + (dy * i) / 4 });
	}
	await fireEvent.pointerUp(window, { pointerId: 7, clientX: from.x + dx, clientY: from.y + dy });
}

describe('quick bar', () => {
	it('opens a compact tool-access picker, with Bypass reachable by a deliberate tap', async () => {
		const onPermissionSelect = vi.fn();
		render(MobileComposerControlsSheet, { props: props({ newChat: true, onPermissionSelect }) });
		await fireEvent.click(cell(/^Permission mode/));
		const picker = screen.getByRole('dialog', { name: 'Tool access' });
		expect(within(picker).getAllByRole('radio').map((r) => r.textContent?.trim())).toEqual(['Ask first', 'Auto', 'Accept edits', 'Bypass']);
		await fireEvent.click(within(picker).getByRole('radio', { name: 'Bypass' }));
		expect(onPermissionSelect).toHaveBeenCalledExactlyOnceWith('bypassPermissions');
	});

	it('steps tool access with a swipe but never onto Bypass', async () => {
		const onPermissionSelect = vi.fn();
		const view = render(MobileComposerControlsSheet, { props: props({ newChat: true, onPermissionSelect, permissionValue: 'auto' }) });
		await drag(cell(/^Permission mode/), 60, 0);
		expect(onPermissionSelect).toHaveBeenCalledExactlyOnceWith('acceptEdits');
		onPermissionSelect.mockClear();
		await view.rerender(props({ newChat: true, onPermissionSelect, permissionValue: 'acceptEdits' }));
		await drag(cell(/^Permission mode/), 120, 0);
		expect(onPermissionSelect).not.toHaveBeenCalled();
		// The swipe did not open the picker either.
		expect(screen.queryByRole('dialog', { name: 'Tool access' })).toBeNull();
	});
});

describe('Chat controls panel', () => {
	it('reopened during its closing slide, it starts from the list, not the page it closed on', async () => {
		// Controls on the context line reopens it from outside the sheet: a page
		// opened straight from the bar (or a context-line name) must not come
		// back with it, or a hosted page with no menu would close it at once.
		const onOpenChange = vi.fn();
		const view = render(MobileComposerControlsSheet, { props: props({ onOpenChange }) });
		await fireEvent.click(document.querySelector('[data-cell="model"]')!);
		expect(onOpenChange).toHaveBeenLastCalledWith(true);
		await view.rerender(props({ onOpenChange, open: true }));
		const shownPage = () => document.querySelector<HTMLElement>('.mcp-page.active')?.dataset.page;
		expect(shownPage()).toBe('model');
		await view.rerender(props({ onOpenChange, open: false }));
		onOpenChange.mockClear();
		await view.rerender(props({ onOpenChange, open: true }));
		await tick();
		expect(panel().getAttribute('aria-hidden')).toBe('false');
		expect(shownPage()).toBe('main');
		expect(onOpenChange).not.toHaveBeenCalled();
	});

	it('applies effort and tool access from the panel', async () => {
		const onEffortSelect = vi.fn();
		const onPermissionSelect = vi.fn();
		render(MobileComposerControlsSheet, { props: props({ open: true, onEffortSelect, onPermissionSelect }) });
		const efforts = within(panel()).getByRole('radiogroup', { name: 'Reasoning effort' });
		await fireEvent.click(within(efforts).getByRole('radio', { name: /Low/ }));
		expect(onEffortSelect).toHaveBeenCalledExactlyOnceWith('low');
		const access = within(panel()).getByRole('radiogroup', { name: 'Tool access' });
		await fireEvent.click(within(access).getByRole('radio', { name: /Accept edits/ }));
		expect(onPermissionSelect).toHaveBeenCalledExactlyOnceWith('acceptEdits');
	});

	it('keeps Away locked until the chat has started', async () => {
		const onToggleAway = vi.fn();
		render(MobileComposerControlsSheet, { props: props({ open: true, onToggleAway, awayAvailable: false }) });
		const away = within(panel()).getByRole('switch', { name: 'Away mode' });
		expect(away.getAttribute('aria-disabled')).toBe('true');
		expect(away.getAttribute('aria-checked')).toBe('false');
		expect(away.textContent).toContain('Available after the first message');
		await fireEvent.click(away);
		expect(onToggleAway).not.toHaveBeenCalled();
	});

	it('offers fast mode only where the model supports it', async () => {
		const onToggleFast = vi.fn();
		const view = render(MobileComposerControlsSheet, { props: props({ open: true, fastSupported: true, onToggleFast }) });
		await fireEvent.click(within(panel()).getByRole('switch', { name: 'Fast mode' }));
		expect(onToggleFast).toHaveBeenCalledOnce();
		await view.rerender(props({ open: true, fastSupported: false }));
		expect(within(panel()).queryByRole('switch', { name: 'Fast mode' })).toBeNull();
	});

	it('opens the app\'s model picker, with its context window, and returns after a pick', async () => {
		vi.spyOn(api, 'get').mockResolvedValueOnce({
			models: [{ value: 'opus', label: 'Opus', family: 'opus', context_window: 1_000_000 }], default: 'opus', legacy_map: {},
			providers: [{ id: 'codex', name: 'ChatGPT', provider_type: 'chatgpt', default_model: 'gpt-6.1-sol',
				models: [{ id: 'gpt-6.1-sol', label: 'Sol 6.1', context_window: 272_000, context_window_choices: [272_000, 1_000_000] }] }]
		});
		await hydrateModelRegistry();
		const catalog = buildModelPickerCatalog();
		const onModelSelect = vi.fn();
		const onContextChoiceSelect = vi.fn();
		render(MobileComposerControlsSheet, { props: props({
			open: true, modelOptions: catalog.options, modelGroups: catalog.groups,
			modelValue: 'prov:codex:gpt-6.1-sol', modelLabel: 'Sol 6.1', onModelSelect, onContextChoiceSelect
		}) });
		const row = within(panel()).getByRole('button', { name: 'Model: Sol 6.1' });
		// The row carries the provider's own mark, not a letter tile.
		expect(row.querySelector('svg.provider-glyph')).toBeTruthy();
		await fireEvent.click(row);
		expect(screen.getByRole('dialog', { name: 'Choose model' })).toBe(panel());
		expect(panel().classList.contains('sub')).toBe(true);
		expect(within(panel()).getByRole('button', { name: 'Back to chat controls' })).toBeTruthy();
		expect(within(panel()).getByRole('textbox', { name: /Search models/i })).toBeTruthy();
		await fireEvent.click(within(panel()).getByRole('radio', { name: '1M · Extended' }));
		expect(onContextChoiceSelect).toHaveBeenLastCalledWith('1m');
		// Escape goes back to the controls first.
		await fireEvent.keyDown(window, { key: 'Escape' });
		await waitFor(() => expect(screen.getByRole('dialog', { name: 'Chat controls' })).toBe(panel()));
	});

	it('keeps the row with no live watch while a worker is chosen for new ones (#565)', async () => {
		const get = api.get.bind(api);
		vi.spyOn(api, 'get').mockImplementation(((path: string, options?: unknown) =>
			path === '/watches'
				? Promise.resolve({ watches: [], preferred_worker_id: 'dev_laptop' })
				: get(path, options as never)) as typeof api.get);
		activeSession.setDraft('');
		render(MobileComposerControlsSheet, { props: props({ open: true }) });
		expect(await within(panel()).findByRole('button', { name: 'Watches: Where new watches run. Open the list' })).toBeTruthy();
	});

	// #1526: the marked default is the level that runs: checked, and named by the row.
	it('checks the model-default effort level and names it while nothing is pinned', () => {
		render(MobileComposerControlsSheet, { props: props({ open: true, effortValue: null, effortDefaultValue: 'high' }) });
		const effort = within(panel()).getByRole('radiogroup', { name: 'Reasoning effort' });
		expect(within(effort).getAllByRole('radio', { checked: true }).map((r) => r.textContent?.trim())).toEqual(['High']);
		expect(panel().querySelector('[data-row="effort"] .mcp-val')?.textContent).toBe('Auto (High)');
	});

	it('pops the page\'s own history entry when the on-screen Back leaves it (#705)', async () => {
		page.state = { mobileControls: true };
		render(MobileComposerControlsSheet, { props: props({ open: true }) });
		await fireEvent.click(within(panel()).getByRole('button', { name: /^Context and usage/ }));
		await appHistory.settled();
		// The page pushed its entry (the stubbed router only records it here).
		page.state = { mobileControls: true, mobileControlsPage: 'usage' };
		await tick();
		const back = vi.spyOn(history, 'back').mockImplementation(() => {});
		const go = vi.spyOn(history, 'go').mockImplementation(() => {});
		await fireEvent.click(within(panel()).getByRole('button', { name: 'Back to chat controls' }));
		expect(panel().getAttribute('aria-label')).toBe('Chat controls');
		// One pop, for the page: the panel's own entry stays for Android Back.
		await waitFor(() => expect(back).toHaveBeenCalledOnce());
		expect(go).not.toHaveBeenCalled();
	});

	it('pops both entries when the panel closes from a page, and one from the list (#705)', async () => {
		page.state = { mobileControls: true };
		const { rerender } = render(MobileComposerControlsSheet, { props: props({ open: true }) });
		await fireEvent.click(within(panel()).getByRole('button', { name: /^Context and usage/ }));
		await appHistory.settled();
		page.state = { mobileControls: true, mobileControlsPage: 'usage' };
		await tick();
		const back = vi.spyOn(history, 'back').mockImplementation(() => {});
		const go = vi.spyOn(history, 'go').mockImplementation(() => {});
		await rerender(props({ open: false }));
		await waitFor(() => expect(go).toHaveBeenCalledExactlyOnceWith(-2));
		expect(back).not.toHaveBeenCalled();
		page.state = {}; // the router lands on the entry under both
		await appHistory.settled();

		// Reopened and closed from the list: only the panel's entry to pop.
		go.mockClear();
		page.state = { mobileControls: true };
		await rerender(props({ open: true }));
		await rerender(props({ open: false }));
		await waitFor(() => expect(back).toHaveBeenCalledOnce());
		expect(go).not.toHaveBeenCalled();
	});

	describe('the Vault action', () => {
		afterEach(() => vaultSummary.set(null));
		const summary = (over: Partial<VaultSummary> = {}): VaultSummary => ({
			sessionId: 'chat-1', pending: 0, active: 0, saved: 1, error: false, manageable: true,
			open: vi.fn(), toggle: vi.fn(), ...over
		});
		const vaultAction = () => within(panel()).queryByRole('button', { name: /^Vault/ });

		it('shows only in a chat under way that has something in its Vault', async () => {
			vaultSummary.set(summary({ manageable: false }));
			const view = render(MobileComposerControlsSheet, { props: props({ open: true }) });
			expect(vaultAction()).toBeNull();
			vaultSummary.set(summary());
			await tick();
			expect(vaultAction()).toBeTruthy();
			expect(vaultAction()!.querySelector('.act-dot')).toBeNull();
			await view.rerender(props({ open: true, newChat: true }));
			expect(vaultAction()).toBeNull();
		});
	});
});
