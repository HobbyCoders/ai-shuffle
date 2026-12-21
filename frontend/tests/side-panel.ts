import { mount } from 'svelte';
import '@fontsource-variable/inter';
import '../src/app.css';

// The real Sidebar against a controlled local transport: no request leaves the
// page. `?ui=mobile` renders the phone shell's panel (the drawer content).
const params = new URLSearchParams(location.search);
const phone = params.get('ui') === 'mobile';
// `?older=1`: the server also holds older history behind the first page:
// settled chats, a long run of migrated history, a page and
// a half of chats from a deleted project (the sidebar drops them), and a last
// few settled ones. Exercises the "Load older sessions" shelf.
const olderHistory = params.get('older') === '1';

declare global {
	interface Window {
		fixture: { updateRequests: unknown[]; patches: { id: string; body: unknown }[]; cursorRequests: string[] };
	}
}
window.fixture = { updateRequests: [], patches: [], cursorRequests: [] };

const hour = 3_600_000;
const day = 24 * hour;
const now = Date.now();
const iso = (ago: number) => new Date(now - ago).toISOString();
let rows: Record<string, unknown>[] = [
	['a1', 'Redesign the mobile side panel', 'shuffle', true, 0.1 * hour, { worktree_branch: 'feat/side-panel', pr_state: 'open', pr_number: 1690 }],
	['a2', 'Fix the update check on desktop', 'shuffle', true, 2 * hour, {}],
	['a3', 'Draft the release notes for 0.8.23', 'notes', true, 5 * hour, {}],
	['s1', 'Why does compaction thrash on long turns?', 'shuffle', false, 3 * hour, {}],
	['s2', 'Postgres pool exhaustion repro', 'shuffle', false, 9 * hour, { is_remote: true, instance_id: 'laptop', device_name: 'Laptop' }],
	['s3', 'Rename the build tab', 'shuffle', false, 1.2 * day, {}],
	['s4', 'Weekly grocery list', null, false, 1.5 * day, { mode: 'chat' }],
	['s5', 'Play Console internal track upload', 'notes', false, 3 * day, {}],
	['s6', 'Sketch a settings page with fewer toggles', 'shuffle', false, 8 * day, {}],
].map(([id, title, project, active, ago, extra]) => ({
	id, title, profile_id: 'default', project_id: project,
	project_name: project === 'shuffle' ? 'ai-shuffle' : project === 'notes' ? 'notes' : null,
	status: 'idle', is_active: active, total_cost_usd: 0, total_tokens_in: 0, total_tokens_out: 0,
	turn_count: 3, tags: [], work_ms: Math.round(((ago as number) % 7 + 1) * 97_000), created_at: iso((ago as number) + hour), updated_at: iso(ago as number),
	is_remote: false, mode: 'code', ...(extra as object),
}));
// `?states=1`: one chat in every state a row can show, across two projects
// and two workers, with one result nobody has opened. A local chat cannot be
// made to stream from here, so the running ones belong to another worker,
// whose reported state the row reads directly.
if (params.get('states') === '1') {
	const minute = 60_000;
	const base = rows[1];
	const laptop = { is_remote: true, instance_id: 'laptop', device_name: 'Laptop' };
	rows = [
		['w1', 'Iterate on the side panel states', 'shuffle', 2 * minute, { ...laptop, remote_runtime_state: 'working', work_started_at: iso(4 * minute), worktree_branch: 'feat/side-panel-states' }],
		['w2', 'Audit the phone swipe gestures', 'shuffle', 14 * minute, { parked_task_kind: 'agent', has_running_tasks: true, work_started_at: iso(14 * minute), worktree_branch: 'fix/swipe-arm' }],
		['w3', 'Run the preview for the notes app', 'notes', 9 * minute, { parked_task_kind: 'shell', has_running_tasks: true, work_started_at: iso(9 * minute) }],
		['w4', 'Rebuild the usage report', 'notes', minute, { start_queued: true }],
		['n1', 'Release the nightly build', 'shuffle', 6 * minute, { ...laptop, remote_runtime_state: 'permission', work_started_at: iso(6 * minute), worktree_branch: 'chore/nightly' }],
		['n2', 'Pick a base branch for the migration', 'shuffle', 3 * minute, { ...laptop, remote_runtime_state: 'question', work_started_at: iso(8 * minute) }],
		['n3', 'Nightly smoke on the lab worker', 'notes', 9 * minute, { last_turn_failed: true }],
		['d1', 'Refactor the lane placement rules', 'shuffle', 12 * minute, { worktree_branch: 'feat/lane-rules', pr_state: 'open', pr_number: 2344 }],
		['d2', 'Clean up stale worktrees', 'shuffle', 3 * hour, { worktree_branch: 'chore/stale-worktrees', pr_state: 'open', pr_number: 2349 }],
		['d3', 'Summarise the support inbox', null, 19 * hour, { mode: 'chat' }],
		['p1', 'Audit the session store', 'shuffle', hour, { last_turn_stopped: true, worktree_branch: 'feat/session-audit' }],
		['o1', 'Migrate the lab database', 'notes', 2 * hour, { ...laptop, remote_runtime_state: 'offline' }],
		['z1', 'Reply to the pricing thread', 'notes', day, { is_active: false, snoozed_until: new Date(now + 3 * hour).toISOString() }],
		['s1', 'Apply usage limits to watches', 'shuffle', 1.1 * day, { is_active: false, worktree_branch: 'fix/usage-limits', pr_state: 'merged', pr_number: 2343 }],
		['s2', 'Sketch a settings page with fewer toggles', 'shuffle', 40 * day, { is_active: false }],
	].map(([id, title, project, ago, extra]) => ({
		...base, id, title, project_id: project,
		project_name: project === 'shuffle' ? 'ai-shuffle' : project === 'notes' ? 'notes' : null,
		is_active: true, work_ms: 754_000, created_at: iso((ago as number) + hour), updated_at: iso(ago as number),
		...(extra as object),
	}));
	localStorage.setItem('aihub_sidebarUnreadResults', JSON.stringify({ d1: now }));
}
const olderRows: Record<string, unknown>[] = olderHistory
	? [
		...Array.from({ length: 90 }, (_, i) => ({ id: `older${i}`, title: `Older settled chat ${i + 1}`, status: 'idle', project: 'shuffle' })),
		...Array.from({ length: 150 }, (_, i) => ({ id: `ar${i}`, title: `Migrated settled chat ${i + 1}`, status: 'active', project: 'shuffle' })),
		...Array.from({ length: 150 }, (_, i) => ({ id: `gone${i}`, title: `Deleted project chat ${i + 1}`, status: 'idle', project: 'deleted' })),
		...Array.from({ length: 3 }, (_, i) => ({ id: `oldest${i}`, title: `Oldest settled chat ${i + 1}`, status: 'idle', project: 'notes' })),
	].map(({ id, title, status, project }, i) => ({
		...rows[rows.length - 1], id, title, status, is_active: false,
		project_id: project, project_name: project === 'shuffle' ? 'ai-shuffle' : project,
		created_at: iso(10 * day + i * hour + hour), updated_at: iso(10 * day + i * hour),
	}))
	: [];

