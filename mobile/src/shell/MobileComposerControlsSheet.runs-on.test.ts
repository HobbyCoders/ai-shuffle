/**
 * "Runs on" in the phone's Setup sheet (#1816) moves this chat with the
 * busy rule from #1819: an idle chat moves now; a running or parked one
 * queues "Move when this turn ends", which can be cancelled. The row is the
 * shared ContextPillBar selector, so the rule is the one the desktop uses;
 * its menu opens as the sheet's own "Runs on" page.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { writable } from 'svelte/store';
import MobileComposerControlsSheet from '$lib/components/chat/phone/MobileComposerControlsSheet.svelte';
import { git } from '$lib/stores/git.svelte';
import { getQueuedMove, queueMove, cancelQueuedMove, moveSession } from '$lib/api/sessions';
import { isAdmin } from '$lib/stores/auth.svelte';

const { session, appSessions, listInstallsMock } = vi.hoisted(() => ({
	session: { store: null as any },
	appSessions: { store: null as any },
	listInstallsMock: vi.fn()
}));
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	session.store = writable({});
	return { activeSession: session.store, streamingSessions: writable(new Set<string>()) };
});
vi.mock('$lib/stores/app-data.svelte', () => {
	const sessions = writable([]);
	appSessions.store = sessions;
	return {
		projects: writable([{ id: 'project', name: 'ai-shuffle' }]),
		clusterProjects: writable([]),
		sessions,
		appData: { loadSessions: vi.fn() }
	};
});
vi.mock('$lib/stores/auth.svelte', () => ({ githubAuthenticated: writable(false), sourceControlAuthenticated: writable(false), isAuthenticated: writable(true), isAdmin: writable(true) }));
vi.mock('$lib/stores/git.svelte', () => ({
	gitStatus: writable({ current_branch: 'main' }),
	git: writable({ projectId: 'project', sessionId: 'chat-1', worktreeId: null, hydrated: true, status: { is_git_repo: true } })
}));
vi.mock('$lib/components/chat/ProfileSelector.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/WorkspaceFolderSelector.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/BranchSelector.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/layout/ExecutionModeBar.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/git/CreateBranchModal.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/RunningTasksList.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/ContextUsageBar.svelte', () => import('./test-fixtures/ContextUsageBarStub.svelte'));
vi.mock('$lib/api/installs', () => ({
	listInstalls: listInstallsMock,
	getClusterGitState: vi.fn().mockResolvedValue({ project_v2_id: 'pv2', installs: [{ id: 'unraid', online: true, eligible: true }] })
}));
vi.mock('$lib/api/sessions', () => ({
	adoptSession: vi.fn(), moveSession: vi.fn(),
	getQueuedMove: vi.fn(), queueMove: vi.fn(), cancelQueuedMove: vi.fn()
}));

afterEach(() => {
	cleanup();
	(git as any).set({ projectId: 'project', sessionId: 'chat-1', worktreeId: null, hydrated: true, status: { is_git_repo: true } });
	vi.mocked(getQueuedMove).mockReset();
	vi.mocked(queueMove).mockReset();
	vi.mocked(cancelQueuedMove).mockReset();
	vi.mocked(moveSession).mockReset();
	(isAdmin as any).set(true);
	document.querySelectorAll('.mcp-portal').forEach((n) => n.remove());
});

function props() {
	return {
		open: true, onClose: vi.fn(), onOpenChange: vi.fn(),
		modelOptions: [], modelValue: 'opus', modelLabel: 'Opus', onModelSelect: vi.fn(),
		contextChoice: 'standard' as const, onContextChoiceSelect: vi.fn(),
		effortOptions: [], effortValue: null, onEffortSelect: vi.fn(),
		permissionOptions: [{ value: 'default', label: 'Ask', description: '' }], permissionValue: 'default', onPermissionSelect: vi.fn(),
		showSetup: true
	};
}

function savedChat(row: Record<string, unknown> = {}) {
	session.store.set({
		sessionId: 'chat-1', title: 'Linux install guide', mode: 'code', project: 'project', projectV2Id: 'pv2',
		messages: [{ role: 'user', content: 'How do I install on Linux?' }], activeTasks: [],
		worktreeIntent: 'worktree', worktreeId: null, worktreeBranch: null, selectedWorktreeBranch: null, isCreatingWorktree: false
	});
	appSessions.store.set([{ id: 'chat-1', project_v2_id: 'pv2', instance_id: 'desktopworker', is_remote: false, controllable: true, ...row }]);
	listInstallsMock.mockResolvedValue({ installs: [
		{ id: 'desktopworker', is_self: true, online: true, device_name: 'DesktopWorker' },
		{ id: 'unraid', is_self: false, online: true, device_name: 'ServerWorker', base_url: 'https://unraid.test' }
	] });
}

/** Open the saved chat's Move menu as the sheet's page; returns the panel and that page. */
async function openMoveMenu() {
	render(MobileComposerControlsSheet, { props: props() });
	const panel = document.querySelector<HTMLElement>('.mcp')!;
	await fireEvent.click(within(panel).getByRole('button', { name: 'More' }));
	const tile = await within(panel).findByRole('button', { name: /^Runner:/ });
	// The row reads "Runs on" beside the worker, a label the panel draws.
	expect(panel.querySelector('.mcp-setup .ctx-chip.runner')).toBe(tile);
	await fireEvent.click(tile);
	// The move menu opens as the sheet's own page, not under the row.
	const runsOn = panel.querySelector<HTMLElement>('[data-page="runner"]')!;
	const worker = await within(runsOn).findByRole('menuitemradio', { name: 'ServerWorker' });
	await waitFor(() => expect(panel.getAttribute('aria-label')).toBe('Move to another worker'));
	expect(runsOn.classList.contains('active')).toBe(true);
	return { panel, runsOn, worker };
}

