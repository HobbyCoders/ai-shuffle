/**
 * Workers tab: one row per worker with its status, folder and branch. A row
 * opens that worker's details under it (the same at every width), where its
 * folder is changed and its copy removed.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
vi.mock('$lib/services/watch-resources', () => ({ watchResources: vi.fn() }));
vi.mock('$lib/stores/app-data.svelte', () => ({ appData: { loadProjectCatalog: vi.fn(), deleteProject: vi.fn() } }));
vi.mock('$lib/stores/projects-overview', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/stores/projects-overview')>()),
	patchOverviewWorker: vi.fn()
}));
vi.mock('$lib/stores/auth.svelte', async () => ({ isAdmin: (await import('svelte/store')).writable(true) }));
vi.mock('$lib/stores/layout.svelte', () => ({ layout: { openChat: vi.fn(), openFeaturePage: vi.fn() } }));
vi.mock('$lib/stores/active-session', () => ({ activeSession: { newChat: vi.fn(), setProject: vi.fn(), setDeviceIntent: vi.fn() } }));
vi.mock('$lib/api/project-workers', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/api/project-workers')>()),
	getProjectWorkers: vi.fn(),
	startProjectSetup: vi.fn(),
	cancelProjectSetup: vi.fn(),
	changeWorkerFolder: vi.fn(),
	getProjectRemovalPreview: vi.fn(),
	removeProjectFromWorker: vi.fn()
}));
import ProjectWorkersTab from './ProjectWorkersTab.svelte';
import { cancelProjectSetup, changeWorkerFolder, getProjectRemovalPreview, getProjectWorkers, removeProjectFromWorker, startProjectSetup } from '$lib/api/project-workers';
import { watchResources } from '$lib/services/watch-resources';
import { appData } from '$lib/stores/app-data.svelte';
import { layout } from '$lib/stores/layout.svelte';

const worker = (install_id: string, device_name: string, state: string, extra: Record<string, unknown> = {}) => ({
	install_id, device_name, is_self: install_id === 'self', online: true, approved: true, state, setup: null,
	folder: state === 'ready' ? `/workspace/example/${install_id}/demo` : null, suggested_folder: 'demo', branch: state === 'ready' ? 'main' : null,
	dirty: false, changed_files: 0, last_seen: null, folder_revision: state === 'ready' ? 'rev-1' : null, ...extra
});
const response = (workers: ReturnType<typeof worker>[], remote = 'github.com/example/demo') => ({
	project_v2_id: 'pv2-demo', name: 'Demo', kind: 'git' as const, remote, default_folder: 'demo', workers
});
const ref = { project_v2_id: 'pv2-demo' };
/** A worker's row button: its name starts with the worker's name. */
const rowButton = (name: string) => screen.findByRole('button', { name: new RegExp(`^${name}`) }).then((b) => b as HTMLButtonElement);
const openRow = async (name: string) => fireEvent.click(await rowButton(name));
const details = (name: string) => screen.getByRole('region', { name: `${name} details` });
const items = () => [...document.querySelectorAll<HTMLElement>('.pw-item')];

beforeEach(() => {
	vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
	vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
});
afterEach(() => { cleanup(); vi.clearAllMocks(); vi.unstubAllGlobals(); });

