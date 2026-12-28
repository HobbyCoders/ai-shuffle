/**
 * Behavior tests for GitHeaderActions — the chat header's one git button and
 * the panel it opens.
 *
 * These mount the real header with its git/github stores mocked (but the real
 * header-dropdowns and gitActionPreferences singletons) so we can drive the
 * panel and its option popovers end-to-end. Covered:
 *  - the header button's label follows the priority ladder (conflicts,
 *    behind, uncommitted changes, to push, open PR), and the button is absent
 *    when there is nothing to say or do
 *  - the row-visibility matrix inside the panel (Commit / Create PR / Ship It /
 *    Push / Pull enable for the right repo state)
 *  - the panel opens from the button; Escape and outside-click close it; a
 *    row's chevron opens its popover; opening one popover closes another
 *    (shared single-open store) and closing a popover returns to the panel,
 *    with focus back on its chevron (or the first overview control, then Close)
 *  - persisted options (include-unstaged, next-step, pull strategy) write
 *    through gitActionPreferences; a per-invocation option (force push) does NOT persist
 *  - a row fires its handler with defaults (no option bag) and keeps the
 *    panel on the overview; the editor submit fires with an explicit bag and
 *    returns focus to its chevron
 *  - the panel opens when an operation starts after mount, never on mount
 *    for one already active (a pinned failure, a resumed Ship It)
 *  - everything disables under actionsBusy (isStreaming)
 *  - the panel is Git only: no swarms, agent transcripts or Vault
 *    (#1816; those live in the running-tasks list and the Vault icon)
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor, within } from '@testing-library/svelte';
import { platform } from '$lib/stores/platform.svelte';
import { tick } from 'svelte';
import { get } from 'svelte/store';

// jsdom lacks ResizeObserver; some lucide/layout paths probe for it.
if (!('ResizeObserver' in globalThis)) {
	(globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver = class {
		observe() {}
		unobserve() {}
		disconnect() {}
	};
}

// A tiny Svelte-store-compatible container so `$store` auto-subscription works
// without pulling in the real git store graph (which polls / hits the network).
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
			},
			get value() {
				return val;
			}
		};
	}
	return {
		gitSnapshot: store<Record<string, unknown>>({
			contextKey: null,
			status: null,
			branches: [],
			diffStats: null,
			prState: null,
			changedFiles: null,
			currentBranch: null,
			defaultBranch: null,
			openPr: null,
			prStateStale: false,
			stale: false,
			hydrated: true,
			githubAvailable: true
		}),
		gitMode: store<string>('project'),
		githubRepoInfo: store<Record<string, unknown> | null>({ default_branch: 'main' }),
		loadBranches: vi.fn(),
		refreshDiffStats: vi.fn(),
		refreshChangedFiles: vi.fn(),
		retryLoad: vi.fn(),
		recheckCheckout: vi.fn(),
		startBackgroundRefresh: vi.fn(),
		stopBackgroundRefresh: vi.fn(),
		gitOperationState: store({ active: false, status: 'idle', title: null as string | null, steps: [] as Record<string, unknown>[] })
	};
});

vi.mock('$lib/stores/git.svelte', () => ({
	git: {
		loadBranches: mocks.loadBranches,
		refreshDiffStats: mocks.refreshDiffStats,
		refreshChangedFiles: mocks.refreshChangedFiles,
		retryLoad: mocks.retryLoad,
		recheckCheckout: mocks.recheckCheckout,
		startBackgroundRefresh: mocks.startBackgroundRefresh,
		stopBackgroundRefresh: mocks.stopBackgroundRefresh
	},
	gitSnapshot: mocks.gitSnapshot,
	gitMode: mocks.gitMode
}));
vi.mock('$lib/stores/gitOperations.svelte', () => ({
 gitOperationState: mocks.gitOperationState,
 gitOperations: { dismiss: () => mocks.gitOperationState.set({ active: false, status: 'idle', title: null, steps: [] }) }
}));
vi.mock('$lib/stores/github.svelte', () => ({
	githubRepoInfo: mocks.githubRepoInfo
}));

/**
 * Publish ONE coherent snapshot. The header reads every action input from this
 * single object — that is the whole point of finding G4's fix — so tests drive
 * it the same way the store does.
 */
function setSnapshot(patch: Record<string, unknown>) {
	const status = (patch.status ?? null) as Record<string, unknown> | null;
	mocks.gitSnapshot.set({
		contextKey: 'p1#br:x',
		branches: [],
		diffStats: null,
		prState: null,
		changedFiles: null,
		prStateStale: false,
		stale: false,
		hydrated: true,
		githubAvailable: true,
		openPr: null,
		...patch,
		status,
		currentBranch: (status?.current_branch as string | null) ?? null,
		defaultBranch: (status?.default_branch as string | null) ?? null
	});
}

// Imported AFTER the mocks are registered.
import GitHeaderActions from './GitHeaderActions.svelte';
import { gitActionPreferences } from '$lib/stores/gitActionPreferences.svelte';
import { openHeaderDropdown } from '$lib/stores/header-dropdowns';
import { vaultSummary } from '$lib/stores/vault';

// ── Scenario setup ──────────────────────────────────────────────────────────

/** Dirty tree on a feature branch → Commit + Ship It enable. */
function dirtyFeatureBranch(contextKey = 'p1#br:x') {
	setSnapshot({
		contextKey,
		status: {
			current_branch: 'feature/x',
			default_branch: 'main',
			ahead: 0,
			differs_from_base: true,
			is_git_repo: true
		},
		diffStats: { additions: 5, deletions: 2, files_changed: 1 },
		changedFiles: [{ file: 'a.ts', status: 'M', category: 'modified', additions: 5, deletions: 2, is_binary: false }],
		branches: [
			{ name: 'feature/x', current: true, remote: false, upstream: 'origin/feature/x', ahead: 0, behind: 0 },
			{ name: 'main', current: false, remote: false }
		]
	});
}

/** Clean tree, commits ahead of upstream, not behind → Push + Create PR + Ship It. */
function cleanAheadBranch() {
	setSnapshot({
		status: {
			current_branch: 'feature/x',
			default_branch: 'main',
			ahead: 2,
			differs_from_base: true,
			is_git_repo: true
		},
		diffStats: { additions: 0, deletions: 0, files_changed: 0 },
		changedFiles: [],
		branches: [
			{ name: 'feature/x', current: true, remote: false, upstream: 'origin/feature/x', ahead: 2, behind: 0 },
			{ name: 'main', current: false, remote: false }
		]
	});
}

