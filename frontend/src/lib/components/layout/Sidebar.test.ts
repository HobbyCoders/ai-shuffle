import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import { vaultPending } from '$lib/stores/vault';
import { _resetProseQuestions, observeLastUserMessage, rememberLeavingProseQuestion } from '$lib/stores/session/prose-questions';
import { resetUnreadResultsForTest } from '$lib/stores/session/unread-results';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import type { PreferenceAdapter } from '$lib/services/preference-sync';
import { sidebarGroups } from '$lib/stores/expansion-preferences';

const mocks = vi.hoisted(() => {
	function store<T>(initial: T) {
		let value = initial;
		const subscribers = new Set<(next: T) => void>();
		return {
			get current() { return value; },
			subscribe(run: (next: T) => void) {
				run(value);
				subscribers.add(run);
				return () => subscribers.delete(run);
			},
			set(next: T) {
				value = next;
				for (const run of subscribers) run(value);
			},
		};
	}

	return {
		adapters: new Map<string, PreferenceAdapter>(),
		save: vi.fn(),
		sessions: store<unknown[]>([]),
		sessionsHasMore: store(false),
		sessionsLoadingMore: store(false),
		sessionListStatus: store<'loading' | 'ready' | 'failed'>('ready'),
		loadSessions: vi.fn(),
		loadMoreSessions: vi.fn(),
		projects: store<unknown[]>([]),
		clusterProjects: store<unknown[]>([]),
		projectCatalogReady: store(true),
		clusterCatalogIncomplete: store(false),
		activeSession: store<{ sessionId: string | null; isStreaming: boolean; optimisticStreaming?: boolean; activeTasks: { status: string }[]; liveCompaction?: { phase: string } | null }>({ sessionId: null, isStreaming: false, activeTasks: [] }),
		streamingSessions: store(new Set<string>()),
		compactingSessions: store<ReadonlySet<string>>(new Set<string>()),
		backgroundPermissions: store(new Map<string, { count: number; kind: 'permission' | 'question' }>()),
		activeView: store<unknown>(null),
		getPullRequests: vi.fn(),
		setSessionActive: vi.fn(),
		setSessionArchived: vi.fn(),
		setProject: vi.fn(),
		banner: vi.fn(),
		apiGet: vi.fn(),
		apiPost: vi.fn(),
	};
});

vi.mock('$lib/services/preferences', () => ({ preferenceSync: {
 register: (key: string, adapter: PreferenceAdapter) => mocks.adapters.set(key, adapter), registerPrefix: vi.fn(), save: mocks.save
} }));

vi.mock('$lib/stores/app-data.svelte', () => ({
	sessions: mocks.sessions,
	projects: mocks.projects,
	clusterProjects: mocks.clusterProjects,
	projectCatalogReady: mocks.projectCatalogReady,
	clusterCatalogIncomplete: mocks.clusterCatalogIncomplete,
	sessionsHasMore: mocks.sessionsHasMore,
	settledTotal: { subscribe: (run: (count: number) => void) => mocks.sessions.subscribe(rows => run(rows.filter((row: any) => !row.hidden && !row.is_active && !row.snoozed_until && row.status !== 'archived').length)) },
	sessionsLoadingMore: mocks.sessionsLoadingMore,
	sessionListStatus: mocks.sessionListStatus,
	appData: {
		setSessionActive: mocks.setSessionActive,
		setSessionArchived: mocks.setSessionArchived,
		deleteSession: vi.fn(),
		renameSession: vi.fn(),
		loadSessions: mocks.loadSessions,
		loadMoreSessions: mocks.loadMoreSessions,
	},
}));

// Spy on the timestamp helper so a test can prove `rows` is NOT rebuilt on a
// streaming fold (R2) — a rebuild resolves a timestamp for every visible row.
vi.mock('./session-card-data', async (importOriginal) => {
	const actual = await importOriginal<typeof import('./session-card-data')>();
	return { ...actual, sessionTimestamp: vi.fn(actual.sessionTimestamp) };
});

vi.mock('$lib/stores/active-session', () => ({
	activeSession: Object.assign(mocks.activeSession, {
		newChat: vi.fn(),
		setTitle: vi.fn(),
		setProject: mocks.setProject,
	}),
	streamingSessions: mocks.streamingSessions,
	compactingSessions: mocks.compactingSessions,
	backgroundPermissions: mocks.backgroundPermissions,
}));

vi.mock('$lib/stores/layout.svelte', async (importOriginal) => ({
	...await importOriginal<typeof import('$lib/stores/layout.svelte')>(),
	activeView: mocks.activeView,
}));

vi.mock('$lib/api/client', () => ({
	forkSession: vi.fn(),
	// The update button in the header reads the update policy (#1623).
	api: { get: mocks.apiGet, post: mocks.apiPost },
	getErrorMessage: (error: Error, fallback: string) => error?.message || fallback,
}));

vi.mock('$lib/stores/notifications', async (importOriginal) => ({
	...await importOriginal<typeof import('$lib/stores/notifications')>(),
	notify: Object.assign(vi.fn(), {
		markAllRead: vi.fn(),
		banner: mocks.banner,
		dismissLive: vi.fn(),
		info: vi.fn(),
		warning: vi.fn(),
		error: vi.fn(),
	}),
}));

// The real overlay entries, with the order they take and give up Back steps noted.
const backSteps = vi.hoisted(() => [] as string[]);
vi.mock('$lib/navigation/app-history.svelte', async (importOriginal) => {
	const actual = await importOriginal<typeof import('$lib/navigation/app-history.svelte')>();
	const overlayEntry: typeof actual.overlayEntry = (marker, ...rest) => {
		const entry = actual.overlayEntry(marker, ...rest);
		const { opened, dismissed } = entry;
		entry.opened = () => { backSteps.push(`${marker} opens`); opened.call(entry); };
		entry.dismissed = () => { if (entry.live) backSteps.push(`${marker} leaves`); dismissed.call(entry); };
		return entry;
	};
	return { ...actual, overlayEntry };
});

vi.mock('$lib/api/github', () => ({
	getPullRequests: mocks.getPullRequests,
}));

// The Terminal destination is gated on the worker's terminal probe. Refused
// by default (as for a viewer or the preview cookie); a test that wants the
// item resolves a supported worker instead.
const terminalTargets = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/terminals', async (importOriginal) => {
	const actual = await importOriginal<typeof import('$lib/api/terminals')>();
	return { ...actual, terminalsApi: { ...actual.terminalsApi, targets: terminalTargets } };
});

// ── Lazy-panel prefetch (workspace nav intent) ──────────────────────────────
// The handles are built from the REAL `createLazyComponent`, so the dedupe the
// "repeated hover" test asserts is production behaviour, not a test double.
// Only the module loader is faked, so no Svelte chunk is actually imported.
const panelSpies = vi.hoisted(() => ({
	/** Every `preloadPanelForView(viewType)` the component made. */
	preloadCalls: [] as (string | null | undefined)[],
	/** Panel keys whose chunk loader actually ran (i.e. a real fetch). */
	chunkFetches: [] as string[],
	/** Shared across tests, so it must be cleared between them. */
	handles: new Map<string, { preload(): void }>(),
}));

vi.mock('$lib/components/deck/lazy/panels', async (importOriginal) => {
	const actual = await importOriginal<typeof import('$lib/components/deck/lazy/panels')>();
	const { createLazyComponent } = await import('$lib/components/deck/lazy/lazy-component');

	return {
		...actual,
		preloadPanelForView(viewType: string | null | undefined) {
			panelSpies.preloadCalls.push(viewType);
			const key = actual.featurePanelKeyForView(viewType);
			if (!key) return;
			let handle = panelSpies.handles.get(key);
			if (!handle) {
				handle = createLazyComponent(key, async () => {
					panelSpies.chunkFetches.push(key);
					return { default: {} as never };
				});
				panelSpies.handles.set(key, handle);
			}
			handle.preload();
		},
	};
});

import { createRawSnippet, tick } from 'svelte';

// jsdom has no Web Animations, and Svelte asks an `animate:` block's leaving rows about theirs.
Element.prototype.getAnimations ??= () => [];
import { sessionTimestamp } from './session-card-data';
// Not mocked: the lane partition IS what the mode tests assert, so they drive
// the real store. It is a module singleton, hence the reset in beforeEach.
import { appMode } from '$lib/stores/sessionMode.svelte';
import { terminals } from '$lib/stores/terminals.svelte';
import { TerminalApiError } from '$lib/api/terminals';
import Sidebar, { forgetShownLanes } from './Sidebar.svelte';
import { layout } from '$lib/stores/layout.svelte';
import { platform } from '$lib/stores/platform.svelte';

/** Open a chat and leave it again: what it answered has been read. */
async function read(id: string) {
	const at = (sessionId: string | null) => mocks.activeSession.set({ sessionId, isStreaming: false, activeTasks: [] });
	await tick();
	at(id);
	await tick();
	at(null);
	await tick();
}

function session(
	id: string,
	title: string,
	projectId: string | null,
	isActive: boolean,
	hidden = false,
	extra: Record<string, unknown> = {}
) {
	return {
		id,
		profile_id: 'default',
		project_id: projectId,
		project_name:
			projectId === 'visible-project'
				? 'Visible Project'
				: projectId === 'hidden-project'
					? 'Hidden Project'
					: projectId,
		title,
		status: 'active',
		is_active: isActive,
		hidden,
		total_cost_usd: 0,
		total_tokens_in: 0,
		total_tokens_out: 0,
		cache_creation_tokens: 0,
		cache_read_tokens: 0,
		context_tokens: 0,
		turn_count: 1,
		tags: [],
		parent_session_id: null,
		fork_point_message_index: null,
		has_forks: false,
		created_at: '2026-08-20T12:00:00Z',
		updated_at: `2026-08-20T12:0${id === 'active' ? '3' : '2'}:00Z`,
		is_remote: false,
		...extra,
	};
}

describe('A row’s right-click menu', () => {
	it('keeps a title being typed when the list collapses under it', async () => {
		const { appData } = await import('$lib/stores/app-data.svelte');
		vi.mocked(appData.renameSession).mockClear();
		mocks.sessions.set([session('menu-chat', 'Menu chat', null, true, false)]);
		render(Sidebar, sidebarProps);
		await fireEvent.contextMenu(cardFrame('Menu chat').querySelector('.scard')!, { clientX: 40, clientY: 60 });
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Rename chat' }));
		await fireEvent.input(screen.getByLabelText('Rename chat'), { target: { value: 'Typed before Ctrl+B' } });

		try {
			// The shortcut collapses the list without a press outside the field.
			layout.setSidebarCollapsed(true);
			await tick();
			expect(screen.queryByLabelText('Rename chat')).toBeNull();
			expect(appData.renameSession).toHaveBeenCalledExactlyOnceWith('menu-chat', 'Typed before Ctrl+B');
		} finally {
			layout.setSidebarCollapsed(false);
		}
	});
});

