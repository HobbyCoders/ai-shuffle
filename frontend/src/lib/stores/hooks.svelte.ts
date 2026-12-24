/**
 * Hooks Management Store
 *
 * Manages state for hooks:
 * - App-level hooks (project_id is null)
 * - Project-scoped hooks
 * - Plugin-contributed hooks (read-only)
 * - Hook enable/disable state
 * - Hook testing
 *
 * Migrated to Svelte 5 runes. Provides subscribe() shim for backward
 * compatibility with $storeName auto-subscription in .svelte files.
 */

import type { Hook, HookCreate, HookUpdate, HookTestResult, PluginHookInfo } from '$lib/api/client';
import * as api from '$lib/api/client';
import { LastAnswer, onAccountLeave } from '$lib/settings/last-answer.svelte';
import { createSubscribers, withLoading } from './store-utils';

// ============================================================================
// Types
// ============================================================================

interface HooksState {
	hooks: Hook[];
	pluginHooks: PluginHookInfo[];
	currentProjectId: string | null;
	loading: boolean;
	testing: Record<string, boolean>; // hook id -> testing state
	saving: Record<string, boolean>; // hook id -> saving state
	error: string | null;
}

// ============================================================================
// Initial State
// ============================================================================

const initialState: HooksState = {
	hooks: [],
	pluginHooks: [],
	currentProjectId: null,
	loading: false,
	testing: {},
	saving: {},
	error: null
};

// ============================================================================
// Reactive State
// ============================================================================

let _state = $state<HooksState>({ ...initialState });

/** Latest list load (app or project); an older (slower) response is discarded
 *  so a project the user already left cannot overwrite the current list. */
let _loadSeq = 0;

/** The lists Settings > Hooks opens with, by project ('' is app hooks only). */
type HookLists = Pick<HooksState, 'hooks' | 'pluginHooks'>;
const _last = new Map<string, LastAnswer<HookLists>>();
/** Which of them `_state` holds. */
let _shown: string | null = null;

function lastLists(key: string): LastAnswer<HookLists> {
	let last = _last.get(key);
	if (!last) _last.set(key, (last = new LastAnswer<HookLists>('hooks', key)));
	return last;
}

/** A hook was changed here: an app hook is in every project's list, so only the list on screen stays known. */
function hooksEdited(): void {
	for (const [key, last] of _last) {
		last.edited(key === _shown ? { hooks: _state.hooks, pluginHooks: _state.pluginHooks } : undefined);
	}
}

const errorText = (fallback: string) => (e: unknown) => api.getErrorMessage(e, fallback);

// ============================================================================
// Subscribe Shim (centralized via store-utils)
// ============================================================================

const { subscribe, update: _update, notifySubscribers: _notifySubscribers, createDerived } =
	createSubscribers<HooksState>(
		() => _state,
		(v) => { _state = v; }
	);

/**
 * Run the load numbered `seq` and apply its result only while it is still the
 * latest one (true when it was). Not withLoading: a superseded load writes nothing, neither its
 * lists nor its error nor the loading flag (the newer load still owns that).
 */
async function latestLoad(
	seq: number,
	key: string,
	load: () => Promise<HookLists>,
	fallback: string
): Promise<boolean> {
	_update((state) => ({ ...state, loading: true, error: null }));
	try {
		const lists = await lastLists(key).read(load);
		if (!lists || seq !== _loadSeq) return false;
		_shown = key;
		_update((state) => ({ ...state, ...lists, loading: false }));
		return true;
	} catch (e) {
		if (seq !== _loadSeq) return false;
		const error = api.getErrorMessage(e, fallback);
		_update((state) => ({ ...state, error, loading: false }));
		throw e;
	}
}

// ============================================================================
// Exported Store
// ============================================================================

