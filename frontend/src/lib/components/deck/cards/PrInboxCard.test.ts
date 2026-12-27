import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import type { InboxPullRequest, PullRequestInbox } from '$lib/api/github';

const getPullRequestInbox = vi.fn<(state?: string, limit?: number) => Promise<PullRequestInbox>>();
vi.mock('$lib/api/github', () => ({ getPullRequestInbox: (...args: [string?, number?]) => getPullRequestInbox(...args) }));

import PrInboxCard from './PrInboxCard.svelte';
import { platform } from '$lib/stores/platform.svelte';
import { page } from '$app/state';
import { filterInbox, prStanding, DEFAULT_FILTERS } from './pr-inbox';

const pr = (over: Partial<InboxPullRequest>): InboxPullRequest => ({
	repo: 'o/alpha', number: 1, title: 'PR', url: 'https://github.com/o/alpha/pull/1', author: 'me',
	head_branch: 'feat', base_branch: 'main', state: 'open', review: 'none', checks: 'passing',
	updated_at: '2026-10-02T09:00:00Z', projects: [{ id: 'p-a', name: 'Alpha' }], ...over
});

const items = [
	pr({ number: 1, title: 'Add inbox', review: 'approved', checks: 'passing' }),
	pr({ number: 2, title: 'Fix flake', review: 'changes_requested', checks: 'failing' }),
	pr({ repo: 'o/beta', number: 3, title: 'Draft idea', state: 'draft', checks: 'pending', projects: [{ id: 'p-b', name: 'Beta' }] })
];

describe('pr-inbox helpers', () => {
	it('filters by review, checks, project and drafts', () => {
		expect(filterInbox(items, { ...DEFAULT_FILTERS, review: 'approved' }).map((p) => p.number)).toEqual([1]);
		expect(filterInbox(items, { ...DEFAULT_FILTERS, checks: 'failing' }).map((p) => p.number)).toEqual([2]);
		expect(filterInbox(items, { ...DEFAULT_FILTERS, project: 'p-b' }).map((p) => p.number)).toEqual([3]);
		expect(filterInbox(items, { ...DEFAULT_FILTERS, hideDrafts: true }).map((p) => p.number)).toEqual([1, 2]);
	});
	it('says how each stands and puts what has nothing left to wait for first', () => {
		expect(items.map((item) => prStanding(item).note)).toEqual(['Approved, checks passed', 'Changes requested, checks failed', 'Draft, checks running']);
		const order = (over: Partial<InboxPullRequest>) => prStanding(pr(over)).order;
		expect(order({ review: 'none', checks: 'passing' })).toBeLessThan(order({ checks: 'failing' }));
		expect(order({ checks: 'failing' })).toBeLessThan(order({ checks: 'pending' }));
		expect(order({ checks: 'pending' })).toBeLessThan(order({ review: 'review_required' }));
		// Nothing says a pull request with no checks and no review is good to go.
		expect(prStanding(pr({ checks: 'none', review: 'none' }))).toMatchObject({ note: 'No checks or reviews', strong: false });
	});
});

describe('PrInboxCard', () => {
	beforeEach(() => {
  platform.set('desktop'); page.state = {};
  vi.stubGlobal('matchMedia', () => ({ matches: window.innerWidth <= 600, addEventListener() {}, removeEventListener() {} }));
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
  Object.defineProperty(window, 'innerWidth', { value: 1440, configurable: true });
		getPullRequestInbox.mockReset();
		getPullRequestInbox.mockResolvedValue({
			items,
			skipped: [{ project_id: 'p-x', project_name: 'Scratch', reason: 'No GitHub remote' }],
			repos: ['o/alpha', 'o/beta']
		});
	});
	afterEach(() => { cleanup(); platform.set('desktop'); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

	it('counts every pull request whose checks passed, waiting for a review or not', async () => {
		getPullRequestInbox.mockResolvedValue({ skipped: [], repos: ['o/alpha'], items: [
			pr({ number: 1, review: 'approved', checks: 'passing' }), pr({ number: 2, review: 'review_required', checks: 'passing' }),
			pr({ number: 3, state: 'draft', checks: 'passing' }), pr({ number: 4, checks: 'failing' }), pr({ number: 5, checks: 'pending' })
		] });
		render(PrInboxCard);
		expect(await screen.findByText('5 open, checks passed on 3, checks failed on 1')).toBeTruthy();
	});

	it('asks the server again when the state changes', async () => {
		render(PrInboxCard);
		await screen.findByRole('list', { name: 'Pull requests' });
		expect(getPullRequestInbox).toHaveBeenLastCalledWith('open');
		await fireEvent.click(screen.getByRole('button', { name: 'Merged' }));
		await waitFor(() => expect(getPullRequestInbox).toHaveBeenLastCalledWith('merged'));
	});
});