describe('Project groups in alphabetical order, foldable', () => {
	beforeEach(groupByProject);
	const chat = (id: string, project: string | null, minute: number, name?: string) =>
		session(id, `Chat ${id}`, project, true, false, {
			created_at: `2026-08-20T12:${String(minute).padStart(2, '0')}:00Z`,
			...(name ? { project_name: name } : {}),
		});
	const activeIds = () => cardIds(document.querySelector('[data-group="active"]') ?? undefined);
	const heads = () => [...document.querySelectorAll('[data-group="active"] .proj-head')].map((el) => el.querySelector('.name')?.textContent);
	beforeEach(() => {
		mocks.projects.set([
			{ id: 'zeta', name: 'zeta' },
			{ id: 'beta', name: 'Beta' },
			{ id: 'alpha', name: 'alpha' },
		]);
	});

	it('orders projects by name whatever their chats did, chats with no project last', async () => {
		const rows = [chat('z1', 'zeta', 1, 'zeta'), chat('n1', null, 2), chat('b1', 'beta', 3, 'Beta'), chat('a1', 'alpha', 4, 'alpha')];
		mocks.sessions.set(rows);
		render(Sidebar, sidebarProps);
		expect(heads()).toEqual(['alpha', 'Beta', 'zeta', 'No project']);
		expect(activeIds()).toEqual(['a1', 'b1', 'z1', 'n1']);

		// A new chat in the last project, and a reply in the first, move no project.
		mocks.sessions.set([{ ...rows[3], updated_at: '2026-08-20T23:00:00Z' }, rows[0], rows[1], rows[2], chat('z2', 'zeta', 9, 'zeta')]);
		await tick();
		expect(heads()).toEqual(['alpha', 'Beta', 'zeta', 'No project']);
		expect(activeIds()).toEqual(['a1', 'b1', 'z1', 'z2', 'n1']);
	});

	it('folds a project from its header, keeps the choice, and leaves the other lanes open', async () => {
		const rows = [chat('a1', 'alpha', 1, 'alpha'), chat('a2', 'alpha', 2, 'alpha'), chat('b1', 'beta', 3, 'Beta')];
		mocks.sessions.set(rows);
		mocks.backgroundPermissions.set(new Map([['a2', { count: 1, kind: 'permission' as const }]]));
		render(Sidebar, sidebarProps);
		await tick();
		const head = () => [...document.querySelectorAll<HTMLButtonElement>('[data-group="active"] .proj-head')]
			.find((el) => el.textContent?.includes('alpha'))!;
		expect(head().getAttribute('aria-expanded')).toBe('true');

		await fireEvent.click(head());
		expect(head().getAttribute('aria-expanded')).toBe('false');
		expect(head().querySelector('.n')?.textContent).toBe('1');
		expect(activeIds()).toEqual(['b1']);
		// Saved with the account's other folds, under this lane only.
		expect(Object.entries(sidebarGroups.current).filter(([key, folded]) => folded && key.startsWith('project:')))
			.toEqual([[expect.stringMatching(/^project:active:.*alpha/), true]]);
		// Its chat waiting on a prompt still shows in Needs you.
		expect(cardIds(document.querySelector('[data-group="needs-you"]') ?? undefined)).toEqual(['a2']);

		await fireEvent.click(head());
		expect(activeIds()).toEqual(['a1', 'b1']);
	});

	it('keeps a folded project folded when it is left alone in its lane', async () => {
		const rows = [chat('a1', 'alpha', 1, 'alpha'), chat('b1', 'beta', 2, 'Beta')];
		mocks.sessions.set(rows);
		render(Sidebar, sidebarProps);
		await tick();
		const head = () => [...document.querySelectorAll<HTMLButtonElement>('[data-group="active"] .proj-head')]
			.find((el) => el.textContent?.includes('alpha'));
		await fireEvent.click(head()!);
		expect(activeIds()).toEqual(['b1']);

		// Beta's only chat goes to Needs you: alpha keeps its header and its fold.
		mocks.backgroundPermissions.set(new Map([['b1', { count: 1, kind: 'permission' as const }]]));
		await tick();
		expect(head()?.getAttribute('aria-expanded')).toBe('false');
		expect(activeIds()).toEqual([]);

		mocks.backgroundPermissions.set(new Map());
		await read('b1');
		expect(heads()).toEqual(['alpha', 'Beta']);
		expect(activeIds()).toEqual(['b1']);
	});

	it('names and places a project by the catalog, whichever of its chats are loaded', async () => {
		// One project whose chats carry two names, as a linked project's can.
		const rows = [chat('o1', 'alpha', 2, 'Zebra'), chat('o2', 'alpha', 3, 'Alpha'), chat('m1', 'beta', 4, 'Mango')];
		mocks.sessions.set(rows);
		render(Sidebar, sidebarProps);
		await tick();
		// The catalog's names, not the names its chats carry.
		expect(heads()).toEqual(['alpha', 'Beta']);

		// An older history page brings an earlier chat under another name, and a
		// chat leaves for Needs you: neither renames or moves a project.
		mocks.sessions.set([...rows, chat('o0', 'alpha', 1, 'Aardvark')]);
		mocks.backgroundPermissions.set(new Map([['o2', { count: 1, kind: 'permission' as const }]]));
		await tick();
		expect(heads()).toEqual(['alpha', 'Beta']);
		expect(activeIds()).toEqual(['o0', 'o1', 'm1']);
	});

	it('names a project by this worker’s list over the shared catalog', async () => {
		// The owner renamed the linked project here; the shared catalog still has the old name.
		mocks.projects.set([{ id: 'alpha', name: 'Zebra', link_group_id: 'group-alpha' }, { id: 'beta', name: 'Mango' }]);
		mocks.clusterProjects.set([{ origin: 'group-alpha', name: 'Alpha', project_v2_id: 'v2-alpha', local_project_id: 'alpha' }]);
		mocks.sessions.set([
			{ ...chat('a1', 'alpha', 1, 'Alpha'), link_group_id: 'group-alpha' },
			chat('m1', 'beta', 2, 'Mango'),
		]);
		render(Sidebar, sidebarProps);
		await tick();
		expect(heads()).toEqual(['Mango', 'Zebra']);
	});
});

const sidebarProps = {
	onSettledOpenSession: vi.fn(),
	onNewSession: vi.fn(),
	onOpenSession: vi.fn(),
	onMenu: vi.fn(),
	onMenuClose: vi.fn(),
};

// ── Card queries ────────────────────────────────────────────────────────────
// A card's INNARDS belong to SessionCard, so the sidebar's tests address cards
// by the `data-session-card` frame the sidebar itself relies on (see the
// delegated-menus block) and by the words a status is supposed to carry — never
// by SessionCard's internal class names, which are free to change without
// breaking anything the sidebar promises.

/** Every rendered card id, in DOM order. */
function cardIds(scope: ParentNode = document): string[] {
	return Array.from(scope.querySelectorAll('[data-session-card]')).map(
		(node) => node.getAttribute('data-session-card') ?? ''
	);
}

/** The card frame carrying `title`. */
function cardFrame(title: string): HTMLElement {
	const frame = screen.getByText(title).closest('[data-session-card]');
	if (!frame) throw new Error(`no card frame for ${title}`);
	return frame as HTMLElement;
}

beforeEach(() => {
	forgetShownLanes();
	layout.setSidebarOverlay(false);
	mocks.activeView.set(null);
	localStorage.clear();
	resetUnreadResultsForTest();
	mocks.adapters.get('sidebar_collapsed_groups')!.apply({ settled: false });
	mocks.adapters.get('ui:sidebar_chat_places')!.apply(undefined);
	mocks.save.mockClear();
	appMode.set('code');
	terminals.reset();
	terminalTargets.mockReset().mockRejectedValue(new TerminalApiError('Only the owner can use terminals.', 403, 'http_403'));
	vi.mocked(sessionTimestamp).mockClear();
	mocks.sessionsHasMore.set(false);
	mocks.sessionsLoadingMore.set(false);
	mocks.sessionListStatus.set('ready');
	mocks.loadSessions.mockReset().mockResolvedValue(undefined);
	mocks.loadMoreSessions.mockReset().mockResolvedValue(false);
	mocks.activeSession.set({ sessionId: null, isStreaming: false, activeTasks: [] });
	mocks.streamingSessions.set(new Set());
	mocks.compactingSessions.set(new Set());
	mocks.backgroundPermissions.set(new Map());
	// Reset the CALL COUNT too: without this the counter accumulates across
	// tests and any "fetched exactly once" assertion reads a stale total.
	mocks.getPullRequests.mockReset();
	mocks.getPullRequests.mockResolvedValue([]);
	mocks.clusterProjects.set([]);
	mocks.projectCatalogReady.set(true);
	mocks.clusterCatalogIncomplete.set(false);
	panelSpies.preloadCalls.length = 0;
	panelSpies.chunkFetches.length = 0;
	// Handles cache their resolved chunk forever by design; a fresh map per test
	// keeps "fetched exactly once" meaningful instead of trivially true.
	panelSpies.handles.clear();
	mocks.setSessionActive.mockReset().mockResolvedValue(undefined);
	mocks.setSessionArchived.mockReset().mockResolvedValue(undefined);
	mocks.banner.mockReset().mockReturnValue('banner-id');
	mocks.apiGet.mockReset().mockResolvedValue({ allow_updates: false, update_all_workers: false, workers: [] });
	mocks.apiPost.mockReset();
	mocks.projects.set([
		{ id: 'visible-project', name: 'Visible Project' },
		{ id: 'hidden-project', name: 'Hidden Project' },
	]);
	mocks.sessions.set([
		session('active', 'Active chat', 'visible-project', true),
		session('settled', 'Settled chat', 'visible-project', false),
		session('worker', 'Hidden worker', 'hidden-project', true, true),
	]);
});

afterEach(() => {
	cleanup();
	platform.set('desktop');
});

// ── Filter sheet ────────────────────────────────────────────────────────────

async function openFilter(): Promise<HTMLElement> {
	await fireEvent.click(screen.getByRole('button', { name: /^Filter/ }));
	return screen.getByRole('dialog', { name: 'Filter chats' });
}

function filterOption(label: string): HTMLElement {
	const sheet = screen.getByRole('dialog', { name: 'Filter chats' });
	return within(sheet).getByRole('button', { name: label });
}

function filterLabels(): string[] {
	const sheet = screen.getByRole('dialog', { name: 'Filter chats' });
	return within(sheet).getAllByRole('button').map((node) => node.textContent?.trim() ?? '');
}

/** The list's lanes, in order, with how many chats each has: "Active 1". */
function sectLabels(): string[] {
	const open = { 'needs-you': 'Needs you', working: 'Working', fresh: 'New replies', active: 'Active' };
	return [
		...Object.entries(open).flatMap(([id, name]) => {
			const lane = document.querySelector(`[data-group="${id}"]`);
			return lane ? [`${name} ${cardIds(lane).length}`] : [];
		}),
		...Array.from(document.querySelectorAll('.sect')).map((node) => node.textContent?.replace(/\s+/g, ' ').trim() ?? '')
	];
}

/** "Group by project" from the filter menu, on. */
function groupByProject() {
	mocks.adapters.get('sidebar_collapsed_groups')!.apply({ settled: false, 'by-project': true });
}