/** Behind upstream → Pull enables. */
function behindBranch() {
	setSnapshot({
		status: {
			current_branch: 'feature/x',
			default_branch: 'main',
			ahead: 0,
			differs_from_base: true,
			is_git_repo: true
		},
		diffStats: { additions: 0, deletions: 0, files_changed: 0 },
		branches: [
			{ name: 'feature/x', current: true, remote: false, upstream: 'origin/feature/x', ahead: 0, behind: 3 }
		]
	});
}

function baseHandlers() {
	return {
		onClickCommit: vi.fn(),
		onClickCreatePR: vi.fn(),
		onClickPush: vi.fn(),
		onClickPull: vi.fn(),
		onClickShipIt: vi.fn(),
		onOpenDiffReview: vi.fn()
	};
}

function renderHeader(props: Record<string, unknown> = {}, handlers = baseHandlers()) {
	const result = render(GitHeaderActions, {
		props: {
			isGitRepo: true,
			...handlers,
			...props
		}
	});
	return { ...result, handlers };
}

/** The one header button. Its accessible name starts with "Git actions:". */
const trigger = () => screen.getByRole('button', { name: /^Git actions:/ }) as HTMLButtonElement;
const panel = () => screen.getByRole('dialog', { name: 'Git actions' });
const queryPanel = () => screen.queryByRole('dialog', { name: 'Git actions' });
/** An action's option popover (GitActionOptionsDropdown labels itself "<action> options"). */
const popover = (action: string) => screen.getByRole('region', { name: `${action} options` });
const queryPopover = (action: string) => screen.queryByRole('region', { name: `${action} options` });
/** The panel's one large next step, and its other names for a next step. */
const COMMIT = /^Commit \d+ files?/, PUSH = /^Push \d+ commits?/, PULL = /^Pull \d+ commits?/, OPEN_PR = 'Open a pull request';
const row = (name: string | RegExp) => within(panel()).getByRole('button', { name }) as HTMLButtonElement;
const queryRow = (name: string | RegExp) => within(panel()).queryByRole('button', { name }) as HTMLButtonElement | null;

async function openPanel() {
	await fireEvent.click(trigger());
	const more = queryRow('More');
	if (more?.getAttribute('aria-expanded') === 'false') await fireEvent.click(more);
	return panel();
}

/** Wait one animation frame — the popover registers its outside-click listener
 *  on rAF so the opening click can't immediately close it. */
const nextFrame = () => new Promise((r) => requestAnimationFrame(() => r(null)));

beforeEach(() => {
	localStorage.clear();
	gitActionPreferences.reset();
	mocks.gitOperationState.set({ active: false, status: 'idle', title: null, steps: [] });
	openHeaderDropdown.set(null);
	vaultSummary.set(null);
	mocks.gitMode.set('project');
	platform.set('desktop');
	vi.clearAllMocks();
});

afterEach(() => {
	cleanup();
	openHeaderDropdown.set(null);
	vaultSummary.set(null);
});

describe('GitHeaderActions header label', () => {
	it('ignores waiting access approvals: they are not Git state (#1816)', () => {
		cleanAheadBranch();
		vaultSummary.set({ sessionId: 's1', pending: 2, active: 1, saved: 0, error: false, open: vi.fn() });
		renderHeader({ openPR: { number: 42, title: 'x', url: 'http://x', mergeable: false } });
		expect(trigger().textContent).not.toContain('to approve');
		expect(trigger().textContent).toContain('conflicts');
	});
});

// ── A tree whose only change is an untracked file ───────────────────────────
// `git diff` never sees untracked files, so diff stats read 0/0/0 while the
// status and the changed-files list both name the new file.

describe('GitHeaderActions untracked-only changes', () => {
	function untrackedOnly(changedFiles: unknown = [
		{ file: 'lt1005-red-square.png', status: '?', category: 'untracked', additions: 0, deletions: 0, is_binary: true }
	]) {
		setSnapshot({
			status: {
				is_git_repo: true,
				current_branch: 'feature/x',
				default_branch: 'main',
				ahead: 0,
				unpushed: 0,
				differs_from_base: false,
				is_clean: false,
				has_changes: true,
				staged: 0,
				modified: 0,
				untracked: 1,
				conflicts: 0
			},
			diffStats: { additions: 0, deletions: 0, files_changed: 0 },
			changedFiles,
			branches: [
				{ name: 'feature/x', current: true, remote: false, upstream: 'origin/feature/x', ahead: 0, behind: 0 },
				{ name: 'main', current: false, remote: false }
			]
		});
	}

	it('lists the file and enables Commit in the panel', async () => {
		untrackedOnly();
		const { handlers } = renderHeader();
		await openPanel();
		expect(panel().textContent).not.toContain('Working tree is clean');
		expect(panel().textContent).toContain('1 file changed');
		expect(panel().textContent).toContain('lt1005-red-square.png');
		const commit = row(COMMIT);
		expect(commit.disabled).toBe(false);
		expect(commit.textContent).toBe('Commit 1 file and push');
		expect(queryRow(PUSH)).toBeNull();
		await fireEvent.click(commit);
		expect(handlers.onClickCommit).toHaveBeenCalledWith();
	});

	it('reads clean again once a commit clears the status, even with a stale file list', () => {
		untrackedOnly();
		setSnapshot({
			status: {
				is_git_repo: true, current_branch: 'feature/x', default_branch: 'main', ahead: 1, unpushed: 1,
				differs_from_base: true, is_clean: true, has_changes: false, staged: 0, modified: 0, untracked: 0, conflicts: 0
			},
			diffStats: { additions: 0, deletions: 0, files_changed: 0 },
			changedFiles: [
				{ file: 'lt1005-red-square.png', status: '?', category: 'untracked', additions: 0, deletions: 0, is_binary: true }
			],
			branches: [
				{ name: 'feature/x', current: true, remote: false, upstream: 'origin/feature/x', ahead: 1, behind: 0 },
				{ name: 'main', current: false, remote: false }
			]
		});
		renderHeader();
		expect(trigger().textContent).toContain('1 to push');
		expect(trigger().title).not.toContain('changed');
	});
});

// ── Row visibility matrix inside the panel ──────────────────────────────────

