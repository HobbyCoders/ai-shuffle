import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import { tick } from 'svelte';
import { SvelteMap } from 'svelte/reactivity';

const mocks = vi.hoisted(() => ({ pushState: vi.fn(), supportCaps: vi.fn() }));

vi.mock('$app/navigation', () => ({ pushState: mocks.pushState, goto: vi.fn() }));
vi.mock('$lib/stores/auth.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { auth: { checkAuth: vi.fn() }, isAdmin: writable(true) };
});
vi.mock('$lib/api/support', async (importOriginal) => ({
	...(await importOriginal<object>()),
	getSupportCapabilities: mocks.supportCaps
}));
vi.mock('$lib/stores/theme.svelte', async () => {
	const { writable } = await import('svelte/store');
	return {
		theme: { setTheme: vi.fn(), setPreset: vi.fn(), current: { preference: 'dark', resolved: 'dark', presetId: null } },
		themePreference: writable('dark'),
		currentPresetId: writable(null),
		themePresets: [{ id: 'mono', label: 'Mono', styles: { light: {}, dark: {} } }]
	};
});
vi.mock('$lib/stores/timezonePreference.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { timezonePreference: { ...writable('local'), load: vi.fn(async () => {}), setTimezone: vi.fn() } };
});

import { page } from '$app/state';
import { isAdmin } from '$lib/stores/auth.svelte';
import { layout } from '$lib/stores/layout.svelte';
import { platform } from '$lib/stores/platform.svelte';
import { sidePanel } from '$lib/stores/view-panel.svelte';
import { registerSearchShortcut } from '$lib/services/search-shortcut';
import { FEATURE_PANEL_CONTEXT } from '$lib/components/layout/feature-panel-context';
import { settingsNav, encodeTarget } from '$lib/settings/navigation.svelte';
import { aiContentPrefill, supportCaps, supportReportDialog } from '$lib/stores/support-report.svelte';
import SettingsShell from './SettingsShell.svelte';
import { resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';

const admin = isAdmin as unknown as { set: (v: boolean) => void };

beforeEach(() => {
	resetAppHistoryForTests();
	vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
	// Shared phone chrome observes the actual viewport breakpoint. jsdom omits this API.
	vi.stubGlobal('matchMedia', vi.fn((media: string) => ({
		media, matches: window.innerWidth <= 600, onchange: null,
		addEventListener: vi.fn(), removeEventListener: vi.fn(),
		addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn()
	})));
	settingsNav.reset();
	sessionStorage.clear();
	window.history.replaceState(null, '', '/');
	mocks.pushState.mockReset();
	admin.set(true);
	page.state = {};
	supportCaps.reset();
	mocks.supportCaps.mockReset();
	mocks.supportCaps.mockRejectedValue(new Error('offline'));
});
afterEach(() => {
	cleanup();
	platform.set('desktop');
	vi.restoreAllMocks();
	vi.unstubAllGlobals();
});

function nav() {
	return screen.getByRole('navigation', { name: 'Settings' });
}

describe('This phone', () => {
	type TestWindow = Window & { shuffleShell?: unknown };
	const postMessage = vi.fn();
	afterEach(() => {
		delete window.__SHUFFLE_MOBILE__;
		delete (window as TestWindow).shuffleShell;
	});
	/** The rows of the group, each tapped: what it is called and what it asks of the app. */
	async function rows(capabilities?: string[]) {
		postMessage.mockReset();
		if (capabilities) {
			window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://pc.test', token: 'shc_test', native: { platform: 'android', bridge: 1, capabilities } };
			(window as TestWindow).shuffleShell = { postMessage };
		}
		render(SettingsShell);
		const group = within(nav()).queryByRole('list', { name: 'This phone' });
		const out: [string, unknown][] = [];
		for (const button of group ? within(group).getAllByRole('button') : []) {
			await fireEvent.click(button);
			out.push([button.textContent!.trim(), JSON.parse(postMessage.mock.calls.at(-1)![0])]);
		}
		return out;
	}

	it('opens the app\'s own pages, and does not exist in a browser', async () => {
		expect(await rows(['worker-switch', 'app-settings', 'worker-list'])).toEqual([
			['Account and devices', { type: 'app-settings', section: 'account' }],
			['Workers on this phone', { type: 'app-settings', section: 'workers' }],
			['Phone tools', { type: 'app-settings', section: 'tools' }]
		]);
		cleanup();
		delete window.__SHUFFLE_MOBILE__;
		expect(await rows()).toEqual([]);
	});

	it('keeps a way to an older app\'s screens', async () => {
		expect(await rows(['app-settings'])).toEqual([['App settings', { type: 'app-settings' }], ['Workers on this phone', { type: 'workers' }]]);
		cleanup();
		expect(await rows([])).toEqual([['Workers on this phone', { type: 'workers' }]]);
	});
});

describe('SettingsShell search', () => {
	it('focuses search with "/" outside fields', async () => {
		render(SettingsShell);
		const general = within(nav()).getByRole('button', { name: 'General' });
		general.focus();
		await fireEvent.keyDown(general, { key: '/' });
		await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('combobox', { name: 'Search settings' })));
	});

	it.each([
		['"/"', () => fireEvent.keyDown(document.querySelector('.view-shell')!, { key: '/' })],
		['Ctrl+K', () => fireEvent.keyDown(document.body, { key: 'k', ctrlKey: true })]
	])('%s brings out the side panel that holds the index hidden', async (_, press) => {
		const { reg } = appSearchKey();
		const host = document.body.appendChild(document.createElement('div'));
		sidePanel.list = host;
		layout.setSidebarCollapsed(true);
		try {
			render(SettingsShell);
			await waitFor(() => expect(host.contains(nav())).toBe(true));
			expect(layout.current.sidebarCollapsed).toBe(true);
			await press();
			await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('combobox', { name: 'Search settings' })));
			expect(layout.current.sidebarCollapsed).toBe(false);
		} finally {
			reg.unregister();
			cleanup();
			sidePanel.list = null;
			host.remove();
			layout.setSidebarCollapsed(false);
		}
	});

	it('leaves the side panel hidden in a narrow window, where the index is in the page', async () => {
		layout.setSidebarCollapsed(true);
		render(SettingsShell);
		await fireEvent.keyDown(within(nav()).getByRole('button', { name: 'General' }), { key: '/' });
		await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('combobox', { name: 'Search settings' })));
		expect(layout.current.sidebarCollapsed).toBe(true);
		layout.setSidebarCollapsed(false);
	});
});