describe('Sidebar session groups', () => {
	it('groups sessions into Active and Settled by is_active', () => {
		render(Sidebar, {
			props: {
				onNewSession: vi.fn(),
				onSettledOpenSession: vi.fn(),
				onOpenSession: vi.fn(),
			},
		});

		expect(sectLabels()).toEqual(['Active 1', 'Settled 1']);
		expect(screen.getByText('Active chat')).toBeTruthy();
		expect(screen.getByText('Settled chat')).toBeTruthy();
	});

	it('excludes hidden worker sessions from cards and the project filter', async () => {
		render(Sidebar, {
			props: {
				onNewSession: vi.fn(),
				onSettledOpenSession: vi.fn(),
				onOpenSession: vi.fn(),
			},
		});

		expect(screen.queryByText('Hidden worker')).toBeNull();
		await openFilter();
		expect(filterLabels()).toContain('Visible Project');
		expect(filterLabels()).not.toContain('Hidden Project');
	});

	it('excludes chats from a deleted project and omits it from the project filter', async () => {
		mocks.sessions.set([
			session('active', 'Active chat', 'visible-project', true),
			session('orphan', 'Orphan chat', 'deleted-project', false, false, {
				origin: 'git:gone.git',
				project_v2_id: 'pv2-gone',
			}),
		]);

		render(Sidebar, { props: sidebarProps });

		expect(screen.getByText('Active chat')).toBeTruthy();
		expect(screen.queryByText('Orphan chat')).toBeNull();
		await openFilter();
		expect(filterLabels()).toContain('Visible Project');
		expect(filterLabels().join('|')).not.toMatch(/deleted/i);
	});

	// #804: before the project catalog answers, an empty catalog proves no
	// project was deleted. Hiding project chats until it landed made them pop
	// in above the first paint's rows on a full load, shifting every card.
	it('lists project chats in their final order before the project catalog answers', async () => {
		groupByProject();
		mocks.projectCatalogReady.set(false);
		mocks.projects.set([]);
		mocks.sessions.set([
			session('newer', 'Project chat', 'late-project', true, false, { created_at: '2026-08-20T12:01:00Z' }),
			session('older', 'Loose chat', null, true),
		]);

		render(Sidebar, { props: sidebarProps });

		const titles = () => [...document.querySelectorAll('.scard-frame')].map((el) => el.textContent ?? '');
		const before = titles();
		expect(before.findIndex((t) => t.includes('Project chat'))).toBe(0);
		expect(before.findIndex((t) => t.includes('Loose chat'))).toBe(1);

		mocks.projects.set([{ id: 'late-project', name: 'Late project' }]);
		mocks.projectCatalogReady.set(true);
		await tick();
		expect(titles()).toEqual(before);
	});

	// A cluster catalog that left out a slow worker proves nothing about that
	// worker's projects: its chats must not vanish until a complete answer.
	describe('while the cluster catalog is incomplete', () => {
		// An older remote row: no shared id plus name, so only the catalog keeps it.
		const remote = (extra: Record<string, unknown> = {}) =>
			session('remote', 'Remote chat', 'peer-project', true, false, {
				is_remote: true, device_name: 'Worker B', project_name: null,
				origin: 'git:peer.git', project_v2_id: 'pv2-peer', ...extra,
			});
		const peerRow = { origin: 'git:peer.git', name: 'Peer', project_v2_id: 'pv2-peer', local_project_id: null };

		it('keeps a remote chat from first load through recovery, and prunes it on a complete answer without it', async () => {
			mocks.projectCatalogReady.set(false);
			mocks.sessions.set([session('active', 'Active chat', 'visible-project', true), remote()]);
			render(Sidebar, { props: sidebarProps });
			expect(screen.getByText('Remote chat')).toBeTruthy();

			// First load: the peer missed the deadline, so the catalog is empty and incomplete.
			mocks.clusterCatalogIncomplete.set(true);
			mocks.projectCatalogReady.set(true);
			await tick();
			expect(screen.getByText('Remote chat')).toBeTruthy();

			// The peer answers again with the project.
			mocks.clusterProjects.set([peerRow]);
			mocks.clusterCatalogIncomplete.set(false);
			await tick();
			expect(screen.getByText('Remote chat')).toBeTruthy();

			// Another slow refresh leaves the peer out again: still listed.
			mocks.clusterProjects.set([]);
			mocks.clusterCatalogIncomplete.set(true);
			await tick();
			expect(screen.getByText('Remote chat')).toBeTruthy();

			// A complete answer without the project is a real removal.
			mocks.clusterCatalogIncomplete.set(false);
			await tick();
			expect(screen.queryByText('Remote chat')).toBeNull();
			expect(screen.getByText('Active chat')).toBeTruthy();
		});

		it('still hides a removed device, a deleted local project and hidden rows', async () => {
			mocks.clusterCatalogIncomplete.set(true);
			mocks.sessions.set([
				session('active', 'Active chat', 'visible-project', true),
				remote({ id: 'gone-device', title: 'Removed device chat', device_name: '' }),
				remote({ id: 'remote-worker', title: 'Remote worker', hidden: true }),
				session('local', 'Local chat', 'deleted-project', true, false, { origin: 'git:local-gone.git' }),
			]);
			render(Sidebar, { props: sidebarProps });

			expect(screen.getByText('Active chat')).toBeTruthy();
			expect(screen.queryByText('Removed device chat')).toBeNull();
			expect(screen.queryByText('Remote worker')).toBeNull();
			expect(screen.queryByText('Local chat')).toBeNull();

			// Deleting this worker's project during the partial answer removes its chat.
			mocks.sessions.set([session('active', 'Active chat', 'visible-project', true), remote()]);
			await tick();
			expect(screen.getByText('Active chat')).toBeTruthy();
			mocks.projects.set([{ id: 'hidden-project', name: 'Hidden Project' }]);
			await tick();
			expect(screen.queryByText('Active chat')).toBeNull();
			expect(screen.getByText('Remote chat')).toBeTruthy();
		});
	});

	// A project swapping places moves a screenful of rows, so its newest chat
	// leaving a lane, for good or until the server refuses it, must not do that.
	it('keeps a project in its place when its newest chat leaves the lane', async () => {
		groupByProject();
		const at = (minutes: number) => ({ created_at: new Date(Date.now() - minutes * 60_000).toISOString() });
		const visible = (id: string, title: string, isActive: boolean, minutes: number, extra = {}) =>
			session(id, title, 'visible-project', isActive, false, { ...at(minutes), ...extra });
		const other = (id: string, title: string, minutes: number) =>
			session(id, title, 'other-project', true, false, { ...at(minutes), project_name: 'Other Project' });
		mocks.projects.set([
			{ id: 'visible-project', name: 'Visible Project' },
			{ id: 'other-project', name: 'Other Project' },
		]);
		const before = [visible('newest', 'Newest', true, 1), other('middle', 'Middle', 2), visible('oldest', 'Oldest', true, 3)];
		mocks.sessions.set(before);
		render(Sidebar, { props: sidebarProps });
		const activeTitles = () =>
			[...document.querySelectorAll('[data-group="active"] .scard-frame .title')].map((el) => el.textContent);
		// Other Project before Visible Project by name; oldest chat first inside each.
		expect(activeTitles()).toEqual(['Middle', 'Oldest', 'Newest']);

		// Settled: the project keeps its place.
		mocks.sessions.set([visible('newest', 'Newest', false, 1), before[1], before[2]]);
		await tick();
		expect(activeTitles()).toEqual(['Middle', 'Oldest']);

		// Archived, until the server has answered: the row is still in the list.
		mocks.sessions.set([visible('newest', 'Newest', false, 1, { status: 'archived' }), before[1], before[2]]);
		await tick();
		expect(activeTitles()).toEqual(['Middle', 'Oldest']);

		// Refused: it comes back to where it was, and nothing else moved.
		mocks.sessions.set(before);
		await tick();
		expect(activeTitles()).toEqual(['Middle', 'Oldest', 'Newest']);
	});

	it('keeps a selected session Working while its transcript loads', async () => {
		// Regression: switchSession resets $activeSession.isStreaming=false before
		// the SSE replay re-derives it, which flashed an open working session's
		// card to Done. The cross-device streaming map carries the durable busy
		// signal and must keep the card Working through the load window.
		mocks.activeSession.set({ sessionId: 'active', isStreaming: false, activeTasks: [] });
		mocks.streamingSessions.set(new Set(['active']));

		render(Sidebar, { props: sidebarProps });

		expect(cardFrame('Active chat').textContent).toContain('Working');
	});

	it('shows project groups as folders, keeps keyboard focus, and ignores a peer chat\'s colliding local id', async () => {
		mocks.adapters.get('groups')!.apply({
			projects: { groups: [{ name: 'Work', collapsed: false }], assignments: { 'visible-project': 'Work', demo: 'Work' } },
		});
		// A grouped, unlinked local project with no chats loaded.
		mocks.projects.set([
			{ id: 'visible-project', name: 'Visible Project' },
			// A folder copied from another worker keeps a `local:` link group.
			{ id: 'copy', name: 'My Demo', link_group_id: 'local:demo' },
			{ id: 'demo', name: 'Demo' },
		]);
		// The shared catalog lists this worker's unlinked project under the same key.
		mocks.clusterProjects.set([{ origin: 'local:demo', name: 'Demo', local_project_id: 'demo' }]);
		mocks.sessions.set([
			// An unrelated unlinked project on a peer that shares the slug.
			session('peer-demo', 'Peer demo chat', 'demo', false, false, {
				is_remote: true, instance_id: 'laptop', device_name: 'Laptop',
				origin: 'local:demo', project_name: 'Peer demo',
			}),
			session('active', 'Active chat', 'visible-project', true),
			// A peer's chat whose own project id happens to equal a local one, but
			// whose shared identity names a different project.
			session('peer', 'Peer chat', 'visible-project', false, false, {
				is_remote: true, instance_id: 'laptop', device_name: 'Laptop',
				link_group_id: 'group:elsewhere', project_name: 'Elsewhere',
			}),
		]);
		try {
			render(Sidebar, { props: sidebarProps });
			await openFilter();
			const folder = filterOption('Work, 1 project');
			expect(filterLabels()).toEqual(expect.arrayContaining(['Elsewhere', 'Peer demo']));

			folder.focus();
			await fireEvent.click(folder);
			await tick();
			const back = filterOption('Work');
			expect(document.activeElement).toBe(back);
			expect(filterLabels()).toContain('Visible Project');
			expect(filterLabels()).not.toContain('Elsewhere');
			expect(filterLabels()).not.toContain('Peer demo');

			await fireEvent.click(back);
			await tick();
			expect(document.activeElement).toBe(filterOption('Work, 1 project'));
		} finally {
			mocks.adapters.get('groups')!.apply(undefined);
		}
	});
});