describe('GitHeaderActions panel rows', () => {
	it.each(['branch', 'mode'])('keeps unavailable Git and Check again for a bound %s checkout', async source => {
		setSnapshot({ status: { is_git_repo: false, current_branch: 'feature/gone' } });
		if (source === 'mode') mocks.gitMode.set('worktree');
		renderHeader({ isGitRepo: false, worktreeBranch: source === 'branch' ? 'feature/gone' : null });
		expect(trigger().textContent).toContain('unavailable');
		await openPanel();
		const panel = screen.getByRole('dialog', { name: 'Git actions' });
		expect(panel.querySelector('.gp-branch-name')?.textContent).toContain('feature/gone');
		expect(screen.queryByRole('button', { name: /^Commit/ })).toBeNull();
		expect(screen.queryByRole('button', { name: /^Ship It/ })).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: 'Check again' }));
		expect(mocks.retryLoad).toHaveBeenCalledOnce();
		expect(screen.queryByText('Init Repo')).toBeNull();
	});

	it('hides an open git panel for an unbound non-repository, then restores controls after initialization', async () => {
		dirtyFeatureBranch();
		const { rerender } = renderHeader({ worktreeBranch: null });
		await openPanel();
		expect(row(COMMIT).disabled).toBe(false);

		// A status poll reports "not a repository" (an unreadable checkout) while
		// the earlier diff stats stay in the store.
		setSnapshot({
			status: { is_git_repo: false },
			diffStats: { additions: 5, deletions: 2, files_changed: 1 },
			changedFiles: [{ file: 'a.ts', status: 'M', category: 'modified', additions: 5, deletions: 2, is_binary: false }]
		});
		await rerender({ isGitRepo: false });
		expect(screen.queryByRole('button', { name: /^Git actions:/ })).toBeNull();
		expect(queryPanel()).toBeNull();

		dirtyFeatureBranch();
		await rerender({ isGitRepo: true });
		expect(trigger().textContent).toContain('+5');
		await openPanel();
		expect(row(COMMIT).disabled).toBe(false);
	});

	it('does not conceal a failed revalidation behind earlier plain-folder status', () => {
		setSnapshot({ status: { is_git_repo: false } });
		renderHeader({ isGitRepo: false, error: 'Git checkout is unavailable. Check again.' });
		expect(screen.getByRole('button', { name: 'Git unavailable · Retry' })).toBeTruthy();
	});

	it.each([false, true])('hides every header control for a confirmed plain folder (compact=%s)', compact => {
		setSnapshot({ status: { is_git_repo: false } });
		const { container } = renderHeader({ compact, isGitRepo: false });
		expect(container.querySelector('.git-actions')).toBeNull();
		expect(screen.queryByText('Init Repo')).toBeNull();
		expect(screen.queryByText('Git unavailable · Retry')).toBeNull();
	});

	it.each([false, true])('explains an enclosing repository without offering parent-wide controls (compact=%s)', compact => {
		setSnapshot({ status: { is_git_repo: true, enclosing_repository_root: '/workspace/monorepo', mutations_blocked: true } });
		renderHeader({ compact });
		expect(screen.getByText('Inside repository')).toBeTruthy();
		expect(screen.getByText('/workspace/monorepo')).toBeTruthy();
		expect(screen.queryByRole('button', { name: /^Git actions:/ })).toBeNull();
		expect(screen.queryByText('Init Repo')).toBeNull();
		expect(screen.queryByText('Git unavailable · Retry')).toBeNull();
	});

	it.each([false, true])('shows a neutral line naming the worker for an absent checkout (compact=%s)', async compact => {
		setSnapshot({
			hydrated: false, stale: true,
			checkoutState: { code: 'checkout_absent', workerName: 'worker-b', message: 'x' }
		});
		const { container } = renderHeader({ compact });
		const sentence = "This chat's checkout lives on worker-b. It isn't set up there right now; the next time the chat runs, it will try to set it up.";
		expect(screen.getByRole('status').textContent).toBe(sentence);
		if (!compact) expect(screen.getByText('Checkout on worker-b')).toBeTruthy();
		expect(screen.queryByText('Git unavailable · Retry')).toBeNull();
		expect(screen.queryByLabelText('Git unavailable. Retry')).toBeNull();
		expect(container.querySelector('.tone-blocked')).toBeNull();
		expect(screen.queryByRole('button', { name: /^Git actions:/ })).toBeNull();
		// Opening it again starts a new round of checks.
		const details = container.querySelector('details.checkout-elsewhere') as HTMLDetailsElement;
		details.open = true;
		await fireEvent(details, new Event('toggle'));
		expect(mocks.recheckCheckout).toHaveBeenCalledOnce();
	});

	it('a new turn starts a new round of checks', async () => {
		setSnapshot({ hydrated: false, checkoutState: { code: 'checkout_absent', workerName: null, message: 'x' } });
		const { rerender } = renderHeader({ isStreaming: false });
		expect(screen.getByText('Checkout not set up')).toBeTruthy();
		mocks.recheckCheckout.mockClear();
		await rerender({ isStreaming: true });
		expect(mocks.recheckCheckout).toHaveBeenCalledOnce();
	});

	it.each([false, true])('a refused branch shows why on tap, with a separate Retry (compact=%s)', async compact => {
		const message = "This chat's new branch could not be created on worker-b. Start a new chat.";
		setSnapshot({ hydrated: true, checkoutRefusal: { message, workerName: 'worker-b' } });
		const { container } = renderHeader({ compact, error: message });
		// Not the generic "Git unavailable · Retry" button that retries on tap.
		expect(screen.queryByText('Git unavailable · Retry')).toBeNull();
		expect(screen.queryByLabelText('Git unavailable. Retry')).toBeNull();
		if (compact) expect(screen.getByLabelText('Branch refused on worker-b. Show why')).toBeTruthy();
		else expect(screen.getByText('Branch refused on worker-b')).toBeTruthy();
		const details = container.querySelector('details.checkout-elsewhere') as HTMLDetailsElement;
		expect(details).toBeTruthy();
		await fireEvent.click(details.querySelector('summary') as HTMLElement);
		expect(mocks.retryLoad).not.toHaveBeenCalled(); // Opening it only shows the reason.
		expect(screen.getByRole('alert').textContent).toContain(message);
		await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
		expect(mocks.retryLoad).toHaveBeenCalledOnce();
	});

	it('shows only the merge step for an up-to-date open PR, even with no branch diff', async () => {
		setSnapshot({
			status: { is_git_repo: true, current_branch: 'feature/x', default_branch: 'main',
				ahead: 0, unpushed: 0, differs_from_base: false },
			diffStats: { additions: 0, deletions: 0, files_changed: 0 },
			openPr: { number: 42, title: 'x', url: 'http://x' }
		});
		gitActionPreferences.setCleanupAfterMerge(false);
		const { handlers } = renderHeader();
		await openPanel();
		const button = row('Merge #42');
		expect(button.title).toBe('Merge PR #42');
		expect(queryRow(COMMIT)).toBeNull();
		expect(queryRow(OPEN_PR)).toBeNull();
		await fireEvent.click(button);
		expect(handlers.onClickShipIt).toHaveBeenCalledOnce();
		// Operation feedback stays in this workspace: the panel is still open, so
		// the options chevron is reachable without reopening it.
		expect(panel()).toBeTruthy();
		await fireEvent.click(row('Ship It options'));
		expect(within(popover('shipit')).getAllByRole('listitem').map((e) => e.textContent)).toEqual(['Merge PR #42']);
	});

	it('prevents the Ship It popover from bypassing merge conflicts', async () => {
		cleanAheadBranch();
		const { handlers } = renderHeader({ openPR: { number: 42, title: 'x', url: 'u', mergeable: false } });
		await openPanel();
		await fireEvent.click(row('Ship It options'));
		const submit = popover('shipit').querySelector('button.opt-submit') as HTMLButtonElement;
		expect(submit.disabled).toBe(true);
		await fireEvent.click(submit);
		expect(handlers.onClickShipIt).not.toHaveBeenCalled();
		// Only the submit is blocked: the merge settings stay editable, and the
		// message names the conflict rather than a running operation.
		expect(within(popover('shipit')).getByRole('status').textContent).toContain('PR #42 has merge conflicts');
		const rebase = within(popover('shipit')).getByRole('button', { name: 'Rebase' }) as HTMLButtonElement;
		expect(rebase.matches(':disabled')).toBe(false);
		await fireEvent.click(rebase);
		expect(rebase.getAttribute('aria-pressed')).toBe('true');
	});

	it('hides merged work and restores actions as the same branch gets new work', async () => {
		const sha = 'a'.repeat(40);
		const snapshot = {
			status: { current_branch: 'feature/x', default_branch: 'main', ahead: 1,
				differs_from_base: true, is_git_repo: true, head_commit: sha.slice(0, 12) },
			prState: { current_branch: 'feature/x', open_pr: null, merged_head_sha: sha },
			diffStats: { additions: 0, deletions: 0, files_changed: 0 }
		};
		setSnapshot(snapshot);
		renderHeader();
		expect(trigger().textContent).toContain('Merged');
		await openPanel();
		expect(queryRow(OPEN_PR)).toBeNull();
		expect(queryRow('Ship It')).toBeNull();

		setSnapshot({ ...snapshot, diffStats: { additions: 1, deletions: 0, files_changed: 1 } });
		await tick();
		expect(row(COMMIT).disabled).toBe(false);
		expect(row('Ship It')).toBeTruthy();

		setSnapshot({ ...snapshot, status: { ...snapshot.status, head_commit: 'b'.repeat(12) } });
		await tick();
		expect(row(OPEN_PR).disabled).toBe(false);
		expect(row('Ship It')).toBeTruthy();
	});

	describe('githubAvailable gate (G10c)', () => {
		// The header itself no longer requires GitHub auth — local git has to keep
		// working when `gh` is down. That means the gh-BACKED actions now need
		// their own gate, or they would render as rows guaranteed to fail.
		it('hides Create PR and Ship It when GitHub is unavailable', async () => {
			cleanAheadBranch();
			renderHeader({ githubAvailable: false });
			await openPanel();
			expect(queryRow(OPEN_PR)).toBeNull();
			expect(queryRow('Ship It')).toBeNull();
			expect(within(panel()).getByText('Pull requests need GitHub or GitLab.')).toBeTruthy();
		});

		it('still offers the LOCAL actions when GitHub is unavailable', async () => {
			cleanAheadBranch();
			renderHeader({ githubAvailable: false });
			await openPanel();
			// Push is plain git — losing gh must not take it away.
			expect(row(PUSH).disabled).toBe(false);
		});
	});

	it('enables Push and Create PR for a clean branch ahead of upstream', async () => {
		cleanAheadBranch();
		renderHeader();
		await openPanel();
		expect(row(PUSH).disabled).toBe(false);
		expect(row('Push options')).toBeTruthy();
		expect(row(OPEN_PR).disabled).toBe(false);
		expect(row('Pull request options')).toBeTruthy();
	});

	it('enables Pull when the branch is behind upstream', async () => {
		behindBranch();
		renderHeader();
		await openPanel();
		expect(row(PULL).disabled).toBe(false);
		expect(row('Pull options')).toBeTruthy();
	});

	it('disables Ship It when the open PR is explicitly not mergeable', async () => {
		cleanAheadBranch();
		renderHeader({
			openPR: { number: 42, title: 'x', url: 'http://x', mergeable: false }
		});
		await openPanel();
		const shipBtn = row('Ship It');
		expect(shipBtn.disabled).toBe(true);
		expect(shipBtn.title).toContain('merge conflicts');
		expect(within(panel()).getByText(/PR #42 has merge conflicts/)).toBeTruthy();
	});

	it('keeps Ship It enabled when mergeability is unknown (null)', async () => {
		cleanAheadBranch();
		renderHeader({
			openPR: { number: 42, title: 'x', url: 'http://x', mergeable: null }
		});
		await openPanel();
		expect(row('Ship It').disabled).toBe(false);
	});

	it('names a GitLab merge request and offers no GitHub-only auto-merge', async () => {
		cleanAheadBranch();
		setSnapshot({ ...mocks.gitSnapshot.value, prState: { current_branch: 'feature/x', open_pr: null, provider: 'gitlab' } });
		renderHeader({ sessionId: 's1', openPR: { number: 7, title: 'My MR', url: 'http://gl/acme/app/-/merge_requests/7' } });
		await openPanel();
		const link = within(panel()).getByRole('link', { name: 'Open MR !7 on GitLab' }) as HTMLAnchorElement;
		expect(link.href).toBe('http://gl/acme/app/-/merge_requests/7');
		expect(within(panel()).getByText('Merge request !7')).toBeTruthy();
		expect(within(panel()).queryByText(/Merge when green/)).toBeNull();
	});

	it('enables Create PR when differsFromBase even with zero commits ahead', async () => {
		// The matrix gap the helper now closes: content differs from base but
		// commit count ahead (vs default branch) is 0.
		setSnapshot({
			status: {
				current_branch: 'feature/x',
				default_branch: 'main',
				ahead: 0,
				differs_from_base: true,
				is_git_repo: true
			},
			diffStats: { additions: 0, deletions: 0, files_changed: 0 },
			changedFiles: [],
			branches: [
				{ name: 'feature/x', current: true, remote: false, upstream: 'origin/feature/x', ahead: 0, behind: 0 }
			]
		});
		renderHeader();
		await openPanel();
		expect(row(OPEN_PR).disabled).toBe(false);
	});
});