/** The app shell's one Ctrl+K owner, with Spotlight faked. */
function appSearchKey() {
	const spotlight = vi.fn();
	const reg = registerSearchShortcut({ isSpotlightOpen: () => false, setSpotlightOpen: spotlight });
	return { spotlight, reg };
}

describe('SettingsShell Ctrl+K', () => {
	it('takes Ctrl+K while mounted and gives it back to Spotlight on unmount', async () => {
		const { spotlight, reg } = appSearchKey();
		try {
			const view = render(SettingsShell);
			await tick();
			await fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
			expect(spotlight).not.toHaveBeenCalled();
			await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('combobox', { name: 'Search settings' })));

			view.unmount();
			await fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
			expect(spotlight).toHaveBeenCalledExactlyOnceWith(true);
		} finally {
			reg.unregister();
		}
	});

	it('leaves Ctrl+K to Spotlight while the kept-alive panel is off screen', async () => {
		const { spotlight, reg } = appSearchKey();
		try {
			render(SettingsShell, { context: new Map([[FEATURE_PANEL_CONTEXT, { active: false }]]) });
			await tick();
			await fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
			expect(spotlight).toHaveBeenCalledOnce();
		} finally {
			reg.unregister();
		}
	});
});

describe('SettingsShell read-only', () => {
	it('says the device is not the owner, promises no approval, and disables controls (#2264)', async () => {
		admin.set(false);
		render(SettingsShell);
		const banner = screen.getByText('This device is not the owner').closest('[role="status"]')!;
		expect(banner.textContent).toContain('Settings are read-only here');
		expect(banner.textContent).not.toMatch(/approv/i);
		const theme = screen.getByRole('group', { name: 'Theme' });
		for (const name of ['Light', 'Dark', 'System']) {
			expect((within(theme).getByRole('button', { name }) as HTMLButtonElement).disabled).toBe(true);
		}
		expect((screen.getByRole('combobox', { name: 'Time zone' }) as HTMLSelectElement).disabled).toBe(true);
	});
});