describe('Sidebar Needs you lane', () => {
	const labels = sectLabels;
	const lane = () => document.querySelector('[data-group="needs-you"]');

	// #1807: a Vault request blocks the agent on the owner like a
	// permission prompt, so it lifts the row the same way.
	it('lifts a row waiting on a Vault request, and back when answered', async () => {
		vaultPending.set(new Map([['active', 1]]));
		try {
			render(Sidebar, { props: sidebarProps });
			expect(labels()).toEqual(['Needs you 1', 'Settled 1']);
			expect(lane()?.textContent).toContain('Active chat');
			expect(cardFrame('Active chat').textContent).toContain('Wants your approval');

			vaultPending.set(new Map());
			await tick();
			expect(labels()).toEqual(['New replies 1', 'Settled 1']);
		} finally {
			vaultPending.set(new Map());
		}
	});

	it('lifts an active row waiting on a prompt out of Active, and back when answered', async () => {
		mocks.backgroundPermissions.set(new Map([['active', { count: 1, kind: 'permission' }]]));
		render(Sidebar, { props: sidebarProps });
		expect(labels()).toEqual(['Needs you 1', 'Settled 1']);
		expect(lane()?.textContent).toContain('Active chat');

		mocks.backgroundPermissions.set(new Map());
		await tick();
		expect(labels()).toEqual(['New replies 1', 'Settled 1']);
		expect(lane()).toBeNull();
	});

	// The Settled line is held over the foot of the list, so a row brought into
	// view (Alt+Arrow, the open chat) has to stop above it.
	it('keeps scroll room for the Settled line while it is shown', async () => {
		render(Sidebar, { props: sidebarProps });
		const list = document.querySelector('.list')!;
		expect(document.querySelector('.settled-foot')).not.toBeNull();
		expect(list.classList).toContain('foot-shown');
		mocks.sessions.set([session('active', 'Active chat', 'visible-project', true)]);
		await tick();
		expect(list.classList).not.toContain('foot-shown');
	});

	// #2324: settling is the user saying "not now" — a settled row never sits
	// under Needs you, even while the server still reports a wait.
	it('keeps a settled row that still reports a wait under Settled', () => {
		mocks.backgroundPermissions.set(new Map([['settled', { count: 1, kind: 'question' }]]));
		render(Sidebar, { props: sidebarProps });
		expect(labels()).toEqual(['Active 1', 'Settled 1']);
		expect(lane()).toBeNull();
		expect(document.querySelector('[data-group="settled"]')?.textContent).toContain('Settled chat');
	});

	it('moves a waiting row from Needs you to Settled the moment it is settled', async () => {
		mocks.backgroundPermissions.set(new Map([['active', { count: 1, kind: 'permission' }]]));
		render(Sidebar, { props: sidebarProps });
		expect(labels()).toEqual(['Needs you 1', 'Settled 1']);

		// The optimistic settle flips is_active before the attention entry clears.
		mocks.sessions.set((mocks.sessions.current as { id: string }[]).map((r) => (r.id === 'active' ? { ...r, is_active: false } : r)));
		await tick();
		expect(labels()).toEqual(['Settled 2']);
		expect(lane()).toBeNull();
		expect(document.querySelector('[data-group="settled"]')?.textContent).toContain('Active chat');
	});

	// Explicit prompts can block a running turn; prose only asks for attention
	// after the turn ends (#155), until answered or dismissed.
	it('keeps prose behind Working, then lifts an idle question until answered', async () => {
		type OpenState = Parameters<typeof mocks.activeSession.set>[0] & Record<string, unknown>;
		const set = (state: Record<string, unknown>) => mocks.activeSession.set({
			sessionId: 'active', isStreaming: true, optimisticStreaming: true, activeTasks: [], ...state
		} as OpenState);
		const asked = [
			{ id: 'u1', role: 'user', content: 'Deploy it' },
			{ id: 'a1', role: 'assistant', type: 'text', content: 'Staging too, or prod only?' }
		];
		render(Sidebar, { props: sidebarProps });
		set({ messages: asked, pendingPermissions: [], pendingQuestions: [] });
		await tick();
		expect(labels()).toEqual(['Working 1', 'Settled 1']);
		expect(cardFrame('Active chat').textContent).toContain('Working');
		expect(cardFrame('Active chat').textContent).not.toContain('Waiting for your reply');

		set({ messages: asked, pendingPermissions: [], pendingQuestions: [], isStreaming: false, optimisticStreaming: false });
		await tick();
		expect(labels()).toEqual(['Needs you 1', 'Settled 1']);
		expect(cardFrame('Active chat').textContent).toContain('Waiting for your reply');

		set({ messages: asked, pendingPermissions: [], pendingQuestions: [{ request_id: 'q1' }] });
		await tick();
		expect(cardFrame('Active chat').querySelector('.say')?.textContent).toBe('Asked a question');

		set({ messages: [...asked, { id: 'u2', role: 'user', content: 'Prod only' }], pendingPermissions: [], pendingQuestions: [] });
		await tick();
		expect(labels()).toEqual(['Working 1', 'Settled 1']);
		expect(cardFrame('Active chat').textContent).toContain('Working');
	});

	// Spec §5: a question this tab saw before leaving a session keeps that row
	// in Needs you; working-time changes on its row never clear it.
	it('keeps a left session with an unanswered prose question in the lane through row updates', async () => {
		const asked = [
			{ id: 'u1', role: 'user' as const, content: 'Deploy it' },
			{ id: 'a1', role: 'assistant' as const, type: 'text' as const, content: 'Staging too, or prod only?' }
		];
		rememberLeavingProseQuestion('active', asked);
		onTestFinished(_resetProseQuestions);
		render(Sidebar, { props: sidebarProps });
		expect(labels()).toEqual(['Needs you 1', 'Settled 1']);
		expect(cardFrame('Active chat').textContent).toContain('Awaiting reply');

		mocks.sessions.set([
			session('active', 'Active chat', 'visible-project', true, false, { work_started_at: '2026-10-11T00:00:00Z' }),
			session('settled', 'Settled chat', 'visible-project', false),
			session('worker', 'Hidden worker', 'hidden-project', true, true),
		]);
		await tick();
		expect(labels()).toEqual(['Needs you 1', 'Settled 1']);
		// Reopened here with the answer loaded, then left: the switcher drops it.
		rememberLeavingProseQuestion('active', [...asked, { id: 'u2', role: 'user' as const, content: 'Prod only' }]);
		await tick();
		expect(labels()).toEqual(['Active 1', 'Settled 1']);
	});

	// #2249: an answer sent from another device clears the lane without
	// reopening the session here.
	it('moves a left session out of Needs you when a later user message arrives', async () => {
		const asked = [
			{ id: 'u1', role: 'user' as const, content: 'Deploy it', seq: 4, epoch: 'evt-1' },
			{ id: 'a1', role: 'assistant' as const, type: 'text' as const, content: 'Staging too, or prod only?', seq: 5, epoch: 'evt-1' }
		];
		const rev = (seq: number) => ({ last_user_message_seq: seq, last_user_message_epoch: 'evt-1' });
		rememberLeavingProseQuestion('active', asked, rev(4));
		onTestFinished(_resetProseQuestions);
		render(Sidebar, { props: sidebarProps });
		expect(labels()).toEqual(['Needs you 1', 'Settled 1']);

		observeLastUserMessage('active', rev(5));
		await tick();
		expect(labels()).toEqual(['Needs you 1', 'Settled 1']);

		observeLastUserMessage('active', rev(6));
		await tick();
		expect(labels()).toEqual(['Active 1', 'Settled 1']);
	});

	it('marks a never-opened session from its row question and clears it on the answer (#2263)', async () => {
		onTestFinished(_resetProseQuestions);
		render(Sidebar, { props: sidebarProps });
		expect(labels()).toEqual(['Active 1', 'Settled 1']);

		const pair = { last_assistant_question_seq: 12, last_assistant_question_epoch: 'evt-1' };
		observeLastUserMessage('active', { ...pair, last_user_message_seq: 9, last_user_message_epoch: 'evt-1' });
		await tick();
		expect(labels()).toEqual(['Needs you 1', 'Settled 1']);

		observeLastUserMessage('active', { last_user_message_seq: 13, last_user_message_epoch: 'evt-1' });
		await tick();
		expect(labels()).toEqual(['Active 1', 'Settled 1']);

		// A question position from another log is never compared: unmarked.
		observeLastUserMessage('active', { ...pair, last_assistant_question_epoch: 'evt-2' });
		await tick();
		expect(labels()).toEqual(['Active 1', 'Settled 1']);
	});

	it('takes a remote session from its owner state, not the local map', () => {
		mocks.sessions.set([
			session('remote', 'Remote chat', 'visible-project', true, false, { is_remote: true, instance_id: 'laptop', device_name: 'Laptop', remote_runtime_state: 'question' }),
		]);
		render(Sidebar, { props: sidebarProps });
		expect(lane()?.textContent).toContain('Remote chat');
	});
});

describe('Sidebar ordering (must never change silently)', () => {
	// Precomputing timestamps (R2) is only safe if the visible order is
	// byte-for-byte what the date-parsing comparator produced. This fixture
	// mixes updated_at, created_at-only and no-date rows.
	const fixture = [
		session('newest', 'Newest chat', 'visible-project', false, false, {
			updated_at: '2026-08-20T12:30:00Z',
		}),
		session('middle', 'Middle chat', 'visible-project', false, false, {
			updated_at: '2026-08-20T09:00:00Z',
		}),
		session('created-only', 'Created only chat', 'visible-project', false, false, {
			updated_at: null,
			created_at: '2026-08-20T11:00:00Z',
		}),
		session('oldest', 'Oldest chat', 'visible-project', false, false, {
			updated_at: '2026-08-18T23:59:00Z',
		}),
		session('undated', 'Undated chat', 'visible-project', false, false, {
			updated_at: null,
			created_at: null,
		}),
		session('naive', 'Naive timestamp chat', 'visible-project', false, false, {
			// The API can hand back a naive (no-Z) UTC stamp; parseUTC treats it
			// as UTC, so it must sort between "newest" and "created-only".
			updated_at: '2026-08-20T11:30:00',
		}),
	];

	it('orders settled cards by last activity, newest first', () => {
		mocks.sessions.set(fixture);

		render(Sidebar, { props: sidebarProps });

		expect(cardIds()).toEqual([
			'newest',
			'naive',
			'created-only',
			'middle',
			'oldest',
			'undated',
		]);
	});

	it('lists Active cards by when they were started, oldest first, above the Settled group', () => {
		mocks.sessions.set([
			// Started first, and the one that last had activity.
			session('a-first', 'Started first', 'visible-project', true, false, {
				created_at: '2026-08-20T08:00:00Z',
				updated_at: '2026-08-20T20:00:00Z',
			}),
			session('a-last', 'Started last', 'visible-project', true, false, {
				created_at: '2026-08-20T18:00:00Z',
				updated_at: '2026-08-20T18:00:00Z',
			}),
			session('s-one', 'Settled one', 'visible-project', false, false, {
				updated_at: '2026-08-20T19:00:00Z',
			}),
		]);

		render(Sidebar, { props: sidebarProps });

		const groups = document.querySelectorAll('.cards');
		expect(cardIds(groups[0])).toEqual(['a-first', 'a-last']);
		expect(cardIds(groups[1])).toEqual(['s-one']);
	});
});

describe('Sidebar rows keep their place', () => {
	const started = (hour: number) => `2026-08-20T${String(hour).padStart(2, '0')}:00:00Z`;
	const chat = (id: string, project: string | null, hour: number, extra = {}) =>
		session(id, `Chat ${id}`, project, true, false, { created_at: started(hour), updated_at: started(hour), ...extra });
	const activeIds = () => cardIds(document.querySelector('[data-group="active"]') ?? undefined);

	it('does not move a row when its chat gets a reply', async () => {
		const rows = [chat('one', null, 8), chat('two', null, 9), chat('three', null, 10)];
		mocks.sessions.set(rows);
		render(Sidebar, { props: sidebarProps });
		expect(activeIds()).toEqual(['one', 'two', 'three']);

		// The oldest chat is now the one with the newest activity, and the store
		// hands it over first as well.
		mocks.sessions.set([{ ...rows[0], updated_at: '2026-08-20T23:00:00Z', turn_count: 9 }, rows[1], rows[2]]);
		await tick();
		expect(activeIds()).toEqual(['one', 'two', 'three']);
	});

	it('puts a chat back in its own place in Active once its question is answered', async () => {
		const rows = [chat('one', null, 8), chat('two', null, 9), chat('three', null, 10)];
		mocks.sessions.set(rows);
		render(Sidebar, { props: sidebarProps });
		expect(activeIds()).toEqual(['one', 'two', 'three']);

		mocks.backgroundPermissions.set(new Map([['two', { count: 1, kind: 'permission' as const }]]));
		await tick();
		expect(activeIds()).toEqual(['one', 'three']);
		expect(cardIds(document.querySelector('[data-group="needs-you"]') ?? undefined)).toEqual(['two']);

		mocks.backgroundPermissions.set(new Map());
		await read('two');
		expect(activeIds()).toEqual(['one', 'two', 'three']);
	});

	it('does not move the other Active rows when a snoozed chat wakes', async () => {
		groupByProject();
		mocks.projects.set([
			{ id: 'visible-project', name: 'Visible Project' },
			{ id: 'other-project', name: 'Other Project' },
		]);
		const snoozed = session('a10', 'Chat a10', 'visible-project', false, false, {
			created_at: started(10),
			updated_at: started(10),
			snoozed_until: new Date(Date.now() + 3_600_000).toISOString(),
		});
		const rows = [chat('a08', 'visible-project', 8), chat('b09', 'other-project', 9, { project_name: 'Other Project' })];
		mocks.sessions.set([...rows, snoozed]);
		render(Sidebar, { props: sidebarProps });
		expect(activeIds()).toEqual(['b09', 'a08']);

		mocks.sessions.set([...rows, { ...snoozed, is_active: true, snoozed_until: null }]);
		await tick();
		expect(activeIds()).toEqual(['b09', 'a08', 'a10']);
	});

	it('keeps a chat where the user moved it, in either lane, with a new chat still last', async () => {
		const rows = [chat('one', null, 8), chat('two', null, 9), chat('three', null, 10)];
		mocks.sessions.set(rows);
		render(Sidebar, { props: sidebarProps });

		const row = cardFrame('Chat one').querySelector<HTMLElement>('.scard')!;
		row.focus();
		await fireEvent.keyDown(row, { key: 'ArrowDown', altKey: true });
		await tick();
		expect(activeIds()).toEqual(['two', 'one', 'three']);
		expect(mocks.save).toHaveBeenCalledWith('ui:sidebar_chat_places', [['one', expect.any(Number)]]);

		// Asking takes it out of Active; answered, it is back where it was put.
		row.blur();
		await new Promise((resolve) => setTimeout(resolve));
		mocks.sessions.set([...rows, chat('four', null, 11)]);
		mocks.backgroundPermissions.set(new Map([['one', { count: 1, kind: 'permission' as const }]]));
		await tick();
		expect(activeIds()).toEqual(['two', 'three', 'four']);
		mocks.backgroundPermissions.set(new Map());
		await read('one');
		expect(activeIds()).toEqual(['two', 'one', 'three', 'four']);
	});

	it('keeps start order in Needs you too, whichever row asked last', async () => {
		const rows = [chat('one', null, 8), chat('two', null, 9)];
		mocks.sessions.set(rows);
		mocks.backgroundPermissions.set(
			new Map([
				['two', { count: 1, kind: 'permission' as const }],
				['one', { count: 1, kind: 'permission' as const }],
			])
		);
		render(Sidebar, { props: sidebarProps });
		await tick();
		const needsIds = () => cardIds(document.querySelector('[data-group="needs-you"]') ?? undefined);
		expect(needsIds()).toEqual(['one', 'two']);

		mocks.sessions.set([{ ...rows[0], updated_at: '2026-08-20T23:00:00Z' }, rows[1]]);
		await tick();
		expect(needsIds()).toEqual(['one', 'two']);
	});
});