// ── Default branch comes from /git/status (finding G3) ──────────────────────

describe('GitHeaderActions default branch', () => {
	it('uses status.default_branch, not a hardcoded "main"', async () => {
		// A `master`-default repo sitting ON its default branch: nothing to ship
		// and nothing to PR. The old code fell back to 'main' (the github store
		// that would have supplied the real value was never populated), so
		// `master !== 'main'` and Ship It / Create PR appeared on the default branch.
		setSnapshot({
			status: {
				current_branch: 'master',
				default_branch: 'master',
				ahead: 3,
				differs_from_base: true,
				is_git_repo: true
			},
			diffStats: { additions: 0, deletions: 0, files_changed: 0 },
			branches: [
				{ name: 'master', current: true, remote: false, upstream: 'origin/master', ahead: 0, behind: 0 }
			]
		});
		renderHeader();
		// Nothing to say and nothing to do: no button at all.
		expect(screen.queryByRole('button', { name: /^Git actions:/ })).toBeNull();
	});
});

describe('GitHeaderActions quick commit on the default branch (#1659)', () => {
	function dirtyMain() {
		setSnapshot({
			status: { current_branch: 'main', default_branch: 'main', ahead: 0, differs_from_base: false, is_git_repo: true, has_changes: true },
			diffStats: { additions: 4, deletions: 1, files_changed: 2 },
			branches: [{ name: 'main', current: true, remote: false, upstream: 'origin/main', ahead: 0, behind: 0 }]
		});
	}

	it('opens the commit editor instead of pushing when the saved flow pushes', async () => {
		dirtyMain();
		const { handlers } = renderHeader();
		await openPanel();
		await fireEvent.click(row(COMMIT));
		expect(handlers.onClickCommit).not.toHaveBeenCalled();
		expect(popover('commit')).toBeTruthy();
	});

	it('still commits directly when the saved flow is commit only', async () => {
		gitActionPreferences.setNextStep('commit');
		dirtyMain();
		const { handlers } = renderHeader();
		await openPanel();
		await fireEvent.click(row(COMMIT));
		expect(handlers.onClickCommit).toHaveBeenCalledWith();
	});
});

