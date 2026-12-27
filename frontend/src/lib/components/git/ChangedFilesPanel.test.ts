/**
 * The changed files panel's per-file writes (stage, unstage, discard, delete,
 * their group forms and the review footer) follow the header's Git write gate:
 * while a status read has failed ("Git unavailable · Retry"), the checkout is
 * absent or refused, or this checkout's state has not loaded yet, none of them
 * can run, including a discard confirmed after the outage began.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import type { FileChangeInfo } from '$lib/api/git';

const mocks = vi.hoisted(() => {
	function store<T>(initial: T) {
		let val = initial;
		const subs = new Set<(v: T) => void>();
		return {
			subscribe(fn: (v: T) => void) {
				fn(val);
				subs.add(fn);
				return () => subs.delete(fn);
			},
			set(v: T) {
				val = v;
				subs.forEach((f) => f(val));
			}
		};
	}
	return {
		store,
		gitState: store<Record<string, unknown>>({}),
		changedFiles: store<unknown[] | null>(null),
		changedFilesLoading: store(false),
		stageFiles: vi.fn(),
		unstageFiles: vi.fn(),
		discardChanges: vi.fn(),
		refreshChangedFiles: vi.fn(),
		/** The file the stubbed review list selects. */
		reviewPick: 'src/staged.ts'
	};
});

vi.mock('$lib/stores/git.svelte', () => ({
	git: {
		subscribe: mocks.gitState.subscribe,
		stageFiles: mocks.stageFiles,
		unstageFiles: mocks.unstageFiles,
		discardChanges: mocks.discardChanges,
		refreshChangedFiles: mocks.refreshChangedFiles
	},
	changedFiles: mocks.changedFiles,
	changedFilesLoading: mocks.changedFilesLoading
}));
vi.mock('$lib/stores/notifications', () => ({ notify: vi.fn() }));
// The review layout's diff list: select `mocks.reviewPick`, as a click would.
vi.mock('./ReviewDiffPanel.svelte', () => ({
	default: (_anchor: unknown, props: { files: FileChangeInfo[]; onSelect: (f: FileChangeInfo) => void }) => {
		queueMicrotask(() => props.onSelect(props.files.find((f) => f.file === mocks.reviewPick)!));
	}
}));

import ChangedFilesPanel from './ChangedFilesPanel.svelte';

const files: FileChangeInfo[] = [
	{ file: 'src/staged.ts', category: 'staged', status: 'M', additions: 1, deletions: 0, is_binary: false },
	{ file: 'src/modified.ts', category: 'modified', status: 'M', additions: 2, deletions: 1, is_binary: false },
	{ file: 'notes.txt', category: 'untracked', status: '?', additions: 1, deletions: 0, is_binary: false }
];

const healthy = { error: null, hydrated: true, checkoutState: null, checkoutRefusal: null };
const outage = { ...healthy, error: 'The owning worker did not answer this Git read.' };

function setGit(state: Record<string, unknown>) {
	mocks.gitState.set(state);
}

function writeButtons(): HTMLButtonElement[] {
	const titles = ['Stage', 'Unstage', 'Discard changes', 'Delete file'];
	const names = ['Stage All', 'Unstage All', 'Discard All', 'Delete All'];
	return [
		...titles.flatMap((t) => screen.queryAllByTitle(t)),
		...names.flatMap((n) => screen.queryAllByRole('button', { name: n }))
	] as HTMLButtonElement[];
}

beforeEach(() => {
	vi.clearAllMocks();
	mocks.reviewPick = 'src/staged.ts';
	setGit(healthy);
	mocks.changedFiles.set(files);
	mocks.stageFiles.mockResolvedValue(undefined);
	mocks.unstageFiles.mockResolvedValue(undefined);
	mocks.discardChanges.mockResolvedValue(undefined);
	mocks.refreshChangedFiles.mockResolvedValue(undefined);
});

function renderList() {
	return render(ChangedFilesPanel, { projectId: 'p1', open: true, onClose: vi.fn(), onViewDiff: vi.fn() });
}