// A failed chat used to jump from its project in Active to Needs you and back
// on every send. A row the user is on — the open chat, the row under the mouse
// or holding focus — keeps its section; it moves once they leave it.
describe('A row the user is on keeps its section', () => {
	const chat = (id: string, minute: number, extra: Record<string, unknown> = {}) =>
		session(id, `Chat ${id}`, null, true, false, { created_at: `2026-08-20T12:${String(minute).padStart(2, '0')}:00Z`, ...extra });
	const ids = (group: string) => {
		const lane = document.querySelector(`[data-group="${group}"]`);
		return lane ? cardIds(lane) : [];
	};
	const open = (sessionId: string | null) => mocks.activeSession.set({ sessionId, isStreaming: false, activeTasks: [] });

	it('keeps a selected request through loading and releases it only after the last answer', async () => {
		mocks.sessions.set([chat('one', 1), chat('two', 2)]);
		mocks.backgroundPermissions.set(new Map([['one', { count: 2, kind: 'question' }]]));
		render(Sidebar, { props: sidebarProps });
		expect(ids('needs-you')).toEqual(['one']);

		const selected = { sessionId: 'one', isStreaming: false, activeTasks: [] };
		const loading = { ...selected, isLoadingSession: true };
		mocks.activeSession.set(loading);
		mocks.backgroundPermissions.set(new Map());
		await tick();
		expect(ids('needs-you')).toEqual(['one']);

		const pending = { ...selected, pendingQuestions: [{ request_id: 'q2' }] };
		mocks.activeSession.set(pending);
		await tick();
		expect(ids('needs-you')).toEqual(['one']);
		mocks.activeSession.set(selected);
		await tick();
		expect(ids('needs-you')).toEqual([]);
		expect(ids('active')).toEqual(['one', 'two']);
	});

	it('releases the selected prompt answered, and a failed chat that works again, with the drawer shut', async () => {
		const row = chat('one', 1);
		mocks.sessions.set([row]);
		open('one');
		mocks.backgroundPermissions.set(new Map([['one', { count: 1, kind: 'permission' }]]));
		const first = render(Sidebar, { props: sidebarProps });
		expect(ids('needs-you')).toEqual(['one']);
		first.unmount();
		mocks.backgroundPermissions.set(new Map());
		const reopened = render(Sidebar, { props: sidebarProps });
		expect(ids('active')).toEqual(['one']);
		reopened.unmount();

		open(null);
		mocks.sessions.set([{ ...row, last_turn_failed: true }]);
		open('one');
		const failed = render(Sidebar, { props: sidebarProps });
		expect(ids('needs-you')).toEqual(['one']);
		failed.unmount();
		mocks.sessions.set([row]);
		render(Sidebar, { props: sidebarProps });
		expect(ids('active')).toEqual(['one']);
	});

	it('counts the open chat and moves it up the moment it waits or fails, whatever else holds its row', async () => {
		const rows = [chat('one', 1), chat('two', 2)];
		const headline = () => document.querySelector('[data-headline]')?.textContent;
		mocks.sessions.set(rows);
		open('two');
		render(Sidebar, { props: sidebarProps });
		expect(ids('active')).toEqual(['one', 'two']);
		// The pointer is on it, as it is right after the click that opened it.
		await fireEvent.pointerOver(cardFrame('Chat two').querySelector('.scard')!, { pointerType: 'mouse' });

		mocks.activeSession.set({ sessionId: 'two', isStreaming: false, activeTasks: [], pendingQuestions: [{ request_id: 'q1' }] } as never);
		await tick();
		expect(ids('needs-you')).toEqual(['two']);
		expect(headline()).toBe('1 needs you');

		open('two');
		await tick();
		expect(ids('active')).toEqual(['one', 'two']);
		mocks.sessions.set([rows[0], { ...rows[1], last_turn_failed: true }]);
		await tick();
		expect(ids('needs-you')).toEqual(['two']);
	});

	it('offers one message to every active chat beside the headline, while there is one', async () => {
		mocks.sessions.set([chat('one', 1)]);
		open(null);
		render(Sidebar, { props: sidebarProps });
		await fireEvent.click(screen.getByRole('button', { name: 'Message all active chats' }));
		expect(await screen.findByRole('dialog', { name: /Message 1 chat/ })).toBeTruthy();
		await fireEvent.keyDown(window, { key: 'Escape' });
		mocks.sessions.set([]);
		await tick();
		expect(screen.queryByRole('button', { name: 'Message all active chats' })).toBeNull();
	});

	it('counts a waiting row held under the pointer where it belongs', async () => {
		mocks.sessions.set([chat('one', 1), chat('two', 2)]);
		open(null);
		render(Sidebar, { props: sidebarProps });
		await fireEvent.pointerOver(cardFrame('Chat two').querySelector('.scard')!, { pointerType: 'mouse' });
		mocks.backgroundPermissions.set(new Map([['two', { count: 1, kind: 'permission' as const }]]));
		await tick();
		expect(ids('active')).toEqual(['one', 'two']);
		expect(document.querySelector('[data-headline]')?.textContent).toBe('1 needs you');
	});

	it('keeps a chat just sent to in Working until the broadcast is here, and no longer', async () => {
		mocks.sessions.set([chat('one', 1), chat('two', 2)]);
		const state = (extra: Record<string, unknown>) => mocks.activeSession.set({ sessionId: 'two', isStreaming: true, activeTasks: [], ...extra } as never);
		open('two');
		render(Sidebar, { props: sidebarProps });
		state({ optimisticStreaming: true });
		await tick();
		expect(ids('working')).toEqual(['two']);
		// The chat's own feed confirms the turn before the user-wide list has it.
		state({ optimisticStreaming: false });
		await tick();
		expect(ids('working')).toEqual(['two']);
		mocks.streamingSessions.set(new Set(['two']));
		await tick();
		mocks.streamingSessions.set(new Set());
		await tick();
		expect(ids('working')).toEqual([]);
	});

	it('gives a row that moves while it has the focus its focus back', async () => {
		mocks.sessions.set([chat('one', 1), chat('two', 2)]);
		open('two');
		render(Sidebar, { props: sidebarProps });
		const card = () => cardFrame('Chat two').querySelector<HTMLElement>('.scard')!;
		card().focus();
		mocks.activeSession.set({ sessionId: 'two', isStreaming: false, activeTasks: [], pendingQuestions: [{ request_id: 'q1' }] } as never);
		await tick();
		await new Promise((resolve) => setTimeout(resolve));
		expect(ids('needs-you')).toEqual(['two']);
		expect(document.activeElement).toBe(card());
	});

	it('rests a chat that waits only on its wake-up, and works it again when background work starts', async () => {
		const waiting = chat('two', 2, { has_running_tasks: true, next_wake_at: new Date(Date.now() + 3_600_000).toISOString() });
		mocks.sessions.set([chat('one', 1), waiting]);
		open('one');
		render(Sidebar, { props: sidebarProps });
		expect([ids('working'), ids('active')]).toEqual([[], ['one', 'two']]);
		expect(document.querySelector('[data-headline]')?.textContent ?? '').not.toContain('working');
		expect(cardFrame('Chat two').textContent).toContain('Wakes ');

		mocks.sessions.set([chat('one', 1), { ...waiting, next_wake_at: null }]);
		await tick();
		expect(ids('working')).toEqual(['two']);
	});

	it('puts a new reply after the working chats and keeps it there while it is open', async () => {
		const rows = [chat('one', 1), chat('two', 2, { parked_task_kind: 'agent' }), chat('three', 3, { parked_task_kind: 'agent' })];
		mocks.sessions.set(rows);
		open('one');
		render(Sidebar, { props: sidebarProps });
		expect(ids('working')).toEqual(['two', 'three']);

		const done = [rows[0], { ...rows[1], parked_task_kind: null }, rows[2]];
		mocks.sessions.set(done);
		await tick();
		expect([ids('working'), ids('fresh'), ids('active')]).toEqual([['three'], ['two'], ['one']]);
		expect(document.querySelector('[data-headline]')?.textContent).toBe('1 new reply, 1 working');

		// Read, but it stays where it was found until the owner leaves it.
		open('two');
		await tick();
		expect(ids('fresh')).toEqual(['two']);
		expect(document.querySelector('[data-headline]')?.textContent).toBe('1 working');
		open('one');
		await tick();
		expect(ids('fresh')).toEqual([]);
		expect(ids('active')).toEqual(['one', 'two']);
	});

	it('keeps only the open chat across a closed drawer; a row nobody was on goes where it belongs', async () => {
		const rows = [chat('one', 1), chat('two', 2)];
		mocks.sessions.set(rows);
		open('one');
		const first = render(Sidebar, { props: sidebarProps });
		expect(ids('active')).toEqual(['one', 'two']);
		first.unmount();

		// While the drawer is shut, chat two fails in the background and the
		// user opens it from search.
		mocks.sessions.set([rows[0], { ...rows[1], last_turn_failed: true }]);
		open('two');
		render(Sidebar, { props: sidebarProps });
		expect(ids('needs-you')).toEqual(['two']);
	});

	it('drops the kept lane once the user leaves that chat while the drawer is shut', async () => {
		const rows = [chat('one', 1, { last_turn_failed: true }), chat('two', 2)];
		mocks.sessions.set(rows);
		open('one');
		const first = render(Sidebar, { props: sidebarProps });
		expect(ids('needs-you')).toEqual(['one']);
		first.unmount();

		mocks.sessions.set([{ ...rows[0], last_turn_failed: false }, rows[1]]);
		open('two');
		open('one');
		render(Sidebar, { props: sidebarProps });
		expect(ids('needs-you')).toEqual([]);
		expect(ids('active')).toEqual(['one', 'two']);
	});

	it('holds the row under the mouse, and lets it go when the mouse leaves the list', async () => {
		const rows = [chat('one', 1), chat('two', 2)];
		mocks.sessions.set(rows);
		open(null);
		render(Sidebar, { props: sidebarProps });
		const list = document.querySelector('.list') as HTMLElement;
		await fireEvent.pointerOver(cardFrame('Chat two').querySelector('.scard')!, { pointerType: 'mouse' });

		mocks.backgroundPermissions.set(new Map([['two', { count: 1, kind: 'permission' as const }]]));
		await tick();
		expect(ids('active')).toEqual(['one', 'two']);

		await fireEvent.pointerLeave(list, { pointerType: 'mouse' });
		await tick();
		expect(ids('needs-you')).toEqual(['two']);
	});

	it('holds the focused row until focus leaves the list', async () => {
		const rows = [chat('one', 1), chat('two', 2)];
		mocks.sessions.set(rows);
		open(null);
		render(Sidebar, { props: sidebarProps });
		const row = cardFrame('Chat two').querySelector<HTMLElement>('.scard')!;
		row.focus();
		await fireEvent.focusIn(row);

		mocks.backgroundPermissions.set(new Map([['two', { count: 1, kind: 'permission' as const }]]));
		await tick();
		expect(ids('active')).toEqual(['one', 'two']);

		await fireEvent.focusOut(row, { relatedTarget: document.body });
		await tick();
		expect(ids('needs-you')).toEqual(['two']);
	});

	it('lets a read reply go once the user is on another page', async () => {
		// A page like Notes keeps the chat's id, but the user has left the chat.
		const rows = [chat('one', 1), chat('two', 2, { parked_task_kind: 'agent' })];
		mocks.sessions.set(rows);
		open(null);
		render(Sidebar, { props: sidebarProps });
		mocks.sessions.set([rows[0], { ...rows[1], parked_task_kind: null }]);
		await tick();
		open('two');
		await tick();
		expect(ids('fresh')).toEqual(['two']);

		mocks.activeView.set({ type: 'notes' });
		await tick();
		expect(ids('active')).toEqual(['one', 'two']);
	});

	it('scrolls the list to a chat that is opened out of sight, once', async () => {
		mocks.sessions.set([chat('one', 1), chat('two', 2)]);
		open('one');
		render(Sidebar, { props: sidebarProps });
		await tick();
		const list = document.querySelector('.list') as HTMLElement;
		const scrollBy = vi.fn();
		Object.assign(list, { scrollBy });
		Object.defineProperty(list, 'clientHeight', { value: 400 });
		Object.defineProperties(cardFrame('Chat two'), { offsetTop: { value: 900 }, offsetHeight: { value: 63 } });
		open('two');
		await tick();
		await tick();
		expect(scrollBy).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ top: 900 + 63 + 92 - 400 }));
		mocks.sessions.set([chat('one', 1), chat('two', 2, { turn_count: 4 })]);
		await tick();
		await tick();
		expect(scrollBy).toHaveBeenCalledOnce();
	});
});

