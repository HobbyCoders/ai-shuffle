/**
 * The worker a new chat runs on, by name on its page (#705; there since
 * 2026-12-27): the desktop's own picker, opened as a sheet. The other tests
 * stub it; this one renders it, so its hosted menu and its dropdown id are
 * checked end to end. The panel no longer has it.
 */
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/svelte';

const mocks = vi.hoisted(() => {
	function store<T>(initial: T) {
		let value = initial;
		const subscribers = new Set<(next: T) => void>();
		return {
			subscribe(run: (next: T) => void) {
				run(value);
				subscribers.add(run);
				return () => subscribers.delete(run);
			},
			get current() { return value; },
			set(next: T) {
				value = next;
				for (const run of subscribers) run(value);
			}
		};
	}
	return {
		worktrees: store([] as Array<Record<string, unknown>>),
		branches: store([{ name: 'main', current: true, remote: false }]),
		git: store({ projectId: 'repo', worktreeId: null as string | null, sessionId: null as string | null,
			hydrated: true, status: { is_git_repo: true } }),
		gitStatus: store({ current_branch: 'main', is_git_repo: true }),
		currentBranch: store({ name: 'main' }),
		listInstalls: vi.fn()
	};
});

vi.hoisted(() => {
	vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
	vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404, json: async () => ({}) }));
});

vi.mock('$lib/api/installs', () => ({
	listInstalls: mocks.listInstalls,
	getClusterGitState: vi.fn().mockResolvedValue(null)
}));
vi.mock('$lib/stores/git.svelte', () => ({
	worktrees: mocks.worktrees,
	branches: mocks.branches,
	currentBranch: mocks.currentBranch,
	gitStatus: mocks.gitStatus,
	git: {
		...mocks.git,
		get current() { return mocks.git.current; },
		loadWorktrees: vi.fn().mockResolvedValue(undefined),
		loadBranches: vi.fn().mockResolvedValue(undefined),
		refreshStatus: vi.fn()
	}
}));
vi.mock('$lib/components/chat/ProfileSelector.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/WorkspaceFolderSelector.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/BranchSelector.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/git/CreateBranchModal.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/RunningTasksList.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/ContextUsageBar.svelte', () => import('./test-fixtures/ContextUsageBarStub.svelte'));

import PanelAndSheet from './test-fixtures/PanelAndSheet.svelte';
import { activeSession } from '$lib/stores/active-session';
import { resetWorkerPresence } from '$lib/stores/worker-presence';

afterAll(() => vi.unstubAllGlobals());
beforeEach(() => {
	Object.assign(activeSession.current, { sessionId: null, mode: 'code', project: 'repo', projectV2Id: null, messages: [], activeTasks: [] });
	activeSession.setDeviceIntent(null);
	activeSession.setWorktreeIntent('local');
	mocks.listInstalls.mockResolvedValue({ installs: [
		{ id: 'self', is_self: true, online: true, device_name: 'DesktopWorker' },
		{ id: 'unraid', is_self: false, online: true, device_name: 'ServerWorker', base_url: 'https://unraid.test' }
	] });
});
afterEach(() => {
	cleanup();
	resetWorkerPresence();
	activeSession.setDeviceIntent(null);
	document.querySelectorAll('.mcp-portal').forEach((n) => n.remove());
});

describe('Runs on for a new chat', () => {
	it('opens the worker picker as a sheet, and a pick sets the worker and closes it', async () => {
		render(PanelAndSheet, { props: { newChat: true, page: true, open: false } });
		const page = document.querySelector<HTMLElement>('.where')!;
		const sheet = document.querySelector<HTMLElement>('.mcp')!;
		await fireEvent.click(await within(page).findByRole('button', { name: /DesktopWorker/ }));
		const runsOn = sheet.querySelector<HTMLElement>('[data-page="runner"]')!;
		await waitFor(() => expect(sheet.getAttribute('aria-label')).toBe('Runs on'));
		expect(page.querySelector('[role="menu"]')).toBeNull();
		expect(document.querySelector('.composer-panel')).toBeNull();
		await fireEvent.click(await within(runsOn).findByRole('menuitemradio', { name: /ServerWorker/ }));
		expect(activeSession.current.deviceIntent).toEqual({ id: 'unraid', name: 'ServerWorker' });
		await waitFor(() => expect(sheet.getAttribute('aria-hidden')).toBe('true'));
		// The list stays while the sheet slides out, then goes.
		await waitFor(() => expect(document.querySelector('[role="menu"]')).toBeNull(), { timeout: 1500 });
		expect(within(page).getByRole('button', { name: /ServerWorker/ })).toBeTruthy();
	});
});