async function openRunsOn(busy: { running: boolean; tasks: string[] }) {
	savedChat();
	vi.mocked(getQueuedMove).mockResolvedValue({ busy, pending: null });
	const { panel, worker } = await openMoveMenu();
	await fireEvent.click(worker);
	return panel;
}

describe('Move to another worker on the phone (#645)', () => {
	it('moves a no-project chat with the same API, without the commit dialog', async () => {
		session.store.set({ sessionId: 'chat-1', mode: 'chat', project: null, projectV2Id: null, messages: [], activeTasks: [] });
		appSessions.store.set([{ id: 'chat-1', instance_id: 'desktopworker', is_remote: false, controllable: true }]);
		listInstallsMock.mockResolvedValue({ installs: [
			{ id: 'desktopworker', is_self: true, online: true, device_name: 'DesktopWorker' },
			{ id: 'unraid', is_self: false, online: true, device_name: 'ServerWorker', base_url: 'https://unraid.test' }
		] });
		vi.mocked(getQueuedMove).mockResolvedValue({ busy: { running: false, tasks: [] }, pending: null });
		vi.mocked(moveSession).mockResolvedValue({} as never);
		const { worker } = await openMoveMenu();
		await fireEvent.click(worker);
		await waitFor(() => expect(moveSession).toHaveBeenCalledExactlyOnceWith('chat-1', 'unraid'));
	});

	it('shows the desktop\'s refusal inside the reopened menu', async () => {
		savedChat();
		vi.mocked(getQueuedMove).mockResolvedValue({ busy: { running: false, tasks: [] }, pending: null });
		vi.mocked(moveSession).mockRejectedValue({ detail: 'ServerWorker is offline. Bring it online or pick another device.' });
		const { panel, worker } = await openMoveMenu();
		await fireEvent.click(worker);
		await fireEvent.click(await screen.findByRole('button', { name: 'Commit, push and move' }));
		const runsOn = panel.querySelector<HTMLElement>('[data-page="runner"]')!;
		expect((await within(runsOn).findByRole('alert')).textContent).toBe('ServerWorker is offline. Bring it online or pick another device.');
		await waitFor(() => expect(panel.getAttribute('aria-label')).toBe('Move to another worker'));
	});

	it('offers Move for a chat started by an API-key user', async () => {
		savedChat({ api_user_id: 'key-user' });
		render(MobileComposerControlsSheet, { props: props() });
		await fireEvent.click(within(document.querySelector<HTMLElement>('.mcp')!).getByRole('button', { name: 'More' }));
		const setup = document.querySelector<HTMLElement>('.mcp .mcp-setup')!;
		await waitFor(() => expect(setup.querySelector('.ctx-chip-sub')?.textContent).toBe('Move to another worker'));
		expect(setup.querySelector('.ctx-chip.runner')).not.toBeNull();
	});

	it.each([
		['a viewer who is not the owner', () => { savedChat(); (isAdmin as any).set(false); }]
	])('names the worker read-only for %s', async (_label, arrange) => {
		arrange();
		render(MobileComposerControlsSheet, { props: props() });
		await fireEvent.click(within(document.querySelector<HTMLElement>('.mcp')!).getByRole('button', { name: 'More' }));
		const setup = document.querySelector<HTMLElement>('.mcp .mcp-setup')!;
		await waitFor(() => expect(setup.querySelector('.ctx-chip.readonly .ctx-chip-label')?.textContent).toBe('DesktopWorker'));
		expect(setup.querySelector('.ctx-chip.runner')).toBeNull();
		// No Move caption: the only captions left are the fixed rows' own.
		expect(Array.from(setup.querySelectorAll('.ctx-chip-sub'), (sub) => sub.textContent)).not.toContain('Move to another worker');
		// The fixed row says why, and takes focus from code: a tap on the worker
		// name under the composer lands on it.
		const runsOn = setup.querySelector<HTMLElement>('.ctx-chip.readonly:has(.lucide-monitor)')!;
		expect(runsOn.querySelector('.ctx-chip-sub')?.textContent).toBe('Fixed for this chat');
		expect(runsOn.getAttribute('tabindex')).toBe('-1');
	});
});