describe('Sidebar background work', () => {
	// The row's state word, as printed at the start of line two.
	const said = (title: string) => cardFrame(title).querySelector('.say')?.textContent ?? null;

	it('tracks concurrent Monitor sessions independently and marks each result new when it completes', async () => {
		const first = session('first', 'First monitor', 'visible-project', true, false, { has_running_tasks: true, parked_task_kind: null });
		const second = session('second', 'Second monitor', 'visible-project', true, false, { has_running_tasks: true, parked_task_kind: null });
		mocks.sessions.set([first, second]);
		render(Sidebar, { props: sidebarProps });
		// No kind on the row: it says work runs, without guessing what.
		expect(said('First monitor')).toBe('Background work');
		expect(said('Second monitor')).toBe('Background work');
		mocks.sessions.set([{ ...first, has_running_tasks: false }, second]);
		await tick();
		// Neither chat is open, so a result that lands is one nobody has seen.
		expect(said('First monitor')).toBe('New reply');
		expect(said('Second monitor')).toBe('Background work');
		mocks.sessions.set([{ ...first, has_running_tasks: false }, { ...second, has_running_tasks: false }]);
		await tick();
		expect(said('Second monitor')).toBe('New reply');
		expect(screen.queryByText('Background work')).toBeNull();
	});

	it('clears a new result when its chat is opened, and never marks the chat on screen', async () => {
		const parked = session('parked', 'Parked chat', 'visible-project', true, false, { parked_task_kind: 'agent' });
		const open = session('open', 'Open chat', 'visible-project', true, false, { parked_task_kind: 'agent' });
		mocks.sessions.set([parked, open]);
		mocks.activeSession.set({ sessionId: 'open', isStreaming: false, activeTasks: [] });
		render(Sidebar, { props: sidebarProps });
		mocks.sessions.set([{ ...parked, parked_task_kind: null }, { ...open, parked_task_kind: null }]);
		await tick();
		expect(said('Parked chat')).toBe('New reply');
		expect(cardFrame('Parked chat').querySelector('.scard')?.classList.contains('fresh')).toBe(true);
		expect(said('Open chat')).not.toBe('New reply');
		expect(JSON.parse(localStorage.getItem('aihub_sidebarUnreadResults') ?? '{}')).toHaveProperty('parked');

		mocks.activeSession.set({ sessionId: 'parked', isStreaming: false, activeTasks: [] });
		await tick();
		expect(said('Parked chat')).not.toBe('New reply');
		expect(localStorage.getItem('aihub_sidebarUnreadResults')).toBeNull();
	});

	it('does not mark a result that arrived while the list was closed and unmounted', async () => {
		// A narrow window: the list is unmounted while the user watches the chat.
		const parked = session('parked', 'Parked chat', 'visible-project', true, false, { parked_task_kind: 'agent' });
		mocks.sessions.set([parked]);
		const first = render(Sidebar, { props: sidebarProps });
		expect(said('Parked chat')).toBe('Agents running');
		first.unmount();

		// It finishes in front of them, then they go back to another chat and reopen the list.
		mocks.sessions.set([{ ...parked, parked_task_kind: null }]);
		render(Sidebar, { props: sidebarProps });
		await tick();
		expect(said('Parked chat')).not.toBe('New reply');
		expect(localStorage.getItem('aihub_sidebarUnreadResults')).toBeNull();
	});

	it.each(['permission', 'question'] as const)('prioritizes %s attention over durable Monitor work', async (kind) => {
		mocks.sessions.set([session('monitor', 'Monitor chat', 'visible-project', true, false, { has_running_tasks: true, parked_task_kind: null })]);
		mocks.backgroundPermissions.set(new Map([['monitor', { count: 1, kind }]]));
		render(Sidebar, { props: sidebarProps });
		expect(said('Monitor chat')).toBe(kind === 'permission' ? 'Wants your approval' : 'Asked a question');
		mocks.backgroundPermissions.set(new Map());
		await tick();
		expect(said('Monitor chat')).toBe('Background work');
	});

	it.each([
		['agent', 'Agents running'],
		['shell', 'Command running'],
	])('keeps an unopened parked %s session parked until its marker clears', async (kind, word) => {
		const parked = session('parked', 'Parked chat', 'visible-project', true, false, { parked_task_kind: kind });
		mocks.sessions.set([parked]);
		render(Sidebar, { props: sidebarProps });
		expect(said('Parked chat')).toBe(word);

		mocks.sessions.set([{ ...parked, parked_task_kind: null }]);
		await tick();
		expect(said('Parked chat')).toBe('New reply');
	});

	it('says what a folded project\'s chats are doing, and in the headline', async () => {
		groupByProject();
		const named = { project_name: 'Visible Project' };
		mocks.sessions.set([
			session('parked', 'Parked chat', 'visible-project', true, false, { ...named, parked_task_kind: 'agent' }),
			session('asking', 'Asking chat', 'visible-project', true, false, named),
			// A second project, so the lane draws project headers.
			session('other', 'Other chat', 'hidden-project', true, false, { project_name: 'Hidden Project' }),
		]);
		mocks.backgroundPermissions.set(new Map([['asking', { count: 2, kind: 'permission' }]]));
		render(Sidebar, { props: sidebarProps });
		await tick();
		// Chats, not prompts: two prompts on one chat are one chat that needs you.
		expect(document.querySelector('[data-headline]')?.textContent).toBe('1 needs you, 1 working');
		const head = [...document.querySelectorAll<HTMLButtonElement>('[data-group="working"] .proj-head')]
			.find((el) => el.textContent?.includes('Visible Project'))!;
		expect(screen.queryByRole('img', { name: '1 waiting' })).toBeNull();
		await fireEvent.click(head);
		expect(screen.getByRole('img', { name: '1 waiting' })).toBeTruthy();
	});

	it('does not revive completed work from cached transcript or task state on selection', async () => {
		render(Sidebar, { props: sidebarProps });
		await tick();
		const before = vi.mocked(sessionTimestamp).mock.calls.length;
		for (const sessionId of ['active', 'settled', 'active']) {
			mocks.activeSession.set({ sessionId, isStreaming: true, activeTasks: [{ status: 'running' }] });
			await tick();
			expect(cardFrame('Active chat').textContent).toContain('Done');
			expect(cardFrame('Settled chat').textContent).not.toContain('Working');
		}
		expect(vi.mocked(sessionTimestamp).mock.calls.length).toBe(before);
		mocks.activeSession.set({ sessionId: 'active', isStreaming: true, optimisticStreaming: true, activeTasks: [] });
		await tick();
		expect(cardFrame('Active chat').textContent).toContain('Working');
		mocks.streamingSessions.set(new Set(['active']));
		mocks.activeSession.set({ sessionId: 'active', isStreaming: true, optimisticStreaming: false, activeTasks: [] });
		await tick();
		expect(cardFrame('Active chat').textContent).toContain('Working');
		mocks.streamingSessions.set(new Set());
		await tick();
		expect(cardFrame('Active chat').textContent).toContain('Done');
	});
});

describe('Sidebar streaming folds (R2)', () => {
	it('shows Compacting on a working chat that is not the open one', async () => {
		// The open chat is another one: this row only knows from the server's frames.
		mocks.activeSession.set({ sessionId: 'settled', isStreaming: false, activeTasks: [] });
		mocks.streamingSessions.set(new Set(['active']));
		render(Sidebar, { props: sidebarProps });
		await tick();
		expect(cardFrame('Active chat').textContent).toContain('Working');

		mocks.compactingSessions.set(new Set(['active']));
		await tick();
		expect(cardFrame('Active chat').textContent).toContain('Compacting');

		mocks.compactingSessions.set(new Set());
		await tick();
		expect(cardFrame('Active chat').textContent).toContain('Working');
		expect(cardFrame('Active chat').textContent).not.toContain('Compacting');
	});

	it('the open chat follows its own feed, not the server frames', async () => {
		// A frame said compacting, then the open chat's feed saw it end.
		mocks.activeSession.set({ sessionId: 'active', isStreaming: true, activeTasks: [], liveCompaction: null });
		mocks.streamingSessions.set(new Set(['active']));
		mocks.compactingSessions.set(new Set(['active']));
		render(Sidebar, { props: sidebarProps });
		await tick();
		expect(cardFrame('Active chat').textContent).not.toContain('Compacting');

		mocks.activeSession.set({
			sessionId: 'active', isStreaming: true, activeTasks: [], liveCompaction: { phase: 'running' },
		});
		mocks.compactingSessions.set(new Set());
		await tick();
		expect(cardFrame('Active chat').textContent).toContain('Compacting');
	});
});

describe('Sidebar Snoozed lane', () => {
	const NOW = Date.parse('2026-08-20T12:10:00Z');
	const inMin = (m: number) => new Date(NOW + m * 60_000).toISOString();
	const snoozed = (id: string, title: string, minutes: number) =>
		session(id, title, 'visible-project', false, false, { snoozed_until: inMin(minutes) });
	const snoozedIds = () => cardIds(document.querySelector('[data-group="snoozed"]') ?? document.createElement('div'));

	afterEach(() => vi.useRealTimers());

	it('sits between Active and Settled, soonest wake first, each row with its time', () => {
		vi.useFakeTimers({ toFake: ['Date'], now: NOW });
		mocks.sessions.set([
			session('active', 'Active chat', 'visible-project', true),
			snoozed('late', 'Late snooze', 300),
			snoozed('soon', 'Soon snooze', 30),
			session('settled', 'Settled chat', 'visible-project', false),
		]);
		render(Sidebar, sidebarProps);
		expect(sectLabels().map((l) => l.replace(/ \d+$/, ''))).toEqual(['Active', 'Snoozed', 'Settled']);
		expect(sectLabels()[1]).toBe('Snoozed 2');
		expect(snoozedIds()).toEqual(['soon', 'late']);
		expect(cardFrame('Soon snooze').textContent).toMatch(/until /);
		expect(cardIds(document.querySelector('[data-group="settled"]')!)).toEqual(['settled']);
	});

	it('is held at the foot of the list, straight above Settled', async () => {
		vi.useFakeTimers({ toFake: ['Date'], now: NOW });
		mocks.sessions.set([
			session('active', 'Active chat', 'visible-project', true),
			snoozed('soon', 'Soon snooze', 30),
			session('settled', 'Settled chat', 'visible-project', false),
		]);
		render(Sidebar, sidebarProps);
		const list = document.querySelector('.list')!;
		const feet = () => [...list.querySelectorAll(':scope > .foot')].map((foot) => foot.textContent?.trim());
		expect(feet()).toEqual(['Snoozed 1', 'Settled 1']);
		expect(list.classList).toContain('feet-shown');

		// The chat is in view, well above the Settled line, so one click closes the lane.
		vi.spyOn(list.querySelector('.settled-foot')!, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 500, 0, 40));
		await fireEvent.click(screen.getByRole('button', { name: /^Snoozed/ }));
		expect(snoozedIds()).toEqual([]);
		expect(list.querySelector('.snoozed-foot')!.nextElementSibling).toBe(list.querySelector('.settled-foot'));

		// With no settled chat it stands on the bar itself.
		mocks.sessions.set([snoozed('soon', 'Soon snooze', 30)]);
		await tick();
		expect(list.querySelector('.snoozed-foot')!.classList).not.toContain('lifted');
		// An empty Settled line would still draw its fade over the last snoozed chat.
		expect(list.querySelector('.settled-foot')).toBeNull();
		expect(list.classList).toContain('foot-shown');
		expect(list.classList).not.toContain('feet-shown');
	});

	it('moves a row back to Active on its own the moment its time passes', async () => {
		vi.useFakeTimers({ now: NOW });
		mocks.sessions.set([snoozed('soon', 'Soon snooze', 1), session('settled', 'Settled chat', 'visible-project', false)]);
		render(Sidebar, sidebarProps);
		expect(snoozedIds()).toEqual(['soon']);

		await vi.advanceTimersByTimeAsync(59_000);
		expect(snoozedIds()).toEqual(['soon']);
		await vi.advanceTimersByTimeAsync(2_000);
		expect(sectLabels().some((l) => l.startsWith('Snoozed'))).toBe(false);
		expect(cardIds(document.querySelector('[data-group="active"]')!)).toEqual(['soon']);
	});

	it('snoozes a row from its Snooze button through the picker', async () => {
		vi.useFakeTimers({ toFake: ['Date'], now: NOW });
		render(Sidebar, sidebarProps);
		await fireEvent.click(within(cardFrame('Active chat')).getByTitle('Snooze chat'));
		const picker = screen.getByRole('dialog', { name: 'Snooze chat' });
		await fireEvent.click(within(picker).getByRole('button', { name: /^Tomorrow, / }));
		const tomorrow = new Date(NOW);
		tomorrow.setDate(tomorrow.getDate() + 1);
		tomorrow.setHours(9, 0, 0, 0);
		expect(mocks.setSessionActive).toHaveBeenCalledWith('active', false, tomorrow.toISOString());
		expect(screen.queryByRole('dialog', { name: 'Snooze chat' })).toBeNull();
	});
});