export const hooks = {
	get current() {
		return _state;
	},

	subscribe,

	// ========================================================================
	// Project Hooks Operations
	// ========================================================================

	/** Put the last lists back while fresh ones load. False when there are none. */
	showLast(projectId: string | null): boolean {
		const key = projectId ?? '';
		const lists = lastLists(key).open();
		if (!lists) return false;
		_shown = key;
		_update((state) => ({ ...state, ...lists }));
		return true;
	},

	/**
	 * Load app-level hooks only (no project context)
	 */
	async loadAppHooks(): Promise<boolean> {
		return latestLoad(
			++_loadSeq,
			'',
			async () => {
				const [hooks, pluginHooks] = await Promise.all([api.getAppHooks(), api.getPluginHooks()]);
				return { hooks, pluginHooks };
			},
			'Failed to load app hooks'
		);
	},

	/**
	 * Create a new project-scoped hook
	 */
	async createHook(projectId: string, data: HookCreate): Promise<Hook> {
		return withLoading(_update, async () => {
			const hook = await api.createHook(projectId, data);
			_update((state) => ({ ...state, hooks: [hook, ...state.hooks] }));
			hooksEdited();
			return hook;
		}, errorText('Failed to create hook'));
	},

	/**
	 * Create a new app-level hook (no project)
	 */
	async createAppHook(data: HookCreate): Promise<Hook> {
		return withLoading(_update, async () => {
			const hook = await api.createAppHook(data);
			_update((state) => ({ ...state, hooks: [hook, ...state.hooks] }));
			hooksEdited();
			return hook;
		}, errorText('Failed to create app hook'));
	},

	/**
	 * Update a hook
	 */
	async updateHook(hookId: string, data: HookUpdate): Promise<Hook> {
		_update((state) => ({
			...state,
			saving: { ...state.saving, [hookId]: true },
			error: null
		}));

		try {
			const hook = await api.updateHook(hookId, data);
			_update((state) => ({
				...state,
				hooks: state.hooks.map((h) => (h.id === hookId ? hook : h)),
				saving: { ...state.saving, [hookId]: false }
			}));
			hooksEdited();
			return hook;
		} catch (e) {
			const error = api.getErrorMessage(e, 'Failed to update hook');
			_update((state) => ({
				...state,
				saving: { ...state.saving, [hookId]: false },
				error
			}));
			throw e;
		}
	},

	/**
	 * Delete a hook
	 */
	async deleteHook(hookId: string): Promise<void> {
		_update((state) => ({
			...state,
			saving: { ...state.saving, [hookId]: true },
			error: null
		}));

		try {
			await api.deleteHook(hookId);
			_update((state) => ({
				...state,
				hooks: state.hooks.filter((h) => h.id !== hookId),
				saving: { ...state.saving, [hookId]: false }
			}));
			hooksEdited();
		} catch (e) {
			const error = api.getErrorMessage(e, 'Failed to delete hook');
			_update((state) => ({
				...state,
				saving: { ...state.saving, [hookId]: false },
				error
			}));
			throw e;
		}
	},

	/**
	 * Test a hook with sample event data
	 */
	async testHook(hookId: string): Promise<HookTestResult> {
		_update((state) => ({
			...state,
			testing: { ...state.testing, [hookId]: true },
			error: null
		}));

		try {
			const result = await api.testHook(hookId);
			_update((state) => ({
				...state,
				testing: { ...state.testing, [hookId]: false }
			}));
			return result;
		} catch (e) {
			const error = api.getErrorMessage(e, 'Failed to test hook');
			_update((state) => ({
				...state,
				testing: { ...state.testing, [hookId]: false },
				error
			}));
			throw e;
		}
	},

	// ========================================================================
	// Plugin Hooks Operations
	// ========================================================================

	/**
	 * Load all hooks (project + app + plugin)
	 */
	async loadAll(projectId: string): Promise<boolean> {
		const seq = ++_loadSeq;
		_update((state) => ({ ...state, currentProjectId: projectId }));
		// Load project hooks (includes app hooks), global plugin hooks, and project plugin hooks
		return latestLoad(
			seq,
			projectId,
			async () => {
				const [hooks, globalPluginHooks, projectPluginHooks] = await Promise.all([
					api.getProjectHooks(projectId),
					api.getPluginHooks(),
					api.getProjectPluginHooks(projectId)
				]);
				// Combine global and project plugin hooks
				return { hooks, pluginHooks: [...globalPluginHooks, ...projectPluginHooks] };
			},
			'Failed to load hooks'
		);
	},

	// ========================================================================
	// Utility
	// ========================================================================

	/**
	 * Clear error state
	 */
	clearError(): void {
		_update((state) => ({ ...state, error: null }));
	},

	/**
	 * Reset store to initial state
	 */
	reset(): void {
		_loadSeq++;
		_state = { ...initialState };
		_notifySubscribers();
	},

};

onAccountLeave(() => hooks.reset());

// ============================================================================
// Derived Stores (via store-utils createDerived)
// ============================================================================

// All hooks (both app + project)
export const projectHooks = createDerived(() => _state.hooks);

// Plugin hooks
export const pluginHooks = createDerived(() => _state.pluginHooks);

// Loading state
export const hooksLoading = createDerived(() => _state.loading);

// Error state
export const hooksError = createDerived(() => _state.error);

// Testing state for hooks
export const hookTesting = createDerived(() => _state.testing);

// Saving state for hooks
export const hookSaving = createDerived(() => _state.saving);