describe('Worker rows', () => {
	it.each(['git', 'github', 'gitlab'])('opens the right settings after a %s auth failure', async (target) => {
		vi.mocked(getProjectWorkers).mockResolvedValue(response([
			worker('self', 'Desktop', 'failed', { setup: { status: 'error', error_code: `${target}_auth` } })
		]));
		render(ProjectWorkersTab, { projectRef: ref, projectName: 'Demo', localProjectId: null });
		await openRow('Desktop');
		await fireEvent.click(within(details('Desktop')).getByRole('button', { name: /Set up .* access on Desktop/ }));
		expect(layout.openFeaturePage).toHaveBeenCalledWith('settings', `category=integrations&item=${target}`);
	});

	const mixed = response([
		worker('self', 'Home server', 'ready', { changed_files: 2, dirty: true }),
		worker('desk', 'Desktop', 'setting_up', { setup: { op_id: 'op-1', status: 'running', progress: 40, error: null } }),
		worker('lap', 'Laptop', 'failed', { setup: { op_id: 'op-2', status: 'error', progress: null, error: 'Folder exists.' } }),
		worker('nas', 'Storage box', 'queued_offline', { online: false, setup: { op_id: 'op-3', status: 'queued', progress: null, error: null } }),
		worker('spare', 'Spare', 'missing')
	]);

	it('refuses to save a folder change once the registered folder has changed underneath it', async () => {
		vi.mocked(getProjectWorkers).mockResolvedValue(mixed);
		render(ProjectWorkersTab, { projectRef: ref, projectName: 'Demo', localProjectId: 'demo' });

		await openRow('Home server');
		const open = details('Home server');
		await fireEvent.click(within(open).getByRole('button', { name: 'Change folder' }));
		await fireEvent.input(within(open).getByRole('textbox', { name: 'New folder on Home server' }), { target: { value: '/workspace/example/other' } });

		// Another device moved it meanwhile: the next read brings a new revision.
		const moved = { ...mixed, workers: mixed.workers.map((w) => (w.install_id === 'self' ? { ...w, folder: '/workspace/example/moved', folder_revision: 'rev-2' } : w)) };
		vi.mocked(getProjectWorkers).mockResolvedValue(moved);
		await vi.mocked(watchResources).mock.calls[0][1]();

		expect(await within(open).findByRole('alert')).toHaveProperty('textContent', 'The registered folder changed. Cancel and reopen to edit the current folder.');
		const save = within(open).getByRole('button', { name: 'Save folder' }) as HTMLButtonElement;
		expect(save.disabled).toBe(true);
		await fireEvent.submit(save.closest('form')!);
		expect(changeWorkerFolder).not.toHaveBeenCalled();
	});

	it('sets a missing worker up from its row', async () => {
		vi.mocked(getProjectWorkers).mockResolvedValue(mixed);
		vi.mocked(startProjectSetup).mockResolvedValue({ op_id: 'op-9', status: 'running' } as never);
		render(ProjectWorkersTab, { projectRef: ref, projectName: 'Demo', localProjectId: 'demo' });

		await rowButton('Spare');
		const row = items().find((r) => r.getAttribute('data-worker-state') === 'missing')!;
		await fireEvent.click(within(row).getByRole('button', { name: 'Set up' }));
		// The default folder, as suggested; the worker opens so its progress shows.
		expect(startProjectSetup).toHaveBeenCalledWith(ref, { install_id: 'spare', folder: 'demo', mode: 'auto' });
		// The button is gone once the setup starts, so the details take the keyboard.
		await waitFor(() => expect(document.activeElement).toBe(details('Spare')));
	});
});

describe('This worker’s removal when its details close and reopen', () => {
	const self = () => response([worker('self', 'Here', 'ready'), worker('peer', 'Tower', 'ready')]);
	// clearAllMocks keeps queued once-answers; a failed test must not hand them to the next.
	beforeEach(() => { vi.mocked(getProjectRemovalPreview).mockReset(); vi.mocked(appData.deleteProject).mockReset(); });

	it('keeps a running removal running while its details are closed: no second request, and its failure shows in the reopened row', async () => {
		vi.mocked(getProjectWorkers).mockResolvedValue(self());
		vi.mocked(getProjectRemovalPreview).mockResolvedValue({ project_id: 'demo', chats: 2, worktrees: [] });
		let fail: (e: unknown) => void = () => {};
		vi.mocked(appData.deleteProject).mockImplementation(() => new Promise((_, reject) => { fail = reject; }));
		render(ProjectWorkersTab, { projectRef: ref, projectName: 'Demo', localProjectId: 'demo' });

		await openRow('Here');
		await fireEvent.click(within(details('Here')).getByRole('button', { name: 'Remove project and chats' }));
		expect(await within(details('Here')).findByText(/its 2 chats\?/)).toBeTruthy();
		await fireEvent.click(within(details('Here')).getByRole('button', { name: 'Remove' }));
		expect(appData.deleteProject).toHaveBeenCalledOnce();

		// Closed and reopened while the DELETE runs: removal cannot be asked again.
		await openRow('Here');
		await openRow('Here');
		const again = within(details('Here')).getByRole('button', { name: 'Remove project and chats' }) as HTMLButtonElement;
		expect(again.disabled).toBe(true);
		expect(appData.deleteProject).toHaveBeenCalledOnce();
		expect(getProjectRemovalPreview).toHaveBeenCalledOnce();

		// The request fails: the row the owner is looking at says so, and offers it again.
		fail({ detail: 'The project is busy.' });
		expect((await within(details('Here')).findByRole('alert')).textContent).toBe('The project is busy.');
		expect((within(details('Here')).getByRole('button', { name: 'Remove project and chats' }) as HTMLButtonElement).disabled).toBe(false);
		expect(appData.deleteProject).toHaveBeenCalledOnce();
	});
});