// Each test renders the full sidebar and clicks through a multi-page run; the
// default 5 s budget is too tight when the whole suite shares the CPU.
describe('A click on the open Settled line', () => {
	const settledHead = () => screen.getByRole('button', { name: /^Settled/ });
	/** Lay the list out with its foot at 600px and `bottoms` for what matches; everything else is at 0. */
	function layOut(bottoms: Record<string, number>) {
		vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
			const at = this.matches('.list') ? 600 : Object.entries(bottoms).find(([selector]) => this.matches(selector))?.[1] ?? 0;
			return new DOMRect(0, at, 0, 0);
		});
		const scrollBy = vi.fn();
		Object.assign(document.querySelector('.list')!, { scrollBy });
		return scrollBy;
	}
	afterEach(() => vi.restoreAllMocks());

	it('closes it when a folded project shows, however far down the first chat lies', async () => {
		groupByProject();
		mocks.projects.set([{ id: 'alpha', name: 'alpha' }, { id: 'beta', name: 'Beta' }]);
		mocks.sessions.set([
			session('a1', 'Chat a1', 'alpha', false, false, { project_name: 'alpha' }),
			session('b1', 'Chat b1', 'beta', false, false, { project_name: 'Beta' }),
		]);
		render(Sidebar, sidebarProps);
		await fireEvent.click([...document.querySelectorAll('[data-group="settled"] .proj-head')].find((el) => el.textContent?.includes('alpha'))!);
		expect(cardIds(document.querySelector('[data-group="settled"]')!)).toEqual(['b1']);

		const scrollBy = layOut({ '.proj-head': 300, '[data-session-card]': 900 });
		await fireEvent.click(settledHead());
		expect(settledHead().getAttribute('aria-expanded')).toBe('false');
		expect(scrollBy).not.toHaveBeenCalled();
	});

	it('brings up the button for older chats when that is all it holds', async () => {
		mocks.sessions.set([session('active', 'Active chat', 'visible-project', true)]);
		mocks.sessionsHasMore.set(true);
		render(Sidebar, sidebarProps);
		expect(document.querySelector('[data-group="settled"]')).toBeNull();

		const scrollBy = layOut({ '.shelf': 900 });
		await fireEvent.click(settledHead());
		expect(settledHead().getAttribute('aria-expanded')).toBe('true');
		expect(scrollBy).toHaveBeenCalledOnce();

		layOut({ '.shelf': 500 });
		await fireEvent.click(settledHead());
		expect(settledHead().getAttribute('aria-expanded')).toBe('false');
	});
});

describe('Sidebar before the first session list arrives', () => {
	it('says it is loading, not "No chats yet", until a list commits', async () => {
		mocks.sessions.set([]);
		mocks.sessionListStatus.set('loading');
		render(Sidebar, { props: sidebarProps });

		expect(screen.getByRole('status').textContent).toContain('Loading chats');
		expect(screen.queryByText('No chats yet')).toBeNull();

		mocks.sessionListStatus.set('ready');
		await tick();
		expect(screen.getByText('No chats yet')).toBeTruthy();
		expect(screen.queryByText(/Loading chats/)).toBeNull();
	});

	it('says the list could not load, with a retry, when the first read fails', async () => {
		mocks.sessions.set([]);
		mocks.sessionListStatus.set('failed');
		render(Sidebar, { props: sidebarProps });

		// A polite, text-only status: the button is not part of what is announced.
		const status = screen.getByRole('status');
		expect(status.textContent?.trim()).toBe("Couldn't load your chats.");
		expect(within(status).queryByRole('button')).toBeNull();
		expect(screen.queryByRole('alert')).toBeNull();
		expect(screen.queryByText('No chats yet')).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
		expect(mocks.loadSessions).toHaveBeenCalledTimes(1);
	});

	it('keeps the focused retry button through a failed retry and ignores presses meanwhile', async () => {
		mocks.sessions.set([]);
		mocks.sessionListStatus.set('failed');
		let settle!: () => void;
		mocks.loadSessions.mockImplementationOnce(() => new Promise<void>((r) => { settle = r; }));
		render(Sidebar, { props: sidebarProps });

		const retry = screen.getByRole('button', { name: 'Try again' });
		retry.focus();
		await fireEvent.click(retry);
		await tick();
		expect(retry.isConnected).toBe(true);
		expect(document.activeElement).toBe(retry);
		expect(retry.getAttribute('aria-disabled')).toBe('true');
		await fireEvent.click(retry);
		expect(mocks.loadSessions).toHaveBeenCalledTimes(1);

		// The retry failed too: the same button, still focused, retries again.
		settle();
		await tick();
		await tick();
		expect(screen.getByRole('button', { name: 'Try again' })).toBe(retry);
		expect(document.activeElement).toBe(retry);
		expect(retry.getAttribute('aria-disabled')).toBe('false');
		await fireEvent.click(retry);
		expect(mocks.loadSessions).toHaveBeenCalledTimes(2);
	});

	it('shows rows that arrive before the list (a chat just created) instead of a hint', () => {
		mocks.sessionListStatus.set('loading');
		render(Sidebar, { props: sidebarProps });

		expect(screen.getByText('Active chat')).toBeTruthy();
		expect(screen.queryByText(/Loading chats/)).toBeNull();
	});
});

describe('Sidebar load-more shelf (W1)', { timeout: 20_000 }, () => {
	const older = (n: number, extra: Record<string, unknown> = {}) =>
		session(`old-${n}`, `Older chat ${n}`, 'visible-project', false, false, {
			updated_at: `2026-07-${String(10 + (n % 18)).padStart(2, '0')}T12:00:00Z`,
			...extra,
		});

	/** Make the mocked store append `rows` per call, ending after `pages`. */
	function serverPages(pages: unknown[][]) {
		let served = 0;
		mocks.loadMoreSessions.mockImplementation(async () => {
			const rows = pages[served++] ?? [];
			mocks.sessions.set([...(mocks.sessions.current as unknown[]), ...rows]);
			mocks.sessionsHasMore.set(served < pages.length);
			return true;
		});
	}

	const shelf = (name: RegExp) => screen.queryByRole('button', { name });
	/** Let a click's whole multi-page run finish (it awaits once per page). */
	const settle = async () => {
		await new Promise((done) => setTimeout(done, 0));
		await tick();
	};

	it('loads the next page, shows it, and goes away once the server has no more', async () => {
		mocks.sessionsHasMore.set(true);
		serverPages([[older(1), older(2)]]);
		render(Sidebar, { props: sidebarProps });

		await fireEvent.click(screen.getByRole('button', { name: /Load older sessions/ }));
		await settle();

		expect(mocks.loadMoreSessions).toHaveBeenCalledTimes(1);
		expect(screen.getByText('Older chat 1')).toBeTruthy();
		expect(shelf(/Load older sessions/)).toBeNull();
		// Nothing would collapse: three settled rows fit under the cap.
		expect(shelf(/Show fewer/)).toBeNull();
	});

	it('keeps paging past rows this list drops instead of leaving an endless button', async () => {
		// Pages of rows from a deleted project: nothing the sidebar can show.
		const gone = (n: number) => older(n, { project_id: 'deleted-project', project_name: null });
		mocks.sessionsHasMore.set(true);
		serverPages([[gone(1)], [gone(2)], [older(3)]]);
		render(Sidebar, { props: sidebarProps });

		await fireEvent.click(screen.getByRole('button', { name: /Load older sessions/ }));
		await settle();

		// One click walked to the first page with a visible row.
		expect(mocks.loadMoreSessions).toHaveBeenCalledTimes(3);
		expect(screen.getByText('Older chat 3')).toBeTruthy();
		expect(shelf(/Load older sessions/)).toBeNull();
		expect(shelf(/Show fewer/)).toBeNull();
	});

	it('stops after a bounded run of empty pages and never turns into "Show fewer"', async () => {
		mocks.sessionsHasMore.set(true);
		// The store reports more but every page adds nothing visible.
		mocks.loadMoreSessions.mockImplementation(async () => true);
		render(Sidebar, { props: sidebarProps });

		await fireEvent.click(screen.getByRole('button', { name: /Load older sessions/ }));
		await settle();

		expect(mocks.loadMoreSessions).toHaveBeenCalledTimes(5);
		expect(shelf(/Load older sessions/)).toBeTruthy();
		expect(shelf(/Show fewer/)).toBeNull();

		// Once the server runs out, the shelf leaves for good.
		mocks.sessionsHasMore.set(false);
		await tick();
		expect(shelf(/Load older sessions|Show fewer|more/)).toBeNull();
	});

	it('a page that times out ends the click after one read; the next click retries', async () => {
		// The store's append gives up at its deadline and reports it did not
		// advance; the cursor and has-more stay as they were.
		mocks.sessionsHasMore.set(true);
		let giveUp: (advanced: boolean) => void = () => {};
		mocks.loadMoreSessions.mockImplementation(() => new Promise<boolean>((done) => { giveUp = done; }));
		render(Sidebar, { props: sidebarProps });

		await fireEvent.click(screen.getByRole('button', { name: /Load older sessions/ }));
		await tick();
		expect(shelf(/Loading older sessions/)?.hasAttribute('disabled')).toBe(true);

		giveUp(false);
		await settle();

		// One read, not five against the same cursor, and the shelf is back.
		expect(mocks.loadMoreSessions).toHaveBeenCalledTimes(1);
		expect(shelf(/Loading older sessions/)).toBeNull();
		const retry = shelf(/Load older sessions/);
		expect(retry?.hasAttribute('disabled')).toBe(false);

		serverPages([[older(1)]]);
		await fireEvent.click(retry!);
		await settle();
		expect(mocks.loadMoreSessions).toHaveBeenCalledTimes(2);
		expect(screen.getByText('Older chat 1')).toBeTruthy();
	});

	it('a superseded or failed page part-way through a run stops the run there', async () => {
		const gone = (n: number) => older(n, { project_id: 'deleted-project', project_name: null });
		mocks.sessionsHasMore.set(true);
		// One empty-but-advancing page, then a page that did not advance.
		mocks.loadMoreSessions
			.mockImplementationOnce(async () => {
				mocks.sessions.set([...(mocks.sessions.current as unknown[]), gone(1)]);
				return true;
			})
			.mockImplementationOnce(async () => false);
		render(Sidebar, { props: sidebarProps });

		await fireEvent.click(screen.getByRole('button', { name: /Load older sessions/ }));
		await settle();

		expect(mocks.loadMoreSessions).toHaveBeenCalledTimes(2);
		expect(shelf(/Load older sessions/)).toBeTruthy();
		expect(shelf(/Show fewer/)).toBeNull();
	});
});

describe('Sidebar Check for updates (#1623)', () => {
	it('runs the check the page menu asks for', async () => {
		mocks.apiGet.mockResolvedValue({ allow_updates: true, update_all_workers: false, workers: [] });
		mocks.apiPost.mockResolvedValue({ results: [{ device_name: 'This worker', accepted: true, reason: 'Request queued' }] });
		const { component } = render(Sidebar, { props: { ...sidebarProps, isAdmin: true } });
		await vi.waitFor(() => expect(mocks.apiGet).toHaveBeenCalled());
		// The policy the answer carried is on the button by then.
		await new Promise((done) => setTimeout(done));
		component.checkForUpdates();
		await vi.waitFor(() =>
			expect(mocks.apiPost).toHaveBeenCalledWith('/settings/application-updates', { action: 'check' })
		);
	});
});