describe('Runs on in Setup', () => {
	it('queues the move while the turn runs, then shows it and lets it be cancelled', async () => {
		vi.mocked(queueMove).mockResolvedValue({ queued: true, worker: 'ServerWorker' });
		vi.mocked(cancelQueuedMove).mockResolvedValue(undefined);
		const panel = await openRunsOn({ running: true, tasks: ['pytest -q'] });
		expect(await within(panel).findByText('This chat is running')).toBeTruthy();
		expect(within(panel).getByText('pytest -q')).toBeTruthy();
		await fireEvent.click(within(panel).getByRole('menuitem', { name: 'Move when this turn ends' }));
		expect(queueMove).toHaveBeenCalledExactlyOnceWith('chat-1', 'unraid', false);
		expect(moveSession).not.toHaveBeenCalled();
		// Queuing closed the menu: the sheet slid back to its main list.
		await waitFor(() => expect(panel.getAttribute('aria-label')).toBe('Setup'));
		const tile = panel.querySelector<HTMLButtonElement>('.ctx-chip.runner')!;
		await waitFor(() => expect(tile.textContent).toContain('Moving to ServerWorker after this turn'));
		expect(tile.disabled).toBe(true);
		await fireEvent.click(within(panel).getByRole('button', { name: 'Cancel queued move' }));
		expect(cancelQueuedMove).toHaveBeenCalledExactlyOnceWith('chat-1');
	});

	it('offers to stop parked work and move now', async () => {
		vi.mocked(queueMove).mockResolvedValue({ queued: true, worker: 'ServerWorker' });
		const panel = await openRunsOn({ running: false, tasks: ['Watch CI'] });
		expect(await within(panel).findByText('Background work is running')).toBeTruthy();
		await fireEvent.click(within(panel).getByRole('menuitem', { name: 'Stop them and move now' }));
		expect(queueMove).toHaveBeenCalledExactlyOnceWith('chat-1', 'unraid', true);
	});

	it('moves an idle chat now', async () => {
		await openRunsOn({ running: false, tasks: [] });
		await fireEvent.click(await screen.findByRole('button', { name: 'Commit, push and move' }));
		expect(moveSession).toHaveBeenCalledExactlyOnceWith('chat-1', 'unraid');
		expect(queueMove).not.toHaveBeenCalled();
	});
});

describe('the usage cell', () => {
	afterEach(() => {
		delete (globalThis as { __usageStubOverLimit?: boolean }).__usageStubOverLimit;
	});

	function renderBar(overrides: Record<string, unknown> = {}) {
		session.store.set({ sessionId: 'chat-1', mode: 'chat', messages: [], activeTasks: [] });
		appSessions.store.set([]);
		listInstallsMock.mockResolvedValue({ installs: [] });
		const given = { ...props(), open: false, ...overrides };
		return { given, view: render(MobileComposerControlsSheet, { props: given }) };
	}
	const usageCell = () => document.querySelector<HTMLElement>('.qbar [data-cell="usage"]')!;

	it('opens Usage, with the shared details as the sheet', async () => {
		const onUsageOpenChange = vi.fn();
		const { given, view } = renderBar({ onUsageOpenChange });
		const ring = within(usageCell()).getByRole('button', { name: /^Context and usage/ });
		await fireEvent.click(ring);
		expect(given.onOpenChange).toHaveBeenLastCalledWith(true);
		await view.rerender({ ...given, open: true });
		const panel = document.querySelector<HTMLElement>('.mcp')!;
		expect(panel.getAttribute('aria-label')).toBe('Usage');
		expect(within(panel).getByTestId('usage-inline')).toBeTruthy();
		expect(ring.getAttribute('aria-expanded')).toBe('true');
		// The dock refreshes provider limits while the details are on screen.
		expect(onUsageOpenChange).toHaveBeenLastCalledWith(true);
		await view.rerender({ ...given, open: false });
		expect(onUsageOpenChange).toHaveBeenLastCalledWith(false);
	});

	it('marks the cell while the chat is over its limit', () => {
		(globalThis as { __usageStubOverLimit?: boolean }).__usageStubOverLimit = true;
		renderBar();
		expect(usageCell().classList.contains('over')).toBe(true);
	});
});