// ── Snapshot coherence on a session switch (finding G4) ─────────────────────

describe('GitHeaderActions snapshot coherence', () => {
	it('never renders Ship It against a carried-over placeholder', async () => {
		dirtyFeatureBranch();
		renderHeader();
		await openPanel();
		expect(row('Ship It')).toBeTruthy();

		// Switch to an unknown checkout: values carry over, hydration does not.
		setSnapshot({
			status: {
				current_branch: 'feature/x',
				default_branch: 'main',
				ahead: 0,
				differs_from_base: true,
				is_git_repo: true
			},
			diffStats: { additions: 5, deletions: 2, files_changed: 1 },
			changedFiles: [{ file: 'a.ts', status: 'M', category: 'modified', additions: 5, deletions: 2, is_binary: false }],
			branches: [
				{ name: 'feature/x', current: true, remote: false, upstream: 'origin/feature/x', ahead: 0, behind: 0 }
			],
			stale: true,
			hydrated: false
		});
		await tick();
		// The HELD decision still shows Ship It (it was coherent a moment ago),
		// but the button is disabled until the new context confirms.
		expect(row('Ship It').disabled).toBe(true);
	});
});

// ── Failed PR lookup keeps the PR (findings G2 / G3) ───────────────────────

describe('GitHeaderActions failed PR lookup', () => {
	it('keeps "Ship It" and marks it last-known when the lookup failed', async () => {
		cleanAheadBranch();
		renderHeader({ openPR: null });
		setSnapshot({
			status: {
				current_branch: 'feature/x',
				default_branch: 'main',
				ahead: 2,
				differs_from_base: true,
				is_git_repo: true
			},
			diffStats: { additions: 0, deletions: 0, files_changed: 0 },
			branches: [
				{ name: 'feature/x', current: true, remote: false, upstream: 'origin/feature/x', ahead: 2, behind: 0 }
			],
			// The backend re-served its last known-good PR with pr_lookup_failed +
			// stale; the store surfaces that as prStateStale.
			openPr: { number: 12, title: 'x', url: 'http://x', mergeable: null },
			prStateStale: true
		});
		await tick();

		// …and the user is told the value is unconfirmed, on the header button.
		expect(screen.getByLabelText('Last known PR state — GitHub unreachable')).toBeTruthy();
		expect(trigger().title).toContain('last known state');
		await openPanel();
		// NEVER "Create PR" because a lookup blipped.
		expect(queryRow(OPEN_PR)).toBeNull();
		expect(within(panel()).getByRole('link', { name: 'Open PR #12 on GitHub' })).toBeTruthy();
		expect(row('Ship It')).toBeTruthy();
		expect(row('Ship It').title).toContain('last known state');
	});

	// S9: the PR remembered across an absent checkout is display-only. PR #7 may
	// have closed while the checkout was gone; with the lookup still failing, the
	// header names it as last known but offers nothing that would act on it.
	it.each([
		['clean, no diff from base', { ahead: 0, differs_from_base: false }],
		['clean, ahead with a diff', { ahead: 2, differs_from_base: true }]
	])('shows the remembered PR as a link with no runnable PR write (%s)', async (_label, head) => {
		setSnapshot({
			status: { current_branch: 'feature/x', default_branch: 'main', is_git_repo: true, ...head },
			diffStats: { additions: 0, deletions: 0, files_changed: 0 },
			changedFiles: [],
			branches: [{ name: 'feature/x', current: true, remote: false, upstream: 'origin/feature/x', ahead: 0, behind: 0 }],
			openPr: null,
			lastKnownPr: { number: 7, title: 'Old PR', url: 'https://example.invalid/pr/7', mergeable: true },
			prStateStale: true
		});
		renderHeader({ openPR: null, sessionId: 's1' });
		await tick();

		expect(screen.getByLabelText('Last known PR state — GitHub unreachable')).toBeTruthy();
		await openPanel();
		expect(within(panel()).getByRole('link', { name: 'Open PR #7 on GitHub (last known)' })).toBeTruthy();
		// Neither Create PR nor Ship It, and none of the open-PR writes.
		for (const name of [OPEN_PR, 'Ship It', 'Ship It options', 'Pull request options']) {
			expect(queryRow(name)).toBeNull();
		}
		expect(within(panel()).queryAllByRole('switch')).toEqual([]);
		const enabled = within(panel()).queryAllByRole('button').filter((b) => !(b as HTMLButtonElement).disabled);
		expect(enabled.map((b) => b.getAttribute('aria-label') ?? b.textContent?.trim()).filter((n) => !/^Close Git panel/.test(n ?? ''))).toEqual([]);
		expect(within(panel()).getByText(/GitHub cannot be reached/)).toBeTruthy();
	});

	it('names GitLab for a remembered merge request even when the lookup carried no provider', async () => {
		cleanAheadBranch();
		setSnapshot({
			...mocks.gitSnapshot.value,
			prState: null,
			lastKnownPr: { number: 7, title: 'Old MR', url: 'https://example.invalid/mr/7', provider: 'gitlab' },
			prStateStale: true
		});
		renderHeader({ openPR: null });
		await tick();
		expect(screen.getByLabelText('Last known PR state — GitLab unreachable')).toBeTruthy();
		await openPanel();
		expect(within(panel()).getByRole('link', { name: 'Open MR !7 on GitLab (last known)' })).toBeTruthy();
	});

	// An editor left open while the checkout was absent comes back when it
	// returns; with the PR only last known, it must not submit.
	it.each([
		['Ship It', 'Ship It options', 'shipit', 'onClickShipIt'],
		['Create PR', 'Pull request options', 'pr', 'onClickCreatePR']
	] as const)('blocks the open %s editor after the checkout returns with a last-known PR', async (_label, chevron, action, handler) => {
		cleanAheadBranch();
		const healthy = mocks.gitSnapshot.value;
		const { handlers } = renderHeader({ openPR: null, sessionId: 's1' });
		await openPanel();
		await fireEvent.click(row(chevron));
		expect(popover(action)).toBeTruthy();

		setSnapshot({ ...healthy, hydrated: false, stale: true, status: null, checkoutState: { code: 'checkout_absent', workerName: 'worker-b', message: 'x' } });
		await tick();
		expect(queryPopover(action)).toBeNull();

		setSnapshot({
			...healthy,
			checkoutState: null,
			lastKnownPr: { number: 7, title: 'Old PR', url: 'https://example.invalid/pr/7', provider: 'github' },
			prStateStale: true
		});
		await tick();
		const submit = popover(action).querySelector('button.opt-submit') as HTMLButtonElement;
		expect(submit.disabled).toBe(true);
		expect(within(popover(action)).getByRole('status').textContent).toContain('Waiting for GitHub to confirm PR #7');
		await fireEvent.click(submit);
		expect(handlers[handler]).not.toHaveBeenCalled();
	});
});

