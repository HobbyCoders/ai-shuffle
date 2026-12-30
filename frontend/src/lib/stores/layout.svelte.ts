import { preferenceSync } from '$lib/services/preferences';
/**
 * Layout Store - Manages the sidebar + main panel layout state
 *
 * Migrated to Svelte 5 runes. Provides subscribe() shim for backward
 * compatibility with $storeName auto-subscription in .svelte files.
 */
import { browser } from '$app/env';
import { untrack } from 'svelte';
import { createSubscribers } from './store-utils';
import { addressedHere, returnVisit } from '$lib/navigation/app-history.svelte';

// ============================================
// Types
// ============================================

export type ViewType =
	| 'session'
	| 'board'
	| 'build'
	| 'settings'
	| 'profile'
	| 'project'
	| 'file-browser'
	| 'plugins'
	| 'mcp'
	| 'hooks'
	| 'automations'
	| 'notes'
	| 'prs'
	| 'stats'
	| 'docs'
	| 'terminal';

/** `board` is the retired Chats board: MainPanel renders the chat surface for it. */
/** Whether a full page (Settings, Notes…) is in the main card instead of a chat. */
export function viewOwnsPanel(type: ViewType | null | undefined): boolean {
	return !!type && type !== 'session' && type !== 'board';
}

/** What a page is called wherever the app names it. */
export const VIEW_TITLES: Partial<Record<ViewType, string>> = {
	settings: 'Settings',
	build: 'Agents',
	profile: 'Agents',
	project: 'Projects',
	'file-browser': 'Files',
	plugins: 'Plugins',
	mcp: 'MCP Servers',
	notes: 'Notes',
	automations: 'Automations',
	hooks: 'Hooks',
	prs: 'Pull requests',
	stats: 'Stats',
	docs: 'Docs',
	terminal: 'Terminal'
};

export interface ActiveView {
	type: ViewType;
	/** Session ID for the conversation panel, null for a new session */
	sessionId?: string | null;
	/**
	 * Deep-link target within a feature page (e.g. an agent id to open in its
	 * editor). One-shot: never persisted to localStorage and cleared after
	 * the target page consumes it, so a reload doesn't re-open the editor.
	 */
	itemId?: string | null;
}

interface LayoutState {
	sidebarCollapsed: boolean;
	activeView: ActiveView | null;
	/** Track if sidebar is in overlay mode (mobile/tablet) */
	sidebarOverlay: boolean;
	/** Sidebar width in pixels (user-resizable) */
	sidebarWidth: number;
}

// ============================================
// Constants
// ============================================

const STORAGE_KEY = 'ai-shuffle-layout';
// Below 280px the column is too narrow for a two-line row.
const DEFAULT_SIDEBAR_WIDTH = 384;
const MIN_SIDEBAR_WIDTH = 280;
const MAX_SIDEBAR_WIDTH = 440;
const clampSidebarWidth = (width: number) => Math.max(MIN_SIDEBAR_WIDTH, Math.min(MAX_SIDEBAR_WIDTH, width));
/** The default while an icon rail took 56px of it. It was saved with every
 *  collapse, so it says nothing about what the owner wants. */
const OLD_DEFAULT_WIDTH = 320;
const savedWidth = (width: number) => clampSidebarWidth(width === OLD_DEFAULT_WIDTH ? DEFAULT_SIDEBAR_WIDTH : width);

// ============================================
// Persistence
// ============================================

function loadPersistedState(): Partial<LayoutState> | null {
	if (!browser) return null;
	try {
		const raw = localStorage.getItem(STORAGE_KEY);
		if (!raw) return null;
		const parsed = JSON.parse(raw);
		// Pre-rename ViewType 'chat' meant this conversation panel, not SessionMode.
		if (parsed?.activeView?.type === 'chat') parsed.activeView.type = 'session';
		// The Assistant page was removed (#371 step 5): a layout saved on it
		// reopens as a new session.
		if (parsed?.activeView?.type === 'assistant') parsed.activeView = { type: 'session', sessionId: null };
		return parsed;
	} catch {
		return null;
	}
}

