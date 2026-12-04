import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';

const nav = vi.hoisted(() => ({ pushState: vi.fn(), replaceState: vi.fn() }));
vi.mock('$app/navigation', () => ({ pushState: nav.pushState, replaceState: nav.replaceState, goto: vi.fn() }));

import { layout } from '$lib/stores/layout.svelte';
import {
	LEGACY_TAB_MAP,
	SettingsNavigation,
	decodeTarget,
	encodeTarget,
	openSettings,
	redirectTarget,
	settingsAddressTarget,
	settingsNav,
	type SettingsHistoryState
} from './navigation.svelte';
import { openSettingsTab } from '$lib/api/account';
import { addressFor, appHistory, resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';

/** Every history step asked for so far has been written. */
const settled = () => appHistory.settled();
/** Back steps the browser was asked for: one step is `history.back()`, more are `history.go(-n)`. */
function traversals() {
	const go = vi.spyOn(history, 'go').mockImplementation(() => {});
	const back = vi.spyOn(history, 'back').mockImplementation(() => {});
	return () => [...back.mock.calls.map(() => -1), ...go.mock.calls.map(([delta]) => delta)];
}

beforeEach(() => {
	resetAppHistoryForTests();
	nav.pushState.mockReset();
	nav.replaceState.mockReset();
	settingsNav.reset();
	settingsNav.mounted = 0;
	sessionStorage.clear();
	layout.openChat(null);
});
afterEach(() => vi.restoreAllMocks());

describe('settings targets', () => {
	it('round-trips through encodeTarget/decodeTarget', () => {
		const target = { category: 'providers' as const, item: 'c-sub', tab: 'Policy', anchor: 'providers.loopGuard', open: 'x' };
		expect(decodeTarget(encodeTarget(target))).toEqual(target);
		expect(encodeTarget({ category: 'logs' })).toBe('category=logs');
	});

	it('accepts bare category ids and legacy tab names, and rejects junk', () => {
		expect(decodeTarget('voice')).toEqual({ category: 'voice' });
		expect(decodeTarget('license')).toEqual({ category: 'cloud' });
		expect(decodeTarget('cloud')).toEqual({ category: 'cloud' });
		expect(decodeTarget('not-a-tab')).toBeNull();
		expect(decodeTarget('category=nope')).toBeNull();
		expect(decodeTarget('')).toBeNull();
		expect(decodeTarget(null)).toBeNull();
	});

	it('maps every old tab to its new home', () => {
		expect(LEGACY_TAB_MAP).toEqual({
			account: { category: 'general' },
			chat: { category: 'general' },
			voice: { category: 'voice' },
			providers: { category: 'providers' },
			license: { category: 'cloud' },
			cloud: { category: 'cloud' },
			api: { category: 'integrations' },
			plugins: { category: 'plugins' },
			system: { category: 'security' },
			logs: { category: 'logs' }
		});
	});

	it('sends old License anchors to the Cloud page', () => {
		expect(decodeTarget('category=system&anchor=system.license')).toEqual({ category: 'cloud', anchor: 'cloud.account' });
		expect(decodeTarget('category=system&anchor=system.licenseKey&open=system.licenseKey')).toEqual({
			category: 'cloud',
			anchor: 'cloud.account',
			open: 'cloud.account'
		});
		// The Plan key and Deactivate rows are gone: the plan follows the signed-in account.
		expect(redirectTarget({ category: 'cloud', anchor: 'cloud.key' })).toEqual({ category: 'cloud', anchor: 'cloud.account' });
		expect(redirectTarget({ category: 'system', anchor: 'system.seats' })).toEqual({ category: 'cloud', anchor: 'cloud.remoteWorkers' });
		expect(redirectTarget({ category: 'system', anchor: 'system.checkUpdates' })).toEqual({ category: 'system', anchor: 'system.checkUpdates' });
	});

	it('moves an in-app go() to an old anchor onto Cloud', () => {
		const nav = new SettingsNavigation(false);
		nav.go({ category: 'system', anchor: 'system.deactivate' });
		expect(nav.category).toBe('cloud');
		expect(nav.pendingAnchor).toBe('cloud.account');
	});

	it('sends the reorganized rows to their new pages', () => {
		// Chat instructions left Security; its opened editor still opens.
		expect(decodeTarget('category=security&anchor=security.secInstr&open=security.secInstr')).toEqual({
			category: 'agents',
			anchor: 'agents.instructions',
			open: 'agents.instructions'
		});
		// Memory health left a System row for an item in the Memory list.
		expect(decodeTarget('category=system&anchor=system.memoryHealth')).toEqual({
			category: 'memory',
			item: 'health',
			anchor: 'memory.health'
		});
		// The computer-use rows never moved.
		expect(redirectTarget({ category: 'security', anchor: 'security.computerUse' })).toEqual({
			category: 'security',
			anchor: 'security.computerUse'
		});
		const nav = new SettingsNavigation(false);
		nav.go({ category: 'system', anchor: 'system.memoryHealth' });
		expect(nav.category).toBe('memory');
		expect(nav.selectedItem('memory')).toBe('health');
		expect(nav.pendingAnchor).toBe('memory.health');
	});
});

describe('settings addresses', () => {
	afterEach(() => window.history.replaceState(null, '', '/'));

	it('reads the page an address names, and old or unknown names', () => {
		expect(settingsAddressTarget('')).toBeNull();
		expect(settingsAddressTarget('?session=abc')).toBeNull();
		expect(settingsAddressTarget('?settings=providers')).toEqual({ category: 'providers' });
		expect(settingsAddressTarget('?settings=providers&item=provider%3Aclaude')).toEqual({ category: 'providers', item: 'provider:claude' });
		expect(settingsAddressTarget('?settings=license')).toEqual({ category: 'cloud' });
		// Settings opens where it would anyway.
		expect(settingsAddressTarget('?settings=')).toBe('index');
		expect(settingsAddressTarget('?settings=not-a-page')).toBe('index');
		expect(settingsAddressTarget('?settings=category%3Dlogs')).toBe('index');
	});

	it('names the page on screen side by side, and the open item', () => {
		settingsNav.selectCategory('providers');
		expect(addressFor({ settingsOpen: true })).toBe('/?settings=providers');
		settingsNav.selectItem('provider:claude');
		expect(addressFor({ settingsOpen: true })).toBe('/?settings=providers&item=provider%3Aclaude');
		settingsNav.selectCategory('general');
		expect(addressFor({ settingsOpen: true })).toBe('/?settings=general');
	});

	it('keeps the open item in the address when the reader comes back to its page side by side', () => {
		// The item stays open beside its list, so a copied link must open it too.
		settingsNav.selectItem('provider:claude', 'providers');
		settingsNav.selectCategory('general');
		settingsNav.selectCategory('providers');
		expect(settingsNav.selectedItem('providers')).toBe('provider:claude');
		expect(addressFor({ settingsOpen: true })).toBe('/?settings=providers&item=provider%3Aclaude');
	});

	it('names the page on screen side by side, whatever a phone page left on the entry', () => {
		// Widened from a phone detail: the entry still holds that detail's position.
		const phoneDetail = { settingsOpen: true, settingsView: 'detail', settingsDepth: 2, settingsCategory: 'devices', settingsItem: 'w-1' };
		settingsNav.selectCategory('general');
		expect(addressFor(phoneDetail)).toBe('/?settings=general');
		settingsNav.selectItem('hk1', 'hooks');
		expect(addressFor(phoneDetail)).toBe('/?settings=hooks&item=hk1');
	});

	it('names each phone step by its own entry, the index included', () => {
		settingsNav.selectCategory('providers');
		settingsNav.stacked = true;
		expect(addressFor({ settingsOpen: true })).toBe('/?settings=');
		expect(addressFor({ settingsOpen: true, settingsView: 'page', settingsDepth: 1, settingsCategory: 'devices' })).toBe('/?settings=devices');
		expect(addressFor({ settingsOpen: true, settingsView: 'detail', settingsDepth: 2, settingsCategory: 'devices', settingsItem: 'w-1' }))
			.toBe('/?settings=devices&item=w-1');
	});

	it('names the phone index for a reload at phone width before the shell has measured', () => {
		// Settings loads after the app, so the reloaded entry gets its address first.
		const originalWidth = window.innerWidth;
		onTestFinished(() => { Object.defineProperty(window, 'innerWidth', { configurable: true, value: originalWidth }); });
		settingsNav.selectCategory('security');
		expect(settingsNav.stacked).toBe(false);
		expect(addressFor({ settingsOpen: true })).toBe('/?settings=security');
		Object.defineProperty(window, 'innerWidth', { configurable: true, value: 390 });
		expect(addressFor({ settingsOpen: true })).toBe('/?settings=');
	});

	it('takes the address off every entry outside Settings, keeping the rest of the address', () => {
		window.history.replaceState(null, '', '/?keep=1&settings=providers&item=x');
		expect(addressFor({ chatSession: 'a' })).toBe('/?keep=1');
		expect(addressFor({})).toBe('/?keep=1');
	});
});

describe('openSettings', () => {
	it('opens the Settings page with the target encoded when Settings is not on screen', () => {
		const open = vi.spyOn(layout, 'openFeaturePage');
		openSettings({ category: 'devices', item: 'req-1' });
		expect(open).toHaveBeenCalledExactlyOnceWith('settings', 'category=devices&item=req-1');
	});

	it('leaves a retained off-screen shell target for the shell to apply after outgoing history retires', () => {
		settingsNav.mounted = 1;
		settingsNav.stacked = true;
		settingsNav.resetStack();
		layout.openFeaturePage('automations');
		openSettings({ category: 'providers', item: 'provider:claude', anchor: 'providers.claudeAccounts' });
		expect(layout.current.activeView).toEqual({
			type: 'settings',
			sessionId: null,
			itemId: 'category=providers&item=provider%3Aclaude&anchor=providers.claudeAccounts'
		});
		expect(nav.pushState).not.toHaveBeenCalled();
		expect(settingsNav.view).toBe('index');
	});

	it('moves in place when Settings is mounted and on screen', () => {
		layout.openFeaturePage('settings');
		settingsNav.mounted = 1;
		const open = vi.spyOn(layout, 'openFeaturePage');
		openSettings({ category: 'logs' });
		expect(open).not.toHaveBeenCalled();
		expect(settingsNav.category).toBe('logs');
	});

	// Moved from SettingsCard.account.test.ts: the remote-access refusal in
	// AccountPanel calls openSettingsTab('license').
	it('keeps openSettingsTab working for old tab names and ignores unknown ones', () => {
		const open = vi.spyOn(layout, 'openFeaturePage');
		openSettingsTab('not-a-tab');
		expect(open).not.toHaveBeenCalled();
		openSettingsTab('license');
		expect(open).toHaveBeenCalledExactlyOnceWith('settings', 'category=cloud');
	});
});

describe('settings navigation state', () => {
	it('selects categories, items and tabs', () => {
		settingsNav.selectCategory('providers');
		settingsNav.selectItem('o-key');
		expect(settingsNav.selectedItem('providers')).toBe('o-key');
		expect(settingsNav.tabOf('providers', 'o-key', ['Overview', 'Models'])).toBe('Overview');
		settingsNav.setTab('providers', 'o-key', 'Models');
		expect(settingsNav.tabOf('providers', 'o-key', ['Overview', 'Models'])).toBe('Models');
		// A stored tab the item no longer offers falls back to the first.
		expect(settingsNav.tabOf('providers', 'o-key', ['Overview'])).toBe('Overview');
	});

	it('go() lands on the item, tab, anchor and expansion', () => {
		settingsNav.go({ category: 'agents', anchor: 'agents.instructions', open: 'agents.instructions' });
		expect(settingsNav.category).toBe('agents');
		expect(settingsNav.pendingAnchor).toBe('agents.instructions');
		expect(settingsNav.consumeOpen('other')).toBe(false);
		expect(settingsNav.consumeOpen('agents.instructions')).toBe(true);
		expect(settingsNav.pendingOpen).toBeNull();

		settingsNav.go({ category: 'providers', item: 'c-sub', tab: 'Policy' });
		expect(settingsNav.selectedItem('providers')).toBe('c-sub');
		expect(settingsNav.tabOf('providers', 'c-sub', ['Overview', 'Policy'])).toBe('Policy');
		expect(settingsNav.pendingItem).toBe('c-sub');
		expect(settingsNav.view).toBe('detail');
	});

	it('remembers the last place for the session', () => {
		settingsNav.selectCategory('logs');
		settingsNav.selectItem('l2');
		settingsNav.setTab('logs', 'l2', 'Raw');
		const restored = new SettingsNavigation();
		expect(restored.category).toBe('logs');
		expect(restored.selectedItem('logs')).toBe('l2');
		expect(restored.tabs['logs:l2']).toBe('Raw');
	});

	it('survives malformed session storage', () => {
		sessionStorage.setItem('settings.nav', '{oops');
		expect(new SettingsNavigation().category).toBe('general');
	});
});

describe('keeping the reader\'s place in one pane (#1043)', () => {
	it('keeps a chosen page when the shell becomes one pane, with Back to the index', () => {
		settingsNav.selectCategory('security');
		settingsNav.stacked = true;
		settingsNav.startStack();
		expect(settingsNav.view).toBe('page');
		expect(settingsNav.category).toBe('security');
		expect(settingsNav.depth).toBe(1);
		settingsNav.followHistory({});
		expect(settingsNav.view).toBe('index');
	});

	it('builds both Back steps for a chosen detail', () => {
		settingsNav.selectItem('thing', 'providers');
		settingsNav.stacked = true;
		settingsNav.startStack();
		expect(settingsNav.view).toBe('detail');
		expect(settingsNav.depth).toBe(2);
	});

	it('starts at the index when no page was chosen', () => {
		settingsNav.stacked = true;
		settingsNav.startStack();
		expect(settingsNav.view).toBe('index');
		expect(settingsNav.depth).toBe(0);
	});

	it('restores a chosen page after a reload without a second Back step', () => {
		settingsNav.selectCategory('security');
		const reloaded = new SettingsNavigation();
		reloaded.stacked = true;
		reloaded.startStack({ settingsView: 'page', settingsDepth: 1, settingsCategory: 'security' });
		expect(reloaded.view).toBe('page');
		expect(reloaded.category).toBe('security');
		expect(reloaded.depth).toBe(1);
	});

	describe('a resize never brings back an old page', () => {
		const security = { settingsView: 'page', settingsDepth: 1, settingsCategory: 'security' } as const;

		it('keeps the page chosen while wide, above the old entry, with Back to the index', async () => {
			const steps = traversals();
			settingsNav.selectCategory('cloud');
			settingsNav.stacked = true;
			settingsNav.startStack(security);
			await settled();
			expect(settingsNav.view).toBe('page');
			expect(settingsNav.category).toBe('cloud');
			expect(settingsNav.depth).toBe(2);
			expect(nav.pushState).toHaveBeenCalledWith('/?settings=cloud', expect.objectContaining({ settingsView: 'page', settingsDepth: 2, settingsCategory: 'cloud', settingsStaleBelow: 2 }));
			expect(nav.replaceState).not.toHaveBeenCalled();
			settingsNav.followHistory(security);
			expect(settingsNav.view).toBe('index');
			expect(steps()).toEqual([-1]);
		});

		it('keeps the entry when the reader is still on its page', () => {
			settingsNav.selectCategory('security');
			settingsNav.stacked = true;
			settingsNav.startStack(security);
			expect(settingsNav.category).toBe('security');
			expect(settingsNav.depth).toBe(1);
			expect(nav.replaceState).not.toHaveBeenCalled();
			expect(nav.pushState).not.toHaveBeenCalled();
		});

		it('keeps the current page over a reload entry the wide layout has moved on from', () => {
			settingsNav.selectCategory('cloud');
			const reloaded = new SettingsNavigation();
			reloaded.stacked = true;
			reloaded.startStack(security);
			expect(reloaded.category).toBe('cloud');
			expect(reloaded.view).toBe('page');
		});

		it('builds a page step under a detail chosen while wide', async () => {
			settingsNav.selectItem('anthropic', 'providers');
			settingsNav.stacked = true;
			settingsNav.startStack(security);
			await settled();
			expect(settingsNav.view).toBe('detail');
			expect(nav.replaceState).not.toHaveBeenCalled();
			expect(nav.pushState).toHaveBeenCalledWith('/?settings=providers', expect.objectContaining({ settingsView: 'page', settingsCategory: 'providers', settingsDepth: 2 }));
			expect(nav.pushState).toHaveBeenCalledWith('/?settings=providers&item=anthropic', expect.objectContaining({ settingsView: 'detail', settingsItem: 'anthropic', settingsDepth: 3 }));
			settingsNav.followHistory({ settingsView: 'page', settingsDepth: 2, settingsCategory: 'providers', settingsStaleBelow: 2 });
			expect(settingsNav.view).toBe('page');
			expect(settingsNav.category).toBe('providers');
		});

		it('skips the leftover entries under a deep stack on the way back to the index', async () => {
			const steps = traversals();
			settingsNav.selectCategory('cloud');
			settingsNav.stacked = true;
			const old = { settingsView: 'detail', settingsDepth: 2, settingsCategory: 'providers', settingsItem: 'old' } as const;
			settingsNav.startStack(old);
			await settled();
			expect(settingsNav.depth).toBe(3);
			settingsNav.followHistory(old);
			expect(settingsNav.view).toBe('index');
			expect(settingsNav.category).toBe('cloud');
			expect(steps()).toEqual([-2]);
			settingsNav.followHistory({});
			expect(settingsNav.view).toBe('index');
			expect(settingsNav.depth).toBe(0);
		});

		it('a deep link lands above a leftover entry, and Back skips that entry', async () => {
			const steps = traversals();
			settingsNav.stacked = true;
			settingsNav.resetStack('index', security);
			settingsNav.go({ category: 'cloud' });
			await settled();
			expect(settingsNav.view).toBe('page');
			expect(settingsNav.depth).toBe(2);
			settingsNav.followHistory(security);
			expect(settingsNav.view).toBe('index');
			expect(settingsNav.category).toBe('cloud');
			expect(steps()).toEqual([-1]);
		});

		it('a reload keeps skipping the entries left under its stack', async () => {
			const steps = traversals();
			settingsNav.selectCategory('cloud');
			const top = { settingsView: 'page', settingsDepth: 2, settingsCategory: 'cloud', settingsStaleBelow: 2 } as const;
			const reloaded = new SettingsNavigation();
			reloaded.stacked = true;
			reloaded.startStack(top);
			await settled();
			expect(reloaded.depth).toBe(2);
			reloaded.followHistory({ settingsView: 'page', settingsDepth: 1, settingsCategory: 'providers' });
			expect(reloaded.view).toBe('index');
			expect(steps()).toEqual([-1]);
		});
	});

	it('does not reopen a page after the reader went back to the index, or left Settings', () => {
		settingsNav.selectCategory('security');
		settingsNav.stacked = true;
		settingsNav.startStack();
		settingsNav.followHistory({});
		expect(new SettingsNavigation().view).toBe('page');
		const backed = new SettingsNavigation();
		backed.stacked = true;
		backed.startStack();
		expect(backed.view).toBe('index');

		settingsNav.selectCategory('security');
		settingsNav.forgetPlace();
		const reopened = new SettingsNavigation();
		reopened.stacked = true;
		reopened.startStack();
		expect(reopened.view).toBe('index');
	});
});

describe('stacked (phone) history', () => {
	beforeEach(() => {
		settingsNav.stacked = true;
		settingsNav.resetStack('index');
	});

	it('pushes one history entry per step deeper', async () => {
		settingsNav.selectCategory('devices');
		await settled();
		expect(nav.pushState).toHaveBeenLastCalledWith('/?settings=devices', {
			settingsView: 'page',
			settingsDepth: 1,
			settingsCategory: 'devices',
			settingsOpen: true
		});
		settingsNav.selectItem('w-1');
		await settled();
		expect(nav.pushState).toHaveBeenLastCalledWith('/?settings=devices&item=w-1', {
			settingsView: 'detail',
			settingsDepth: 2,
			settingsCategory: 'devices',
			settingsItem: 'w-1',
			// Opened from its list, the entry just below.
			settingsOverList: true,
			settingsOpen: true
		});
		expect(settingsNav.view).toBe('detail');
		expect(settingsNav.depth).toBe(2);
	});

	it('pushes page then detail when a deep link lands on an item from the index', async () => {
		settingsNav.go({ category: 'integrations', item: 'github' });
		await settled();
		expect(nav.pushState).toHaveBeenCalledTimes(2);
		expect(nav.pushState.mock.calls.map(([, s]) => s.settingsView)).toEqual(['page', 'detail']);
	});

	it('Back pops through history, and followHistory restores the step', async () => {
		const back = vi.spyOn(history, 'back').mockImplementation(() => {});
		settingsNav.selectCategory('devices');
		settingsNav.selectItem('w-1');
		await settled();
		settingsNav.back();
		expect(back).toHaveBeenCalledOnce();
		settingsNav.followHistory({ settingsView: 'page', settingsDepth: 1, settingsCategory: 'devices' });
		expect(settingsNav.view).toBe('page');
		expect(settingsNav.depth).toBe(1);
		settingsNav.followHistory({});
		expect(settingsNav.view).toBe('index');
		expect(settingsNav.depth).toBe(0);
	});

	it('shows a saved draft in the step the draft had, so Back returns to the list', async () => {
		settingsNav.selectCategory('vault');
		settingsNav.selectItem('__draft__');
		await settled();
		nav.pushState.mockClear();
		settingsNav.replaceItem('saved-1');
		await settled();
		expect(nav.pushState).not.toHaveBeenCalled();
		expect(nav.replaceState).toHaveBeenLastCalledWith('/?settings=vault&item=saved-1', {
			settingsView: 'detail',
			settingsDepth: 2,
			settingsCategory: 'vault',
			settingsItem: 'saved-1',
			settingsOverList: true,
			settingsOpen: true
		});
		expect(settingsNav.selectedItem('vault')).toBe('saved-1');
		expect(settingsNav.view).toBe('detail');
		expect(settingsNav.depth).toBe(2);
	});

	it('selects the saved item as usual where there is no step to rewrite', () => {
		settingsNav.stacked = false;
		settingsNav.selectCategory('vault');
		settingsNav.replaceItem('saved-1');
		expect(nav.replaceState).not.toHaveBeenCalled();
		expect(nav.pushState).not.toHaveBeenCalled();
		expect(settingsNav.selectedItem('vault')).toBe('saved-1');
		expect(settingsNav.view).toBe('detail');
	});

	it('closing a detail opened from its list (a delete) goes back to the list’s own entry', async () => {
		settingsNav.selectCategory('hooks');
		settingsNav.selectItem('hk1');
		await settled();
		const steps = traversals();
		nav.replaceState.mockClear();
		settingsNav.clearSelection('hooks');
		await vi.waitFor(() => expect(steps()).toEqual([-1]));
		expect(settingsNav.view).toBe('page');
		expect(settingsNav.selectedItem('hooks')).toBeNull();
		// The detail's entry, the one Forward returns to, became the list
		// before Back left it, so Forward cannot reopen the deleted item.
		const listed: SettingsHistoryState & { settingsOpen: boolean } = {
			settingsView: 'page',
			settingsDepth: 2,
			settingsCategory: 'hooks',
			settingsOpen: true
		};
		expect(nav.replaceState).toHaveBeenCalledExactlyOnceWith('/?settings=hooks', listed);
		expect(nav.replaceState.mock.invocationCallOrder[0])
			.toBeLessThan(vi.mocked(history.back).mock.invocationCallOrder[0]);
		settingsNav.followHistory(listed);
		expect(settingsNav.view).toBe('page');
		expect(settingsNav.address(listed)).toEqual({ settings: 'hooks' });
	});

	it('closing a detail reached from another page turns its entry into the list, so the address never names the gone item', async () => {
		const steps = traversals();
		settingsNav.selectCategory('devices');
		settingsNav.go({ category: 'hooks', item: 'hk1' });
		await settled();
		settingsNav.clearSelection('hooks');
		await settled();
		expect(steps()).toEqual([]);
		expect(nav.replaceState).toHaveBeenLastCalledWith('/?settings=hooks', {
			settingsView: 'page',
			settingsDepth: 2,
			settingsCategory: 'hooks',
			settingsOpen: true
		});
		expect(settingsNav.view).toBe('page');
		expect(settingsNav.depth).toBe(2);
	});

	it('a reload keeps knowing a detail was opened from its list', async () => {
		settingsNav.selectCategory('hooks');
		settingsNav.selectItem('hk1');
		await settled();
		const [, written] = nav.pushState.mock.lastCall!;
		settingsNav.followHistory(written);
		const steps = traversals();
		settingsNav.clearSelection('hooks');
		await vi.waitFor(() => expect(steps()).toEqual([-1]));
	});

	it('steps back without history when nothing was pushed', () => {
		const back = vi.spyOn(history, 'back');
		settingsNav.view = 'detail';
		settingsNav.back();
		expect(back).not.toHaveBeenCalled();
		expect(settingsNav.view).toBe('page');
	});

	it('does not push on wide layouts', () => {
		settingsNav.stacked = false;
		settingsNav.selectCategory('logs');
		settingsNav.selectItem('l1');
		expect(nav.pushState).not.toHaveBeenCalled();
	});

	// #1895: an MCP server, hook or API user added from its draft form.
	it('shows a saved draft in the step the draft had, so Back returns to the list (#1895)', async () => {
		settingsNav.selectCategory('mcp');
		settingsNav.selectItem('__draft__');
		await settled();
		nav.pushState.mockClear();
		settingsNav.replaceItem('github', 'mcp');
		await settled();
		expect(nav.pushState).not.toHaveBeenCalled();
		expect(nav.replaceState).toHaveBeenLastCalledWith('/?settings=mcp&item=github', {
			settingsView: 'detail',
			settingsDepth: 2,
			settingsCategory: 'mcp',
			settingsItem: 'github',
			settingsOverList: true,
			settingsOpen: true
		});
		expect(settingsNav.selectedItem('mcp')).toBe('github');
		expect(settingsNav.view).toBe('detail');
		expect(settingsNav.depth).toBe(2);
	});

	it('selects a saved draft as usual where there is no step to rewrite (#1895)', () => {
		settingsNav.stacked = false;
		settingsNav.selectCategory('hooks');
		settingsNav.replaceItem('hk1');
		expect(nav.replaceState).not.toHaveBeenCalled();
		expect(nav.pushState).not.toHaveBeenCalled();
		expect(settingsNav.selectedItem('hooks')).toBe('hk1');
		expect(settingsNav.view).toBe('detail');
	});
});
