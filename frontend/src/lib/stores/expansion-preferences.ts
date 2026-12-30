/** Account-scoped expansion choices; popover visibility and usage data are not preferences. */
import { preferenceSync } from '$lib/services/preferences';
import { createPersistedStore, type PersistedSync } from './persisted';

const GROUPS_KEY = 'sidebar-collapsed-groups';

function booleanRecord(value: unknown): Record<string, boolean> {
	return value && typeof value === 'object' && !Array.isArray(value)
		? Object.fromEntries(Object.entries(value).filter(([, open]) => typeof open === 'boolean')) : {};
}

export function createExpansionPreferences(sync: PersistedSync, storage?: Storage) {
	const groups = createPersistedStore<Record<string, boolean>>({
		key: 'sidebar_collapsed_groups', initial: {}, normalize: booleanRecord, storageKey: GROUPS_KEY
	}, sync, storage);
	const hiddenProviders = createPersistedStore<Record<string, boolean>>({
		key: 'context_usage_hidden_providers', initial: {}, normalize: booleanRecord
	}, sync, storage);
	// The running-tasks list under the chat: one choice for the whole account, not per chat,
	// so switching chats or a task starting or ending never opens a list the owner collapsed.
	const runningTasks = createPersistedStore<boolean>({
		key: 'running_tasks_open', ui: true, initial: true,
		normalize: value => typeof value === 'boolean' ? value : undefined
	}, sync, storage);
	return { groups, hiddenProviders, runningTasks };
}

let storage: Storage | undefined;
try { storage = globalThis.localStorage; } catch { /* SSR or blocked storage. */ }
export const {
	groups: sidebarGroups,
	hiddenProviders: hiddenUsageProviders,
	runningTasks: runningTasksOpen
} = createExpansionPreferences(preferenceSync, storage);