describe('ChangedFilesPanel — Git write gate', () => {
	it('offers every per-file and group write while Git answers', () => {
		renderList();
		const buttons = writeButtons();
		expect(buttons).toHaveLength(10);
		expect(buttons.every((b) => !b.disabled)).toBe(true);
	});

	it.each([
		['a status outage', outage],
		['an absent checkout', { ...healthy, hydrated: false, checkoutState: { code: 'checkout_absent', workerName: 'worker B', message: 'absent' } }],
		['a refused checkout', { ...healthy, checkoutRefusal: { message: 'refused', workerName: null } }],
		['a checkout still loading', { ...healthy, hydrated: false }]
	])('disables every write during %s and sends nothing', async (_label, state) => {
		setGit(state);
		renderList();
		await tick();
		const buttons = writeButtons();
		expect(buttons).toHaveLength(10);
		expect(buttons.filter((b) => !b.disabled).map((b) => b.title || b.textContent?.trim())).toEqual([]);
		for (const b of buttons) await fireEvent.click(b);
		expect(mocks.stageFiles).not.toHaveBeenCalled();
		expect(mocks.unstageFiles).not.toHaveBeenCalled();
		expect(mocks.discardChanges).not.toHaveBeenCalled();
	});

	it('comes back once the outage clears', async () => {
		setGit(outage);
		renderList();
		await tick();
		setGit(healthy);
		await tick();
		await fireEvent.click(screen.getAllByTitle('Stage')[0]);
		expect(mocks.stageFiles).toHaveBeenCalledWith(['src/modified.ts']);
	});

	it('refuses a discard confirmed after the outage began', async () => {
		renderList();
		await fireEvent.click(screen.getByTitle('Discard changes'));
		const confirm = await screen.findByRole('button', { name: 'Discard' });
		setGit(outage);
		await tick();
		await fireEvent.click(confirm);
		await tick();
		expect(mocks.discardChanges).not.toHaveBeenCalled();
		expect(screen.getByRole('alert').textContent).toMatch(/Git/);
	});

	it.each([
		['Accept', 'src/modified.ts'],
		['Unstage', 'src/staged.ts']
	])('disables the review footer (%s, Decline) during an outage', async (action, file) => {
		mocks.reviewPick = file;
		setGit(outage);
		render(ChangedFilesPanel, { projectId: 'p1', open: true, reviewMode: true, embedded: true, onClose: vi.fn(), onViewDiff: vi.fn() });
		await tick();
		await Promise.resolve();
		await tick();
		const write = screen.getByRole('button', { name: action }) as HTMLButtonElement;
		const decline = screen.getByRole('button', { name: 'Decline' }) as HTMLButtonElement;
		expect(write.disabled).toBe(true);
		expect(decline.disabled).toBe(true);
		await fireEvent.click(write);
		await fireEvent.click(decline);
		expect(mocks.stageFiles).not.toHaveBeenCalled();
		expect(mocks.unstageFiles).not.toHaveBeenCalled();
		expect(mocks.discardChanges).not.toHaveBeenCalled();
	});

	it('names a nested checkout in the question and shows why it was kept', async () => {
		mocks.reviewPick = 'vendor/clone/';
		mocks.changedFiles.set([{ ...files[2], file: 'vendor/clone/' }]);
		mocks.discardChanges.mockRejectedValue(new Error('vendor/clone is a separate Git checkout, so its files were not touched.'));
		render(ChangedFilesPanel, { projectId: 'p1', open: true, reviewMode: true, embedded: true, onClose: vi.fn(), onViewDiff: vi.fn() });
		await tick();
		await Promise.resolve();
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Decline' }));
		expect(await screen.findByText(/Discard all changes to clone\/\?/)).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
		expect((await screen.findByRole('alert')).textContent).toContain('vendor/clone is a separate Git checkout');
	});

	it('runs the review Accept once Git answers', async () => {
		mocks.reviewPick = 'src/modified.ts';
		render(ChangedFilesPanel, { projectId: 'p1', open: true, reviewMode: true, embedded: true, onClose: vi.fn(), onViewDiff: vi.fn() });
		await tick();
		await Promise.resolve();
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Accept' }));
		expect(mocks.stageFiles).toHaveBeenCalledWith(['src/modified.ts']);
	});
});