function persistState(state: LayoutState) {
	if (!browser) return;
	try {
		// Strip the one-shot deep-link itemId so a reload never re-opens an editor.
		const persistedView = state.activeView
			? (() => {
					const { itemId: _itemId, ...rest } = state.activeView;
					return rest;
				})()
			: null;
		localStorage.setItem(
			STORAGE_KEY,
			JSON.stringify({
				sidebarCollapsed: savedSidebarCollapsed,
				activeView: persistedView,
				sidebarWidth: state.sidebarWidth
			})
		);
	} catch {
		// Ignore storage errors
	}
}

// ============================================
// Reactive State
// ============================================

/**
 * Settings comes back from the saved layout only where the address agrees:
 * - A reload or Back/Forward onto an entry without `?settings=` is not
 *   Settings, whatever view the app last saved (another tab's, or Back pressed
 *   while a reload was starting).
 * - A link to a Settings page, or a reload of one this tab never addressed,
 *   opens from its address once boot has read it. A Settings restored from the
 *   layout first would build its saved phone stack onto the new document's
 *   history before the link is applied.
 * Without this, Settings shows (or writes history) for the length of the boot.
 * A plain load of the app, with no address, still reopens Settings.
 */
function settingsOffAddress(view: ActiveView | null | undefined): boolean {
	if (!browser || view?.type !== 'settings') return false;
	const linked = new URLSearchParams(location.search).has('settings');
	if (!returnVisit()) return linked;
	return !linked || !addressedHere();
}

const persisted = loadPersistedState();
// No view at all, not an empty chat: boot then restores this tab's chat as on
// any first load, where an empty chat would read as New Chat clicked.
if (persisted && settingsOffAddress(persisted.activeView)) persisted.activeView = null;

let _state = $state<LayoutState>({
	sidebarCollapsed: persisted?.sidebarCollapsed ?? false,
	activeView: persisted?.activeView ?? null,
	sidebarOverlay: false,
	sidebarWidth: savedWidth((browser && Number(localStorage.getItem('sidebar-width'))) || persisted?.sidebarWidth || DEFAULT_SIDEBAR_WIDTH)
});

// ============================================
// Subscribe shim (centralized via store-utils)
// ============================================

const { subscribe, notifySubscribers, createDerived } =
	createSubscribers<LayoutState>(
		() => _state,
		(v) => { _state = v; }
	);

function _notifyAndPersist() {
	persistState(_state);
 if (browser) localStorage.removeItem('sidebar-width');
	notifySubscribers();
}

let savedSidebarCollapsed = untrack(() => _state.sidebarCollapsed);
function _update(fn: (s: LayoutState) => LayoutState) {
 const before = untrack(() => _state);
 _state = fn(before);
 if (!_state.sidebarOverlay && !before.sidebarOverlay && _state.sidebarCollapsed !== before.sidebarCollapsed) savedSidebarCollapsed = _state.sidebarCollapsed;
 if ((!_state.sidebarOverlay && !before.sidebarOverlay && _state.sidebarCollapsed !== before.sidebarCollapsed) || _state.sidebarWidth !== before.sidebarWidth)
  preferenceSync.save('layout', { sidebarCollapsed: savedSidebarCollapsed, sidebarWidth: _state.sidebarWidth });
	_notifyAndPersist();
}

// ============================================
// Exported Store
// ============================================

