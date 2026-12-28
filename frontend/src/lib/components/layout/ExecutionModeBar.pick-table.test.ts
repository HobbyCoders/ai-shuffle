/**
 * A new chat's checkout after any two picks, and after leaving and coming back
 * between or behind them: what the page says is what the request carries. The
 * page is the real branch control, the request what the real store and sender
 * put on the wire; only Git, the catalog, the network and the socket stand in.
 */
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => {
	const store = <T,>(value: T) => ({ subscribe(run: (next: T) => void) { run(value); return () => {}; }, get current() { return value; } });
	return {
		git: { projectId: null as string | null, worktreeId: null, sessionId: null, hydrated: true, stale: false, status: { is_git_repo: true, default_branch: 'main' } },
		gitListeners: new Set<(state: unknown) => void>(),
		empty: store([]), branch: store({ name: 'main' }),
		catalog: { projects: [{ id: 'a' }, { id: 'b' }], profiles: [], sessions: [],
			clusterProjects: ['a', 'b'].map(id => ({ local_project_id: id, project_v2_id: `shared-${id}` })) },
		frames: [] as Record<string, unknown>[],
	};
});
vi.mock('$lib/stores/git.svelte', () => ({ worktrees: mocks.empty, branches: mocks.empty, currentBranch: mocks.branch, git: {
	get current() { return mocks.git; },
	subscribe(run: (state: unknown) => void) { mocks.gitListeners.add(run); run(mocks.git); return () => mocks.gitListeners.delete(run); },
	loadWorktrees: vi.fn(async () => {}), loadBranches: vi.fn(async () => {}),
} }));
vi.mock('$lib/stores/app-data.svelte', () => ({ appData: { get current() { return mocks.catalog; }, projectCatalogLoaded: true,
	loadSessions: vi.fn(), loadApiUserSessions: vi.fn(), subscribe: (run: (value: unknown) => void) => { run(mocks.catalog); return () => {}; } },
	projects: mocks.empty, clusterProjects: mocks.empty, profiles: mocks.empty, sessions: mocks.empty }));
vi.mock('$lib/api/installs', () => ({ listInstalls: vi.fn(async () => ({ installs: [] })), getClusterGitState: vi.fn(async () => null) }));
vi.mock('$lib/api/git', async (original) => ({ ...await original<object>(), generateBranchNameLocal: () => 'made/from-words' }));
vi.mock('$lib/stores/session/ws-connection', () => ({ createWsConnection: () => ({
	activate: vi.fn(), connect: vi.fn(), disconnect: vi.fn(), isConnected: () => true,
	send: (frame: Record<string, unknown>) => { mocks.frames.push(frame); return true; },
	resetLastMessageTime: vi.fn(), resetReconnectAttempts: vi.fn(), destroy: vi.fn(),
}) }));

import type { CheckoutPick } from '$lib/stores/session/draft-checkout';
import type { Component } from 'svelte';

const PEER = { id: 'peer', name: 'Other worker' };
const ROW = { id: 'wt-7', branch: 'old/here' };
const words = JSON.stringify({ type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text: 'fix it' }] }] });

let active: (typeof import('$lib/stores/active-session'))['activeSession'];
let prefs: (typeof import('$lib/stores/composer-preferences'))['composerPreferences'];
let Bar: Component<Record<string, unknown>>;
let ui: typeof import('@testing-library/svelte');
const answer = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

async function openPage() {
	ui?.cleanup();
	vi.resetModules();
	mocks.gitListeners.clear();
	active = (await import('$lib/stores/active-session')).activeSession;
	prefs = (await import('$lib/stores/composer-preferences')).composerPreferences;
	ui = await import('@testing-library/svelte');
	Bar = (await import('./ExecutionModeBar.svelte')).default as unknown as Component<Record<string, unknown>>;
}
function project(id: string) {
	mocks.git = { ...mocks.git, projectId: id };
	active.setProject(id, `shared-${id}`, { user: true });
	for (const listener of mocks.gitListeners) listener(mocks.git);
}

/** Every kind of pick. `theirs` is made as the app makes it: another worker's row, saved for this shared project. */
const picks: Record<string, () => void> = {
	off: () => active.setWorktreeIntent('local'),
	auto: () => active.setCheckout({ kind: 'auto', from: 'develop' }),
	'new branch': () => active.setCheckout({ kind: 'branch', branch: 'topic/new', create: true }),
	'existing branch': () => active.setCheckout({ kind: 'branch', branch: 'feature' }),
	row: () => active.setCheckout({ kind: 'row', ...ROW }),
	theirs: () => {
		const place = { projectId: 'a', projectV2Id: 'shared-a' };
		prefs.rememberWorktreeIntent(place, 'worktree');
		prefs.rememberCheckout(place, { kind: 'existing', projectId: 'their-clone', projectV2Id: 'shared-a', worktreeId: 'wt-theirs', branch: 'old/theirs' });
		project('b'); project('a');
	},
};
type Kind = keyof typeof picks;
type Step = 'nothing' | 'worker' | 'worker picked in another project' | 'worker and back' | 'project and back' | 'off and on' | 'off, on, project and back' | 'reload';
const steps: Record<Step, () => void | Promise<void>> = {
	nothing: () => {},
	worker: () => active.setDeviceIntent(PEER),
	'worker picked in another project': () => { project('b'); active.setDeviceIntent(PEER); project('a'); },
	'worker and back': () => { active.setDeviceIntent(PEER); active.setDeviceIntent(null); },
	'project and back': () => { project('b'); project('a'); },
	'off and on': () => { active.setWorktreeIntent('local'); active.setWorktreeIntent('worktree'); },
	'off, on, project and back': async () => { await steps['off and on'](); await steps['project and back'](); },
	reload: async () => {
		await openPage();
		await active.init();
		for (const listener of mocks.gitListeners) listener(mocks.git);
	},
};