describe('The bar at the foot of the panel', () => {
	const bar = () => document.querySelector<HTMLElement>('[data-ask-bar]')!;
	const next = () => screen.queryByRole('button', { name: /^Next: Other chat/ });

	it('closes the filter on a press elsewhere, on focus elsewhere and when the page changes', async () => {
		const shown = () => document.querySelectorAll('.sheet.open').length;
		const elsewhere = document.body.appendChild(document.createElement('button'));
		onTestFinished(() => elsewhere.remove());
		render(Sidebar, { props: sidebarProps });
		await openFilter();
		expect(shown()).toBe(1);
		await fireEvent.pointerDown(elsewhere);
		expect(shown()).toBe(0);
		await openFilter();
		elsewhere.focus();
		await tick();
		expect(shown()).toBe(0);
		expect(document.activeElement).toBe(elsewhere);
		await openFilter();
		mocks.activeView.set({ type: 'notes' });
		await tick();
		expect(shown()).toBe(0);
	});

	it('starts a chat in the project the list is filtered to', async () => {
		sidebarProps.onNewSession.mockReset();
		mocks.setProject.mockReset();
		render(Sidebar, { props: sidebarProps });
		expect(bar().querySelector('[data-ask-words]')?.textContent).toBe('Ask anything');
		await openFilter();
		await fireEvent.click(filterOption('Visible Project'));
		expect(bar().querySelector('[data-ask-words]')?.textContent).toBe('Ask in Visible Project');
		await fireEvent.click(within(bar()).getByRole('button', { name: 'Ask in Visible Project' }));
		expect(sidebarProps.onNewSession).toHaveBeenCalledOnce();
		expect(mocks.setProject).toHaveBeenCalledExactlyOnceWith('visible-project', null, { user: true });
	});

	it('offers the next chat that needs the owner once the open one was dealt with', async () => {
		sidebarProps.onOpenSession.mockReset();
		const open = (extra: Record<string, unknown>) =>
			mocks.activeSession.set({ sessionId: 'active', isStreaming: false, activeTasks: [], messages: [], pendingPermissions: [], pendingQuestions: [], ...extra } as never);
		mocks.sessions.set([session('active', 'Active chat', null, true), session('other', 'Other chat', null, true)]);
		mocks.backgroundPermissions.set(new Map([['other', { count: 1, kind: 'permission' }]]));
		open({ pendingQuestions: [{ request_id: 'q1' }] });
		render(Sidebar, { props: sidebarProps });
		await tick();
		expect(next()).toBeNull();

		open({});
		await tick();
		// Above the bar, which keeps its own job.
		expect(bar().contains(next())).toBe(false);
		expect(within(bar()).getByRole('button', { name: 'Ask anything' })).toBeTruthy();
		await fireEvent.click(next()!);
		expect(sidebarProps.onOpenSession).toHaveBeenCalledExactlyOnceWith('other');

		await fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
		expect(next()).toBeNull();
	});
});

describe('Sidebar unified conversation history', () => {
	function fixture() {
		return [
			session('legacy', 'Legacy chat', 'visible-project', false),
			session('coded', 'Code chat', 'visible-project', false, false, { mode: 'code' }),
			session('chatty', 'Chat chat', null, false, false, { mode: 'chat' }),
			session('spoken', 'Voice chat', null, false, false, { mode: 'voice' }),
		];
	}
	it.each(['code', 'chat', 'voice'] as const)('keeps every historical conversation visible while %s is selected', (mode) => {
		appMode.set(mode);
		mocks.sessions.set(fixture());
		render(Sidebar, { props: sidebarProps });
		// Named projects come first, chats with no project after them.
		expect(cardIds()).toEqual(['legacy', 'coded', 'chatty', 'spoken']);
		expect(screen.getByRole('button', { name: /^Filter/ })).toBeTruthy();
	});
});

describe('The phone app’s home', () => {
	const press = (name: string | RegExp) => fireEvent.click(screen.getByRole('button', { name }));
	beforeEach(() => {
		platform.set('mobile');
		mocks.setProject.mockReset();
		sidebarProps.onNewSession.mockReset();
	});

	it('says how many chats need you and how many work', async () => {
		mocks.sessions.set([session('a', 'A chat', null, true), session('b', 'B chat', null, true)]);
		render(Sidebar, { props: sidebarProps });
		const headline = () => [...screen.getByRole('heading', { level: 1 }).children].map((n) => n.textContent);
		expect(headline()).toEqual(['All quiet']);
		mocks.streamingSessions.set(new Set(['b']));
		mocks.backgroundPermissions.set(new Map([['a', { count: 1, kind: 'question' as const }]]));
		await tick();
		expect(headline()).toEqual(['1 needs you', '1 working']);
		// Who waits first, then what works.
		expect(cardIds(document.querySelector('.list')!)).toEqual(['a', 'b']);
	});

	it('says "No chats yet" only once the list was read and is empty', async () => {
		mocks.sessions.set([]);
		mocks.sessionListStatus.set('loading');
		render(Sidebar, { props: sidebarProps });
		const headline = () => screen.getByRole('heading', { level: 1 }).textContent;
		expect(headline()).toBe('Chats');
		mocks.sessionListStatus.set('ready');
		await tick();
		expect(headline()).toBe('No chats yet');
	});

	it('starts "Ask anything" in the project the list is filtered to', async () => {
		mocks.sessions.set([session('a', 'A chat', 'visible-project', true), session('b', 'B chat', null, true)]);
		let bar!: () => { ask: () => void; askLabel: string };
		const homeBar = createRawSnippet<[ReturnType<typeof bar>]>((params) => {
			bar = params;
			return { render: () => '<i></i>' };
		});
		render(Sidebar, { props: { ...sidebarProps, homeBar } });
		await tick();
		expect(bar().askLabel).toBe('Ask anything');
		await press('Filter');
		await press('Visible Project');
		await tick();
		expect(bar().askLabel).toBe('Ask in Visible Project');
		bar().ask();
		expect(sidebarProps.onNewSession).toHaveBeenCalledOnce();
		expect(mocks.setProject).toHaveBeenCalledExactlyOnceWith('visible-project', null, { user: true });
	});

	it('says on a waiting row what it asks, with no project heading over it', async () => {
		mocks.backgroundPermissions.set(new Map([['active', { count: 1, kind: 'question' as const }]]));
		render(Sidebar, { props: sidebarProps });
		await tick();
		const lane = document.querySelector('[data-group="needs-you"]')!;
		expect(cardIds(lane)).toEqual(['active']);
		expect(lane.querySelector('.proj-head')).toBeNull();
		expect(cardFrame('Active chat').querySelector('.say')?.textContent).toBe('Asked a question');
		// A screen reader still hears where it belongs.
		expect(cardFrame('Active chat').querySelector('.details')?.textContent).toContain('Visible Project');
	});

	it('offers the other row actions for one selected chat only', async () => {
		mocks.sessions.set([session('a', 'A chat', null, true), session('b', 'B chat', null, true)]);
		render(Sidebar, { props: sidebarProps });
		vi.useFakeTimers();
		onTestFinished(() => { vi.useRealTimers(); });
		await fireEvent.pointerDown(cardFrame('A chat').querySelector('.scard')!, { pointerType: 'touch', pointerId: 1, isPrimary: true, button: 0, clientX: 10, clientY: 10 });
		await vi.advanceTimersByTimeAsync(900);
		await fireEvent.pointerUp(cardFrame('A chat').querySelector('.scard')!, { pointerType: 'touch', pointerId: 1, isPrimary: true, button: 0, clientX: 10, clientY: 10 });
		await tick();
		const sheet = screen.getByRole('dialog', { name: 'Chat actions' });
		expect(within(sheet).getAllByRole('button').map((n) => n.textContent?.trim() || n.getAttribute('aria-label')))
			.toEqual(['Close', 'Rename', 'Fork', 'Copy chat ID', 'Delete']);

		// Escape on the question asked over the sheet answers the question alone.
		await fireEvent.click(within(sheet).getByRole('button', { name: 'Delete' }));
		await fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
		await tick();
		expect(screen.queryByRole('dialog', { name: 'Delete chat' })).toBeNull();
		expect(screen.getByRole('dialog', { name: 'Chat actions' })).toBeTruthy();
	});

	it('ends the selection and its sheet when home is left with them up', async () => {
		mocks.sessions.set([session('a', 'A chat', null, true)]);
		const view = render(Sidebar, { props: { ...sidebarProps, drawerOpen: true } });
		vi.useFakeTimers();
		onTestFinished(() => { vi.useRealTimers(); });
		const card = cardFrame('A chat').querySelector('.scard')!;
		await fireEvent.pointerDown(card, { pointerType: 'touch', pointerId: 1, isPrimary: true, button: 0, clientX: 10, clientY: 10 });
		await vi.advanceTimersByTimeAsync(900);
		await fireEvent.pointerUp(card, { pointerType: 'touch', pointerId: 1, isPrimary: true, button: 0, clientX: 10, clientY: 10 });
		expect(document.querySelector('.col.selecting')).not.toBeNull();
		await tick();
		await view.rerender({ drawerOpen: false });
		expect(document.querySelector('.col.selecting')).toBeNull();
		await view.rerender({ drawerOpen: true });
		await vi.advanceTimersByTimeAsync(1000); // The sheet's way out.
		expect(document.querySelector('.col.selecting')).toBeNull();
		expect(screen.queryByRole('dialog', { name: 'Chat actions' })).toBeNull();
	});

	/** Hold the first of two chats until it lifts, then start to drag it. */
	async function dragFirstChat() {
		// As the phone's shell does: the list is an overlay there, so never "expanded".
		layout.setSidebarOverlay(true);
		mocks.sessions.set([session('a', 'A chat', null, true), session('b', 'B chat', null, true)]);
		const view = render(Sidebar, { props: { ...sidebarProps, drawerOpen: true } });
		vi.useFakeTimers();
		onTestFinished(() => { vi.useRealTimers(); });
		const card = cardFrame('A chat').querySelector('.scard')!;
		const finger = { pointerType: 'touch', pointerId: 1, isPrimary: true, button: 0, clientX: 10 };
		await fireEvent.pointerDown(card, { ...finger, clientY: 10 });
		await vi.advanceTimersByTimeAsync(900);
		await fireEvent.pointerMove(card, { ...finger, clientY: 30 });
		expect(cardFrame('A chat').classList.contains('moving')).toBe(true);
		return view;
	}

	it('keeps hold of a chat being dragged when the account’s settings are read again', async () => {
		await dragFirstChat();
		// About once a minute, and whenever the phone comes back online.
		mocks.adapters.get('layout')!.apply({ sidebarCollapsed: false, sidebarWidth: 320 });
		await tick();
		expect(cardFrame('A chat').classList.contains('moving')).toBe(true);
	});

	it('lets go of a chat being dragged when home is left', async () => {
		const view = await dragFirstChat();
		await view.rerender({ drawerOpen: false });
		await tick();
		expect(cardFrame('A chat').classList.contains('moving')).toBe(false);
	});

	it('offers a settled chat its way back in the actions sheet', async () => {
		mocks.sessions.set([session('a', 'A chat', null, false)]);
		sidebarGroups.set({ ...sidebarGroups.current, settled: false });
		render(Sidebar, { props: sidebarProps });
		const card = cardFrame('A chat').querySelector('.scard')!;
		vi.useFakeTimers();
		onTestFinished(() => { vi.useRealTimers(); });
		await fireEvent.pointerDown(card, { pointerType: 'touch', pointerId: 1, isPrimary: true, button: 0, clientX: 10, clientY: 10 });
		await vi.advanceTimersByTimeAsync(900);
		await fireEvent.pointerUp(card, { pointerType: 'touch', pointerId: 1, isPrimary: true, button: 0, clientX: 10, clientY: 10 });
		await tick();
		const names = within(screen.getByRole('dialog', { name: 'Chat actions' })).getAllByRole('button').map((n) => n.getAttribute('aria-label') ?? n.textContent?.trim());
		expect(names).toEqual(['Close', 'Move chat to Active', 'Rename', 'Fork', 'Copy chat ID', 'Delete']);
	});
});