// ── Open / close coordination ───────────────────────────────────────────────

describe('GitHeaderActions panel and popover open/close', () => {
	it('opens the panel from the header button and closes it on Escape', async () => {
		dirtyFeatureBranch();
		renderHeader();
		expect(queryPanel()).toBeNull();
		await openPanel();
		expect(trigger().getAttribute('aria-expanded')).toBe('true');
		await fireEvent.keyDown(window, { key: 'Escape' });
		expect(queryPanel()).toBeNull();
	});

	it('closes the panel on an outside click, and the button toggles it', async () => {
		dirtyFeatureBranch();
		renderHeader();
		await openPanel();
		await fireEvent.click(document.body);
		expect(queryPanel()).toBeNull();
		await openPanel();
		await fireEvent.click(trigger());
		expect(queryPanel()).toBeNull();
	});

	it('keeps the editor open on a click inside the panel; Back returns to overview', async () => {
		dirtyFeatureBranch();
		renderHeader();
		await openPanel();
		await fireEvent.click(row('Commit options'));
		await nextFrame();
		await fireEvent.click(within(panel()).getByText('Commit changes'));
		expect(popover('commit')).toBeTruthy();
		expect(screen.getAllByRole('dialog')).toHaveLength(1);
		await fireEvent.click(screen.getByRole('button', { name: 'Back to Git actions' }));
		expect(queryPopover('commit')).toBeNull();
		expect(panel()).toBeTruthy();
	});
});

	describe('single workspace', () => {
		it('keeps operation progress/errors in-panel and permits closing while work continues', async () => {
			dirtyFeatureBranch();
			renderHeader({ operationInProgress: true });
			await tick();
			expect(queryPanel()).toBeNull();
			// An operation starting while the header is mounted opens the panel.
			mocks.gitOperationState.set({ active: true, status: 'running', title: 'Commit', steps: [{ id: 'commit', label: 'Commit changes', status: 'running' }] });
			await tick();
			expect(screen.getAllByRole('dialog')).toHaveLength(1);
			expect(panel().querySelector('.git-progress')).toBeTruthy();
			await fireEvent.click(screen.getByRole('button', { name: 'Close Git panel' }));
			expect(queryPanel()).toBeNull();
			mocks.gitOperationState.set({ active: true, status: 'error', title: 'Commit', steps: [{ id: 'commit', label: 'Commit changes', status: 'error', error: 'Fixture failure' }] });
			await tick();
			expect(queryPanel()).toBeNull();
			await openPanel();
			expect(within(panel()).getByText('Fixture failure')).toBeTruthy();
			await fireEvent.click(within(panel()).getByRole('button', { name: 'Dismiss' }));
			expect(panel().querySelector('.git-progress')).toBeNull();
		});
	});

	describe('opening for an operation', () => {
		const failed = { active: true, status: 'error', title: 'Commit', steps: [{ id: 'commit', label: 'Commit changes', status: 'error', error: 'Fixture failure' }] };
		const running = { active: true, status: 'running', title: 'Pull', steps: [{ id: 'pull', label: 'Pull changes', status: 'running' }] };

		it('does not open on mount for an operation that is already active (pinned failure, resumed run)', async () => {
			dirtyFeatureBranch();
			mocks.gitOperationState.set(failed);
			renderHeader();
			await tick();
			expect(queryPanel()).toBeNull();
			// Remounting (leaving and returning to the session) still leaves it closed.
			cleanup();
			platform.set('mobile');
			renderHeader();
			await tick();
			expect(queryPanel()).toBeNull();
			// The failure is still there when the user opens the panel.
			await fireEvent.click(trigger());
			expect(within(screen.getByRole('dialog', { name: 'Git' })).getByText('Fixture failure')).toBeTruthy();
		});

		it('keeps a held success while the panel is open and clears it when the panel closes', async () => {
			dirtyFeatureBranch();
			renderHeader();
			await tick();
			mocks.gitOperationState.set(running);
			await tick();
			const done = { active: true, status: 'done', title: 'Pull', pinned: false, steps: [{ id: 'pull', label: 'Pull from upstream', status: 'done', detail: 'Pulled from origin/main using rebase' }] };
			mocks.gitOperationState.set(done as never);
			await tick();
			expect(within(panel()).getByText('Pulled from origin/main using rebase')).toBeTruthy();
			await fireEvent.click(screen.getByRole('button', { name: 'Close Git panel' }));
			await tick();
			expect(get(mocks.gitOperationState)).toEqual(expect.objectContaining({ active: false }));
			// A pinned outcome (needs attention) survives the close.
			mocks.gitOperationState.set({ ...done, pinned: true } as never);
			await tick();
			expect(get(mocks.gitOperationState)).toEqual(expect.objectContaining({ active: true, pinned: true }));
		});
	});

