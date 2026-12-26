/**
 * Tests for sidebar-prefs — the customizable Workspace nav's persistence.
 *
 * The store reads localStorage once at module scope, so anything about LOADING
 * seeds storage and re-imports fresh (vi.resetModules). Anything about editing
 * can reuse one import and reset between cases.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
	DEFAULT_WORKSPACE_SHOWN,
	WORKSPACE_ITEM_IDS,
	WORKSPACE_PREFS_KEY,
	WORKSPACE_PREFS_VERSION,
	normalizeWorkspacePrefs,
	orderedWorkspaceItems,
	phoneWorkspacePrefs,
	sidebarWorkspace,
	splitWorkspaceItems,
	type WorkspaceItemId
} from './sidebar-prefs.svelte';
import { platform } from './platform.svelte';

const ALL: { id: WorkspaceItemId }[] = WORKSPACE_ITEM_IDS.map((id) => ({ id }));
/** What a non-admin is allowed to see (Automations, Terminal and Settings are gated out). */
const NON_ADMIN = ALL.filter((i) => i.id !== 'automations' && i.id !== 'terminal' && i.id !== 'settings');

function stored(): { version: number; order: string[]; shown: string[] } {
	return JSON.parse(localStorage.getItem(WORKSPACE_PREFS_KEY) ?? '{}');
}

beforeEach(() => {
	localStorage.clear();
	sidebarWorkspace.reset();
});

describe('sidebar-prefs defaults', () => {
	it('never surfaces a destination the caller did not offer (admin gating)', () => {
		// Gating happens above the store: a non-admin simply passes fewer items,
		// so no stored preference can put Settings on their panel.
		const { shown, hidden } = splitWorkspaceItems(NON_ADMIN, sidebarWorkspace.current);
		const labels = [...shown, ...hidden].map((i) => i.id);
		expect(labels).not.toContain('automations');
		expect(labels).not.toContain('settings');
		expect(labels).not.toContain('terminal');
		// Customize lists the same set, in nav order rather than shown-then-hidden.
		expect(orderedWorkspaceItems(NON_ADMIN).map((i) => i.id)).toEqual([
			'file-browser',
			'notes',
			'build',
			'project',
			'prs',
			'stats',
			'docs',
		]);
	});

	it('keeps an admin-only id in the stored order while the role lapses', () => {
		sidebarWorkspace.setShown('settings', true);
		// The panel a non-admin sees drops it…
		expect(splitWorkspaceItems(NON_ADMIN).shown.map((i) => i.id)).not.toContain('settings');
		// …but the preference is untouched, so it comes back with the role.
		expect(splitWorkspaceItems(ALL).shown.map((i) => i.id)).toContain('settings');
	});
});

describe('sidebar-prefs editing', () => {
	it('hides a shown row and shows a hidden one, keeping list order', () => {
		sidebarWorkspace.toggle('build');
		expect(sidebarWorkspace.current.shown).toEqual(['file-browser', 'notes', 'project', 'prs']);

		sidebarWorkspace.toggle('automations');
		// Restored in ORDER position, not appended.
		expect(sidebarWorkspace.current.shown).toEqual(['file-browser', 'notes', 'automations', 'project', 'prs']);
	});

	it('shows a hidden row at its dragged position, not its default one', () => {
		// Drag hidden Docs to the top, as Customize does through arrange().
		sidebarWorkspace.arrange(['docs', ...sidebarWorkspace.current.order.filter((id) => id !== 'docs')]);
		expect(sidebarWorkspace.current.order.slice(0, 3)).toEqual(['docs', 'file-browser', 'notes']);
		// Shown follows the new order.
		expect(sidebarWorkspace.current.shown).toEqual(['file-browser', 'notes', 'build', 'project', 'prs']);

		sidebarWorkspace.setShown('docs', true);
		expect(sidebarWorkspace.current.shown).toEqual(['docs', 'file-browser', 'notes', 'build', 'project', 'prs']);
	});

	it('arranges the listed ids in sequence and leaves unlisted slots alone', () => {
		// A member's Customize lists no Automations; its slot (index 3) must stay put.
		sidebarWorkspace.arrange(['notes', 'file-browser', 'project', 'build', 'prs', 'stats', 'docs']);
		expect(sidebarWorkspace.current.order).toEqual([
			'notes', 'file-browser', 'project', 'automations', 'build', 'prs', 'stats', 'docs', 'terminal', 'settings',
		]);
		// The rail follows the new order.
		expect(sidebarWorkspace.current.shown).toEqual(['notes', 'file-browser', 'project', 'build', 'prs']);
	});

	it('ignores an arrange that changes nothing or names unknown ids', () => {
		const before = sidebarWorkspace.current;
		sidebarWorkspace.arrange(['file-browser', 'notes', 'nope' as WorkspaceItemId]);
		expect(sidebarWorkspace.current).toBe(before);
	});

	it('persists every edit under the versioned key', () => {
		sidebarWorkspace.toggle('stats');
		sidebarWorkspace.move('stats', -2);

		const blob = stored();
		expect(blob.version).toBe(WORKSPACE_PREFS_VERSION);
		expect(blob.shown).toContain('stats');
		expect(blob.order).toEqual(sidebarWorkspace.current.order);
	});
});