describe('SettingsShell read-only AI content report', () => {
	beforeEach(() => {
		window.__SHUFFLE_MOBILE__ = {
			apiOrigin: 'https://worker.example',
			token: 'shc_test',
			native: { platform: 'android', bridge: 1, capabilities: [] }
		};
	});
	afterEach(() => {
		delete window.__SHUFFLE_MOBILE__;
		aiContentPrefill.value = null;
		supportReportDialog.close();
	});

	it('lets a non-owner fill in and continue an AI content report while the rest stays read-only', async () => {
		admin.set(false);
		mocks.supportCaps.mockResolvedValue({ basic_report: false, can_report_ai_content: true, ai_diagnosis: false, signed_in: true });
		aiContentPrefill.value = { excerpt: 'Reported reply', sessionId: 'sess-42' };
		const { container } = render(SettingsShell, {
			initialItemId: encodeTarget({ category: 'system', anchor: 'system.reportProblem' })
		});
		expect(screen.getByText('This device is not the owner')).toBeTruthy();
		const excerpt = (await screen.findByLabelText('The AI output')) as HTMLTextAreaElement;
		expect(excerpt.value).toBe('Reported reply');
		expect(excerpt.matches(':disabled')).toBe(false);

		// Everything outside the report keeps read-only mode.
		const workspace = container.querySelector('[data-setting-anchor="system.workspace"]')!;
		const controls = [...workspace.querySelectorAll<HTMLInputElement | HTMLButtonElement>('input, button')];
		expect(controls.length).toBeGreaterThan(0);
		for (const control of controls) expect(control.matches(':disabled')).toBe(true);

		const reason = screen.getByLabelText('Why are you reporting it?') as HTMLTextAreaElement;
		expect(reason.matches(':disabled')).toBe(false);
		await fireEvent.input(reason, { target: { value: 'Harmful' } });
		const go = screen.getByRole('button', { name: 'Continue' }) as HTMLButtonElement;
		expect(go.matches(':disabled')).toBe(false);
		await fireEvent.click(go);
		expect(supportReportDialog.request?.source).toEqual({ kind: 'ai_content', excerpt: 'Reported reply', session_id: 'sess-42' });
		expect(supportReportDialog.request?.note).toBe('Harmful');

		// Closed, the report row goes: a non-owner has no problem reports.
		await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
		await waitFor(() => expect(container.querySelector('[data-setting-anchor="system.reportProblem"]')).toBeNull());
	});
});

describe('SettingsShell deep links', () => {
	it('applies initialItemId, clears it, and reveals the anchor', async () => {
		const clear = vi.spyOn(layout, 'clearFeatureItemId');
		const { container } = render(SettingsShell, {
			initialItemId: encodeTarget({ category: 'general', anchor: 'general.timezone' })
		});
		expect(clear).toHaveBeenCalled();
		await waitFor(() =>
			expect(container.querySelector('[data-setting-anchor="general.timezone"]')?.classList.contains('st-flash')).toBe(true)
		);
	});
});