it('lists a file that is both staged and edited again without crashing', async () => {
	dirtyFeatureBranch();
	const file = { file: 'a.ts', status: 'M', additions: 1, deletions: 0, is_binary: false };
	mocks.gitSnapshot.set({ ...get(mocks.gitSnapshot), changedFiles: [{ ...file, category: 'staged' }, { ...file, category: 'modified' }] });
	renderHeader();
	expect(within(await openPanel()).getAllByTitle('a.ts')).toHaveLength(2);
});

describe('GitHeaderActions narrow web sheet', () => {
	beforeEach(() => {
		vi.stubGlobal('PointerEvent', class extends MouseEvent {
			pointerId: number;
			isPrimary: boolean;
			constructor(type: string, init: PointerEventInit = {}) {
				super(type, init);
				this.pointerId = init.pointerId ?? 1;
				this.isPrimary = init.isPrimary ?? true;
			}
		});
	});
	afterEach(() => vi.unstubAllGlobals());

	async function sheet() {
		dirtyFeatureBranch();
		vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
		renderHeader();
		await openPanel();
		Object.defineProperty(panel(), 'offsetHeight', { value: 600 });
		const handle = screen.getByRole('button', { name: 'Close Git panel (drag down or tap)' });
		handle.setPointerCapture = vi.fn();
		return handle;
	}

	it('tracks a touch drag and dismisses on a downward swipe, returning focus', async () => {
		const handle = await sheet();
		await fireEvent.pointerDown(handle, { pointerId: 7, clientY: 100, button: 0 });
		expect(handle.setPointerCapture).toHaveBeenCalledWith(7);
		await fireEvent.pointerMove(handle, { pointerId: 7, clientY: 240 });
		expect(panel().style.getPropertyValue('--sheet-offset')).toBe('140px');
		await fireEvent.pointerUp(handle, { pointerId: 7, clientY: 240 });
		expect(queryPanel()).toBeNull();
		expect(document.activeElement).toBe(trigger());
	});
});

describe('GitHeaderActions in the phone app', () => {
	const sheet = () => screen.getByRole('dialog', { name: 'Git' });
	const step = (name: string | RegExp) => within(sheet()).getByRole('button', { name }) as HTMLButtonElement;

	it('opens on the one next step, and leaves out what cannot be done now', async () => {
		dirtyFeatureBranch();
		platform.set('mobile');
		const { handlers } = renderHeader();
		await fireEvent.click(trigger());
		expect(sheet().classList.contains('phone-sheet')).toBe(true);
		expect(queryPanel()).toBeNull();
		expect(step(/^Commit \d+ file/).classList.contains('phone-menu-lead')).toBe(true);
		expect(within(sheet()).queryByRole('button', { name: /^Pull/ })).toBeNull();
		expect(within(sheet()).queryByRole('button', { name: 'Commit with options' })).toBeNull();
		await fireEvent.click(step(/^Commit \d+ file/));
		expect(handlers.onClickCommit).toHaveBeenCalledTimes(1);
	});

	it('keeps every action locked while a reply runs, and says so', async () => {
		dirtyFeatureBranch();
		platform.set('mobile');
		renderHeader({ isStreaming: true });
		await fireEvent.click(trigger());
		expect(step(/^Commit \d+ file/).disabled).toBe(true);
		expect(within(sheet()).queryByRole('button', { name: 'Ship It' })).toBeNull();
		expect(within(sheet()).queryByRole('button', { name: 'More' })).toBeNull();
		expect(within(sheet()).getByText('Git actions wait until this reply finishes.')).toBeTruthy();
	});

	it("starts a commit's settings empty, and carries no message into another project", async () => {
		dirtyFeatureBranch('p1#br:main');
		platform.set('mobile');
		renderHeader({ sessionId: null });
		const message = () => screen.getByRole('textbox', { name: /message/i }) as HTMLTextAreaElement;
		await fireEvent.click(trigger());
		await fireEvent.click(step('More'));
		await fireEvent.click(step('Commit with options'));
		await fireEvent.input(message(), { target: { value: 'Search names' } });
		dirtyFeatureBranch('p2#br:main');
		await tick();
		expect(message().value).toBe('');
		dirtyFeatureBranch('p1#br:main');
		await fireEvent.keyDown(window, { key: 'Escape' });
		await waitFor(() => expect(sheet()).toBeTruthy());
		await fireEvent.click(step('Commit with options'));
		expect(message().value).toBe('');
	});

	it("shows an action's settings as a page: Escape goes back to Git, then closes", async () => {
		dirtyFeatureBranch();
		platform.set('mobile');
		renderHeader();
		await fireEvent.click(trigger());
		await fireEvent.click(step('More'));
		await fireEvent.click(step('Commit with options'));
		expect(screen.getByRole('dialog', { name: 'Commit changes' })).toBeTruthy();
		expect(screen.queryByRole('button', { name: 'Back to Git actions' })).toBeNull();
		await fireEvent.keyDown(window, { key: 'Escape' });
		await waitFor(() => expect(sheet()).toBeTruthy());
		await fireEvent.keyDown(window, { key: 'Escape' });
		// More was open under the settings page: it closes before the sheet does.
		await waitFor(() => expect(step('More').getAttribute('aria-expanded')).toBe('false'));
		await fireEvent.keyDown(window, { key: 'Escape' });
		await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Git' })).toBeNull());
	});
});