describe('sidebar-prefs loading', () => {
	it('reconciles a stored blob: drops retired ids, appends new ones', () => {
		const prefs = normalizeWorkspacePrefs({
			version: WORKSPACE_PREFS_VERSION,
			order: ['docs', 'gone-in-a-later-release', 'file-browser'],
			shown: ['docs', 'gone-in-a-later-release']
		});

		// Stored order first, then everything this release ships that was missing —
		// so a newly-added destination appears without a migration.
		expect(prefs.order.slice(0, 2)).toEqual(['docs', 'file-browser']);
		expect(new Set(prefs.order)).toEqual(new Set(WORKSPACE_ITEM_IDS));
		expect(prefs.shown).toEqual(['docs']);
	});

	it('discards a blob written by another schema version', () => {
		const prefs = normalizeWorkspacePrefs({ version: 99, order: ['docs'], shown: [] });
		expect(prefs.order).toEqual([...WORKSPACE_ITEM_IDS]);
		expect(prefs.shown).toEqual([...DEFAULT_WORKSPACE_SHOWN]);
	});

	it('treats an empty shown list as a real choice, not a missing field', () => {
		const prefs = normalizeWorkspacePrefs({
			version: WORKSPACE_PREFS_VERSION,
			order: [...WORKSPACE_ITEM_IDS],
			shown: []
		});
		expect(prefs.shown).toEqual([]);
	});

	it('restores a persisted blob on a fresh load and retires the old flag', async () => {
		vi.resetModules();
		localStorage.clear();
		localStorage.setItem('ai-shuffle.sidebar.workspaceOpen', '0');
		localStorage.setItem(
			WORKSPACE_PREFS_KEY,
			JSON.stringify({
				version: WORKSPACE_PREFS_VERSION,
				order: ['stats', 'file-browser', 'notes', 'build', 'automations', 'project', 'docs', 'settings'],
				shown: ['stats', 'notes']
			})
		);

		const fresh = (await import('./sidebar-prefs.svelte')).sidebarWorkspace;

		expect(fresh.current.order[0]).toBe('stats');
		expect(fresh.current.shown).toEqual(['stats', 'notes']);
		// The collapsible this feature replaced must not linger in storage.
		expect(localStorage.getItem('ai-shuffle.sidebar.workspaceOpen')).toBeNull();
	});

	it('falls back to defaults on corrupt JSON instead of throwing', async () => {
		vi.resetModules();
		localStorage.clear();
		localStorage.setItem(WORKSPACE_PREFS_KEY, '{not json');

		const fresh = (await import('./sidebar-prefs.svelte')).sidebarWorkspace;

		expect(fresh.current.shown).toEqual([...DEFAULT_WORKSPACE_SHOWN]);
	});
});

describe('the phone app’s tabs', () => {
	afterEach(() => platform.set('desktop'));
	const web = (order: WorkspaceItemId[], shown: WorkspaceItemId[]) =>
		normalizeWorkspacePrefs({ version: WORKSPACE_PREFS_VERSION, order, shown });

	it('starts with Projects, Agents and Settings, and leaves the web rail’s own start alone', () => {
		const phone = phoneWorkspacePrefs(sidebarWorkspace.current);
		expect(phone.shown.slice(0, 3)).toEqual(['project', 'build', 'settings']);
		expect(phone.shown.slice(3)).toEqual(['file-browser', 'notes', 'prs']);
		expect([...phone.order].sort()).toEqual([...WORKSPACE_ITEM_IDS].sort());
		expect(sidebarWorkspace.current.shown).toEqual([...DEFAULT_WORKSPACE_SHOWN]);
	});

	it('keeps a saved choice, with Settings after it as the web rail has it', () => {
		const mine = web(['notes', 'docs'], ['notes', 'docs']);
		expect(phoneWorkspacePrefs(mine).shown).toEqual(['notes', 'docs', 'settings']);
		const placed = web(['settings', 'notes'], ['settings', 'notes']);
		expect(phoneWorkspacePrefs(placed)).toBe(placed);
	});

	const phoneTabs = () => phoneWorkspacePrefs(sidebarWorkspace.current).shown;

	it('a reorder on the phone is kept, and takes nothing off the web rail', () => {
		platform.set('mobile');
		sidebarWorkspace.arrange(['build', 'project']);
		expect(phoneTabs().slice(0, 3)).toEqual(['build', 'project', 'settings']);
		for (const id of DEFAULT_WORKSPACE_SHOWN) expect(stored().shown).toContain(id);
	});

	it('checking and unchecking a place on the phone never reorders the web rail', () => {
		platform.set('mobile');
		sidebarWorkspace.toggle('docs');
		expect(stored().order).toEqual([...WORKSPACE_ITEM_IDS]);
		expect(stored().shown).toEqual([...DEFAULT_WORKSPACE_SHOWN, 'docs']);
		// The phone's own order holds too: the box moved no tab.
		expect(phoneTabs()).toEqual(['project', 'build', 'settings', 'file-browser', 'notes', 'prs', 'docs']);
		sidebarWorkspace.toggle('docs');
		expect(stored().shown).toEqual([...DEFAULT_WORKSPACE_SHOWN]);
		sidebarWorkspace.toggle('project');
		expect(stored().shown).toEqual(DEFAULT_WORKSPACE_SHOWN.filter((id) => id !== 'project'));
		expect(phoneTabs()).toEqual(['build', 'settings', 'file-browser', 'notes', 'prs']);
	});

	it('takes the usual order as chosen once it was arranged on the phone', () => {
		platform.set('mobile');
		sidebarWorkspace.arrange([...WORKSPACE_ITEM_IDS]);
		expect(phoneTabs()).toEqual([...DEFAULT_WORKSPACE_SHOWN, 'settings']);
	});
});