type Place = { worktree: false } | { worktree: true; branch: string; words: string };
const onBranch = (branch: string, words: string): Place => ({ worktree: true, branch, words });

/** What must be picked now, told from the picks alone. */
function wanted(last: Kind, step: Step): Place {
	const moved = step.startsWith('worker');
	if (step.startsWith('off')) return onBranch('new', 'Use a new worktree');
	switch (last) {
		case 'off': return { worktree: false };
		case 'auto': return onBranch('new', 'Use a new worktree');
		case 'new branch': return onBranch('topic/new', 'Use a new worktree');
		case 'existing branch': return onBranch('feature', 'Use a worktree');
		// Another worker does not have the row: the branch it is on goes along.
		case 'row': return onBranch(ROW.branch, moved ? 'Use a worktree' : 'Use its worktree');
		default: return onBranch('old/theirs', moved ? 'Use a worktree' : 'nowhere');
	}
}

/** What the page says. */
async function said(): Promise<Place & { from?: string }> {
	const view = ui.render(Bar, { variant: 'line' });
	const fork = view.getByRole('checkbox', { name: /^Use .*worktree$/ });
	if (fork.getAttribute('aria-checked') !== 'true') return { worktree: false };
	const label = view.getByRole('button', { name: /^Worktree branch: / }).getAttribute('aria-label')!.replace('Worktree branch: ', '');
	const from = /^a new branch from (.+)$/.exec(label)?.[1];
	return { worktree: true, branch: from ? 'new' : label, words: fork.textContent!.trim(), ...(from ? { from } : {}) };
}

/** What the request carries, in the page's words; its worker and base besides. */
async function sent() {
	const requests: Record<string, unknown>[] = [];
	mocks.frames.length = 0;
	vi.mocked(fetch).mockImplementation(async (url, init) => {
		if (!String(url).includes('/sessions')) return answer({});
		if (init?.method === 'POST') requests.push({ url: String(url), ...JSON.parse(String(init.body)) });
		return answer({ detail: 'refused' }, 403);
	});
	const accepted = await active.sendMessage('fix it');
	const frames = mocks.frames.filter(frame => frame.type === 'query');
	expect(requests.length + frames.length).toBe(accepted || requests.length ? 1 : 0);
	const worker = (requests[0] ?? frames[0])?.target_instance_id ?? null;
	if (requests.length) {
		const { url, branch_name, create_new_branch, base_branch } = requests[0];
		expect(url).toContain('/sessions/with-worktree');
		const named = !String(branch_name).startsWith('made/');
		return { worker, base: base_branch, place: onBranch(named ? String(branch_name) : 'new', create_new_branch ? 'Use a new worktree' : 'Use a worktree') };
	}
	if (!frames.length) return { worker, place: null };
	const row = frames[0].run_in_worktree;
	expect([undefined, ROW.id]).toContain(row);
	return { worker, place: row ? onBranch(ROW.branch, 'Use its worktree') : { worktree: false } as Place };
}

async function check(last: Kind, step: Step) {
	const want = wanted(last, step);
	const page = await said();
	const { from, ...place } = page as { from?: string } & Place;
	const worker = active.current.deviceIntent?.id ?? null;
	const request = await sent();
	if (want.worktree && want.words === 'nowhere') {
		// Not here: the page names it and promises nothing, and nothing goes out.
		expect(place).toEqual({ ...want, words: 'Use a worktree' });
		expect(request.place).toBeNull();
		expect(active.current.worktreeError).toBeTruthy();
		return;
	}
	expect(place).toEqual(want);
	expect(request.place).toEqual(place);
	expect(request.worker).toBe(worker);
	if (from) expect(request.base ?? 'main').toBe(from);
}

const realFetch = globalThis.fetch;
beforeEach(async () => {
	localStorage.clear();
	sessionStorage.clear();
	vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
	globalThis.fetch = vi.fn(async () => answer({}));
	await openPage();
	active.newChat();
	active.setProfile('claude-code');
	project('a');
	active.setDraft(words);
});
afterEach(() => ui.cleanup());
afterAll(() => { globalThis.fetch = realFetch; });

const kinds = Object.keys(picks);
const pairs = kinds.flatMap(first => kinds.map(second => [first, second] as const));
const pick: CheckoutPick['kind'][] = ['off', 'auto', 'branch', 'row', 'unavailable'];

describe.each(Object.keys(steps) as Step[])('two picks, then %s', step => {
	it.each(pairs)('%s, then %s', async (first, second) => {
		picks[first]();
		picks[second]();
		await steps[step]();
		await check(second, step);
	});
});

describe.each(Object.keys(steps).filter(step => step !== 'nothing') as Step[])('%s between two picks', step => {
	it.each(pairs)('%s, then %s', async (first, second) => {
		picks[first]();
		await steps[step]();
		active.setDeviceIntent(null);
		picks[second]();
		await check(second, 'nothing');
	});
});

it('covers every kind of pick', () => {
	const seen = new Set<string>();
	return import('$lib/stores/session/draft-checkout').then(({ pickOf }) => {
		for (const kind of kinds) { picks[kind](); seen.add(pickOf(active.current).kind); }
		expect([...seen].sort()).toEqual([...pick].sort());
	});
});