// ── Handler wiring ──────────────────────────────────────────────────────────

describe('GitHeaderActions handler wiring', () => {
	it('popover Commit primary fires the handler with an explicit bag', async () => {
		dirtyFeatureBranch();
		const { handlers } = renderHeader();
		await openPanel();
		await fireEvent.click(row('Commit options'));
		await fireEvent.click(within(popover('commit')).getByRole('button', { name: 'Commit' }));
		expect(handlers.onClickCommit).toHaveBeenCalledTimes(1);
		const arg = handlers.onClickCommit.mock.calls[0][0];
		expect(arg).toMatchObject({
			includeUnstaged: expect.any(Boolean),
			nextStep: expect.any(String)
		});
		// Submitting leaves the editor and returns to the panel overview.
		expect(queryPopover('commit')).toBeNull();
		expect(panel().querySelector('.steps')).toBeTruthy();
	});
});

// ── Persistence ─────────────────────────────────────────────────────────────

describe('GitHeaderActions option persistence', () => {
	it('force push is per-invocation only and never persisted', async () => {
		cleanAheadBranch();
		const { handlers } = renderHeader();
		await openPanel();
		await fireEvent.click(row('Push options'));
		const dialog = popover('push');
		await fireEvent.click(within(dialog).getByText('Force push'));
		await fireEvent.click(within(dialog).getByRole('button', { name: 'Force push' }));
		expect(handlers.onClickPush).toHaveBeenCalledWith({ force: true });
		// No such thing as a persisted force-push preference.
		expect((gitActionPreferences.current as unknown as Record<string, unknown>).forcePush).toBeUndefined();
	});
});

// ── Busy gating ─────────────────────────────────────────────────────────────

describe('GitHeaderActions commit message', () => {
	it('commits with the typed message, and keeps it until a commit used it', async () => {
		dirtyFeatureBranch();
		const { handlers } = renderHeader({ sessionId: 's1' });
		await openPanel();
		const field = () => within(panel()).getByRole('textbox', { name: 'Commit message' }) as HTMLInputElement;
		await fireEvent.input(field(), { target: { value: ' Search names ' } });
		await fireEvent.click(row(COMMIT));
		expect(handlers.onClickCommit).toHaveBeenCalledWith({ message: 'Search names' });
		mocks.gitOperationState.set({ active: true, status: 'error', title: 'Commit', steps: [{ id: 'commit', label: 'Commit changes', status: 'error', error: 'x' }] });
		await tick();
		expect(field().value).toBe(' Search names ');
		mocks.gitOperationState.set({ active: true, status: 'done', title: 'Commit', steps: [{ id: 'commit', label: 'Commit changes', status: 'done' }] });
		await tick();
		expect(field().value).toBe('');
	});

	it.each([
		['project', 'p1#br:main', 'p2#br:main'],
		['worker', 'p1#worker:{"workerId":"a","branch":null}', 'p1#worker:{"workerId":"b","branch":null}'],
		['checkout', 'p1#br:main', 'p1#br:feature/x']
	])('keeps a new chat\'s message with its %s', async (_, first, second) => {
		dirtyFeatureBranch(first);
		const { handlers } = renderHeader({ sessionId: null });
		await openPanel();
		const field = () => within(panel()).getByRole('textbox', { name: 'Commit message' }) as HTMLInputElement;
		await fireEvent.input(field(), { target: { value: 'Search names' } });
		dirtyFeatureBranch(second);
		await tick();
		expect(field().value).toBe('');
		await fireEvent.click(row(COMMIT));
		expect(handlers.onClickCommit).toHaveBeenCalledWith();
		dirtyFeatureBranch(first);
		await tick();
		expect(field().value).toBe('Search names');
	});

	it('hands the typed message to the commit options', async () => {
		dirtyFeatureBranch();
		renderHeader();
		await openPanel();
		await fireEvent.input(within(panel()).getByRole('textbox', { name: 'Commit message' }), { target: { value: 'Search names' } });
		await fireEvent.click(row('Commit options'));
		expect((within(popover('commit')).getByRole('textbox', { name: /message/i }) as HTMLTextAreaElement).value).toBe('Search names');
	});
});

describe('GitHeaderActions busy gating', () => {
	it('disables the row and its chevron while streaming', async () => {
		dirtyFeatureBranch();
		renderHeader({ isStreaming: true });
		await openPanel();
		expect(row(COMMIT).disabled).toBe(true);
		expect(row('Commit options').disabled).toBe(true);
	});

	it('keeps a typed commit draft through a Git outage, with submit blocked meanwhile', async () => {
		dirtyFeatureBranch();
		const { handlers, rerender } = renderHeader();
		await openPanel();
		await fireEvent.click(row('Commit options'));
		const message = within(popover('commit')).getByRole('textbox', { name: /message/i }) as HTMLTextAreaElement;
		await fireEvent.input(message, { target: { value: 'Keep this draft' } });

		// A status poll gets no answer: the store sets the retryable error.
		await rerender({ error: 'The owning worker did not answer this Git read.' });
		const held = popover('commit');
		expect((within(held).getByRole('textbox', { name: /message/i }) as HTMLTextAreaElement).value).toBe('Keep this draft');
		const submit = within(held).getByRole('button', { name: 'Commit' }) as HTMLButtonElement;
		expect(submit.disabled).toBe(true);
		await fireEvent.click(submit);
		expect(handlers.onClickCommit).not.toHaveBeenCalled();

		// The next poll answers: the same editor, the same text, submit back.
		await rerender({ error: null });
		expect((within(popover('commit')).getByRole('textbox', { name: /message/i }) as HTMLTextAreaElement).value).toBe('Keep this draft');
		expect((within(popover('commit')).getByRole('button', { name: 'Commit' }) as HTMLButtonElement).disabled).toBe(false);
	});

	it('the chevron does not open a popover while an operation runs', async () => {
		dirtyFeatureBranch();
		renderHeader({ operationInProgress: true });
		await openPanel();
		await fireEvent.click(row('Commit options'));
		expect(queryPopover('commit')).toBeNull();
	});
});