describe('Another local checkout of the same origin', () => {
	// Two folders on this worker cloned from one origin share a logical project:
	// read by the second one's local id, the answer describes the first one.
	const firstCheckout = { ...response([worker('self', 'Home server', 'ready'), worker('desk', 'Desktop', 'ready')]), local_project_id: 'demo' };

	it('shows no worker controls for the other checkout and hands its folder to Settings', async () => {
		vi.mocked(getProjectWorkers).mockResolvedValue(firstCheckout as never);
		const onUnavailable = vi.fn();
		const onLoaded = vi.fn();
		render(ProjectWorkersTab, { projectRef: { project_id: 'demo-copy' }, projectName: 'Demo copy', localProjectId: 'demo-copy', expectLocalId: 'demo-copy', onUnavailable, onLoaded });

		await waitFor(() => expect(onUnavailable).toHaveBeenCalledOnce());
		expect(onLoaded).not.toHaveBeenCalled();
		expect(screen.queryByRole('button', { name: /^Home server/ })).toBeNull();
		expect(items()).toHaveLength(0);
		expect(screen.queryByText('/workspace/example/self/demo')).toBeNull();
		expect(changeWorkerFolder).not.toHaveBeenCalled();
	});
});

describe('Remove project and chats from a worker', () => {
	const stale = response([worker('self', 'Here', 'ready'), worker('peer', 'Tower', 'ready', { removal_chats: 0, removal_worktree_count: 0, removal_worktrees: [] })]);
	const removeButton = () => screen.getByRole('button', { name: 'Remove' }) as HTMLButtonElement;
	const askRemove = async () => {
		await openRow('Tower');
		await fireEvent.click(screen.getByRole('button', { name: 'Remove project and chats from Tower' }));
	};

	it('waits for a fresh count before it offers Remove, never showing the cached one', async () => {
		let answer!: (value: ReturnType<typeof response>) => void;
		vi.mocked(getProjectWorkers)
			.mockResolvedValueOnce(stale)
			.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
		render(ProjectWorkersTab, { projectRef: ref, projectName: 'Demo', localProjectId: 'demo' });

		await askRemove();
		expect(screen.getByText('Counting the chats this removes…')).toBeTruthy();
		expect(screen.queryByText(/This removes no chats/)).toBeNull();
		expect(removeButton().disabled).toBe(true);

		// A chat was created on Tower since the cached read.
		answer(response([worker('self', 'Here', 'ready'), worker('peer', 'Tower', 'ready', { removal_chats: 1, removal_worktree_count: 0, removal_worktrees: [] })]));
		await screen.findByText(/Remove Demo from Tower and its 1 chat\?/);
		expect(removeButton().disabled).toBe(false);
	});

	// Review round 2 S3: a 200 answer is not a count by itself.
	it.each([
		['the worker timed out (200, unknown, no count)', worker('peer', 'Tower', 'unknown', { removal_chats: null }), /Tower didn't answer/],
		['an older worker reports no count', worker('peer', 'Tower', 'ready'), /Tower needs an update before it can remove this project/]
	])('keeps Remove disabled when %s', async (_case, fresh, reason) => {
		vi.mocked(getProjectWorkers)
			.mockResolvedValueOnce(stale)
			.mockResolvedValueOnce(response([worker('self', 'Here', 'ready'), fresh]));
		render(ProjectWorkersTab, { projectRef: ref, projectName: 'Demo', localProjectId: 'demo' });

		await askRemove();
		expect((await screen.findByRole('alert')).textContent).toMatch(reason);
		expect(screen.queryByText(/all its chats|This removes no chats/)).toBeNull();
		expect(screen.getByRole('button', { name: 'Remove' }).hasAttribute('disabled')).toBe(true);
	});

	it('does not call a removal that may have finished there a failure; a refusal still is one', async () => {
		vi.mocked(getProjectWorkers).mockResolvedValue(stale);
		const unconfirmed = 'Tower did not confirm the removal. It may have finished there; reload to check before trying again.';
		vi.mocked(removeProjectFromWorker)
			.mockRejectedValueOnce({ status: 409, detail: unconfirmed })
			.mockRejectedValueOnce({ status: 409, detail: 'Tower is offline' });
		render(ProjectWorkersTab, { projectRef: ref, projectName: 'Demo', localProjectId: 'demo' });

		await askRemove();
		await waitFor(() => expect(removeButton().disabled).toBe(false));
		await fireEvent.click(removeButton());
		const banner = await within(details('Tower')).findByText(unconfirmed);
		expect(banner.textContent).not.toMatch(/Couldn't remove/);

		await waitFor(() => expect(removeButton().disabled).toBe(false));
		await fireEvent.click(removeButton());
		expect(await within(details('Tower')).findByText("Couldn't remove it from Tower: Tower is offline")).toBeTruthy();
	});
});