/** Keyset paging over the fixture rows, honouring the sidebar's filters. */
function cursorPage(url: URL) {
	window.fixture.cursorRequests.push(url.search);
	let pool = [...rows, ...olderRows];
	const membership = url.searchParams.get('membership');
	if (membership) pool = pool.filter((r) => Boolean(r.is_active) === (membership === 'active'));
	if (url.searchParams.get('active_only') === 'true') pool = pool.filter((r) => r.is_active);
	if (!olderHistory) return { items: pool, has_more: false, next_cursor: null, next_cursor_id: null };
	const limit = Number(url.searchParams.get('limit') || 50);
	const start = Number(url.searchParams.get('cursor') || 0);
	const items = pool.slice(start, start + limit);
	const hasMore = start + limit < pool.length;
	return {
		items,
		has_more: hasMore,
		next_cursor: hasMore ? String(start + limit) : null,
		next_cursor_id: hasMore ? String(items[items.length - 1].id) : null,
	};
}
const projects = [
	{ id: 'shuffle', name: 'ai-shuffle' },
	{ id: 'notes', name: 'notes' },
];

window.fetch = async (input, init) => {
	const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url, location.href);
	const path = url.pathname.replace(/^\/api\/v1/, '');
	let body: unknown = {};
	let status = 200;
	const active = path.match(/^\/sessions\/([^/]+)\/active$/);
	if (active && init?.method === 'PATCH') {
		const request = JSON.parse(String(init.body));
		window.fixture.patches.push({ id: active[1], body: request });
		const row = rows.find((r) => r.id === active[1])!;
		row.is_active = request.archived ? false : request.is_active;
		if (row.status === 'archived') row.status = 'active';
		body = row;
	} else if (path === '/sessions/count') {
		const membership = url.searchParams.get('membership');
		body = { total: [...rows, ...olderRows].filter((r) => !membership || Boolean(r.is_active) === (membership === 'active')).length };
	} else if (path.startsWith('/sessions/cursor')) body = cursorPage(url);
	else if (path === '/sessions') body = rows;
	else if (path === '/projects') body = projects;
	else if (path.startsWith('/owner/agents')) body = [];
	else if (path === '/settings/application-updates/workers') body = { allow_updates: true, update_all_workers: false, workers: [] };
	else if (path === '/settings/application-updates' && init?.method === 'POST') {
		window.fixture.updateRequests.push(JSON.parse(String(init.body)));
		body = { results: [{ device_name: 'This worker', accepted: true, reason: 'Check requested' }] };
	} else if (path.includes('/notifications')) body = { notifications: [], total: 0 };
	else if (path.includes('/preferences')) status = 404;
	return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
};
class LocalSocket {
	static OPEN = 1; static CLOSED = 3; readyState = 1;
	send() {} close() {} addEventListener() {} removeEventListener() {}
}
window.WebSocket = LocalSocket as unknown as typeof WebSocket;
window.EventSource = LocalSocket as unknown as typeof EventSource;

const { platform } = await import('../src/lib/stores/platform.svelte');
if (phone) platform.set('mobile');
await import('../src/lib/stores/active-session');
const [{ appData }, { default: Fixture }] = await Promise.all([
	import('../src/lib/stores/app-data.svelte'),
	import('./SidePanelFixture.svelte'),
]);
Object.assign(appData.current, { sessions: rows.map((r) => ({ ...r })), projects, clusterProjects: [] });
// The older-history mode needs the store's real cursor state, so it loads the
// first page the way the app does on boot.
if (olderHistory) await appData.loadSessions(null);
mount(Fixture, { target: document.getElementById('app')!, props: { phone } });