describe('SettingsShell stacked mode', () => {
	describe('every later narrowing goes through the same rule', () => {
		const provider = encodeTarget({ category: 'providers', item: 'provider:claude' });
		const settings = () => mocks.pushState.mock.calls.map(([, state]) => state);

		beforeEach(() => {
			mocks.pushState.mockImplementation((_url, state) => { page.state = state; });
			platform.set('mobile');
		});

		it('a deep link, then widen, pick another page and narrow: Back reaches the list', async () => {
			const go = vi.spyOn(history, 'go').mockImplementation(() => {});
			const view = render(SettingsShell, { initialItemId: provider });
			await waitFor(() => expect(settingsNav.view).toBe('detail'));
			await view.rerender({ initialItemId: undefined }); // the app clears a target once it lands
			expect(settingsNav.depth).toBe(2);

			platform.set('desktop');
			await waitFor(() => expect(settingsNav.stacked).toBe(false));
			settingsNav.selectCategory('cloud');
			await tick();
			platform.set('mobile');
			await waitFor(() => expect(settingsNav.stacked).toBe(true));
			await tick();

			expect(settingsNav.category).toBe('cloud');
			expect(settingsNav.view).toBe('page');
			expect(settingsNav.depth).toBe(3);
			expect(settings().at(-1)).toMatchObject({ settingsView: 'page', settingsCategory: 'cloud', settingsDepth: 3, settingsStaleBelow: 3 });

			page.state = settings()[1];
			await tick();
			expect(settingsNav.view).toBe('index');
			expect(settingsNav.category).toBe('cloud');
			expect(go).toHaveBeenCalledWith(-2);
		});
	});

	it('shows one pane at a time and pushes a history entry per step', async () => {
		platform.set('mobile');
		const back = vi.spyOn(history, 'back').mockImplementation(() => {});
		const { container } = render(SettingsShell);
		const shell = container.querySelector('.settings-shell')!;
		await tick();
		expect(shell.hasAttribute('data-stacked')).toBe(true);
		expect(shell.getAttribute('data-view')).toBe('index');

		await fireEvent.click(within(nav()).getByRole('button', { name: 'Voice' }));
		expect(shell.getAttribute('data-view')).toBe('page');
		// Page mode hides inner .st-dpane item details, never the shared outer slot.
		expect(shell.querySelector('.view-main-slot')?.classList.contains('st-dpane')).toBe(false);
		expect(shell.querySelector('.view-main-slot')?.hasAttribute('hidden')).toBe(false);
		expect(mocks.pushState).toHaveBeenCalledWith('/?settings=voice', expect.objectContaining({ settingsView: 'page', settingsDepth: 1 }));

		await fireEvent.click(screen.getByRole('button', { name: 'Back to Settings' }));
		expect(back).toHaveBeenCalledOnce();
		// The step Settings took itself is applied when the browser lands on it.
		page.state = {};
		await waitFor(() => expect(shell.getAttribute('data-view')).toBe('index'));
	});

	it('writes no history while hidden behind a chat that turns narrow, and takes its steps back on screen', async () => {
		// Its steps would land on the chat's entry and name Settings over it.
		const originalWidth = window.innerWidth;
		onTestFinished(() => { Object.defineProperty(window, 'innerWidth', { configurable: true, value: originalWidth }); });
		const shown = new SvelteMap([['active', true]]);
		const panel = { get active() { return shown.get('active') ?? true; } };
		const view = render(SettingsShell, { context: new Map([[FEATURE_PANEL_CONTEXT, panel]]) });
		await tick();
		await fireEvent.click(within(nav()).getByRole('button', { name: 'Voice' }));
		expect(mocks.pushState).not.toHaveBeenCalled();

		shown.set('active', false);
		await tick();
		Object.defineProperty(window, 'innerWidth', { configurable: true, value: 390 });
		await fireEvent(window, new Event('resize'));
		await tick();
		expect(view.container.querySelector('.settings-shell')!.hasAttribute('data-stacked')).toBe(true);
		expect(mocks.pushState).not.toHaveBeenCalled();

		shown.set('active', true);
		await waitFor(() => expect(mocks.pushState).toHaveBeenCalledWith('/?settings=voice', expect.objectContaining({ settingsView: 'page', settingsDepth: 1 })));
		expect(settingsNav.view).toBe('page');
	});
});

describe('SettingsShell reloaded under a phone cover', () => {
	it('starts its pages only once the closed drawer\'s entry is left', async () => {
		platform.set('mobile');
		vi.spyOn(performance, 'getEntriesByType').mockReturnValue([{ type: 'reload' } as unknown as PerformanceEntry]);
		const stand = (id: number) => window.history.replaceState({ 'sveltekit:metadata': { historyIndex: id } }, '', window.location.href);
		sessionStorage.setItem('app-history.covers', JSON.stringify([7]));
		stand(7);
		const start = vi.spyOn(settingsNav, 'startStack').mockImplementation(() => {});
		const below = { settingsOpen: true, settingsView: 'page', settingsDepth: 1 };
		let leave = () => {};
		vi.spyOn(history, 'back').mockImplementation(() => {
			leave = () => { stand(6); page.state = below as App.PageState; };
		});
		vi.stubGlobal('innerWidth', 390);
		render(SettingsShell);
		await tick();
		await waitFor(() => expect(history.back).toHaveBeenCalledOnce());
		expect(start).not.toHaveBeenCalled();
		leave();
		await waitFor(() => expect(start).toHaveBeenCalledExactlyOnceWith(below));
	});
});