export const layout = {
	get current() {
		return _state;
	},

	subscribe,

	/** Toggle sidebar collapsed state */
	toggleSidebar() {
		_update((s) => ({ ...s, sidebarCollapsed: !s.sidebarCollapsed }));
	},

	/** Set sidebar collapsed state */
	setSidebarCollapsed(collapsed: boolean) {
		_update((s) => ({ ...s, sidebarCollapsed: collapsed }));
	},

	/** Navigate to a chat session */
	openChat(sessionId: string | null) {
		_update((s) => ({
			...s,
			activeView: { type: 'session', sessionId }
		}));
	},

	/**
	 * Navigate to a feature page, optionally deep-linking to an item id.
	 * Plugins, MCP servers and hooks live in Settings: `plugins` (with an
	 * optional plugin id or `connection:<type>`), `mcp` (a server name) and
	 * `hooks` (a hook id) open the matching Settings page.
	 */
	openFeaturePage(type: Exclude<ViewType, 'session'>, itemId?: string | null) {
		const target = settingsTargetForView(type, itemId);
		if (target !== null) {
			type = 'settings';
			itemId = target;
		}
		_update((s) => ({
			...s,
			activeView: { type, sessionId: null, itemId: itemId ?? null }
		}));
	},

	/**
	 * Clear the one-shot deep-link itemId once a feature page has consumed it,
	 * so remounts (e.g. switching Build sub-tabs) don't re-open the editor.
	 */
	clearFeatureItemId() {
		_update((s) =>
			s.activeView?.itemId == null
				? s
				: { ...s, activeView: { ...s.activeView, itemId: null } }
		);
	},

	/** Set sidebar width (clamped to min/max) */
	setSidebarWidth(width: number) {
		const clamped = Math.max(MIN_SIDEBAR_WIDTH, Math.min(MAX_SIDEBAR_WIDTH, width));
		_update((s) => ({ ...s, sidebarWidth: clamped }));
	},

	/** Set overlay mode (for responsive behavior) */
	setSidebarOverlay(overlay: boolean) {
		_update((s) => ({ ...s, sidebarOverlay: overlay, sidebarCollapsed: overlay ? true : savedSidebarCollapsed }));
	},

	/** Get current state snapshot */
	getState(): LayoutState {
		return _state;
	},

	/** Reset to defaults */
	reset() {
		_state = {
			sidebarCollapsed: false,
			activeView: null,
			sidebarOverlay: false,
			sidebarWidth: DEFAULT_SIDEBAR_WIDTH
		};
		_notifyAndPersist();
	}
};

// ============================================
// Derived stores (via store-utils createDerived)
// ============================================

export const sidebarCollapsed = createDerived(() => _state.sidebarCollapsed);
export const activeView = createDerived(() => _state.activeView);
export const sidebarOverlay = createDerived(() => _state.sidebarOverlay);
preferenceSync.register('layout', {
 read: () => ({ sidebarCollapsed: savedSidebarCollapsed, sidebarWidth: _state.sidebarWidth }),
 apply(value) {
  const raw = (value ?? {}) as Partial<LayoutState>;
  savedSidebarCollapsed = typeof raw.sidebarCollapsed === 'boolean' ? raw.sidebarCollapsed : false;
  const sidebarWidth = typeof raw.sidebarWidth === 'number' && Number.isFinite(raw.sidebarWidth)
   ? savedWidth(raw.sidebarWidth) : DEFAULT_SIDEBAR_WIDTH;
  _state = { ..._state, sidebarWidth, sidebarCollapsed: _state.sidebarOverlay ? _state.sidebarCollapsed : savedSidebarCollapsed };
  _notifyAndPersist();
 }
});

/**
 * The encoded Settings target (see settings/navigation encodeTarget) for a
 * plugins deep link. Inlined here because navigation imports this store.
 */
export function pluginsSettingsTarget(itemId?: string | null): string {
	const params = new URLSearchParams({ category: 'plugins' });
	if (itemId) {
		const known =
			itemId.startsWith('connection:') ||
			itemId.startsWith('plugin:') ||
			itemId === 'explore' ||
			itemId === 'sources' ||
			itemId === 'projects';
		params.set('item', known ? itemId : `plugin:${itemId}`);
	}
	return params.toString();
}

/**
 * The encoded Settings target for a view type that now lives in Settings
 * (`plugins`, `mcp`, `hooks`), or null for any other view.
 */
export function settingsTargetForView(type: string | null | undefined, itemId?: string | null): string | null {
	if (type === 'plugins') return pluginsSettingsTarget(itemId);
	if (type !== 'mcp' && type !== 'hooks') return null;
	const params = new URLSearchParams({ category: type });
	if (itemId) params.set('item', itemId);
	return params.toString();
}
