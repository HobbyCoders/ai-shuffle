/**
 * Pure helpers for the cross-project pull request inbox card: the client-side
 * Review / Checks / Project filters and the labels each value shows.
 */
import type { InboxChecks, InboxPullRequest, InboxReview } from '$lib/api/github';
import type { LineState } from '$lib/components/ui/StateLine.svelte';

export type ServerState = 'open' | 'merged' | 'closed' | 'all';

export interface InboxFilters {
	review: InboxReview | 'any';
	checks: InboxChecks | 'any';
	/** A project id, or 'any'. */
	project: string;
	/** Hide drafts (only meaningful for open pull requests). */
	hideDrafts: boolean;
}

export const DEFAULT_FILTERS: InboxFilters = { review: 'any', checks: 'any', project: 'any', hideDrafts: false };

export const STATE_OPTIONS: { value: ServerState; label: string }[] = [
	{ value: 'open', label: 'Open' },
	{ value: 'merged', label: 'Merged' },
	{ value: 'closed', label: 'Closed' },
	{ value: 'all', label: 'All' }
];

export const REVIEW_LABELS: Record<InboxReview, string> = {
	approved: 'Approved',
	changes_requested: 'Changes requested',
	review_required: 'Review required',
	none: 'No review'
};

export const CHECKS_LABELS: Record<InboxChecks, string> = {
	passing: 'Checks passing',
	failing: 'Checks failing',
	pending: 'Checks running',
	none: 'No checks'
};

export function filterInbox(items: readonly InboxPullRequest[], filters: InboxFilters): InboxPullRequest[] {
	return items.filter(
		(pr) =>
			(filters.review === 'any' || pr.review === filters.review) &&
			(filters.checks === 'any' || pr.checks === filters.checks) &&
			(filters.project === 'any' || pr.projects.some((p) => p.id === filters.project)) &&
			!(filters.hideDrafts && pr.state === 'draft')
	);
}

/** Every project that appears on a pull request, by name. */
export function inboxProjects(items: readonly InboxPullRequest[]): { id: string; name: string }[] {
	const byId = new Map<string, string>();
	for (const pr of items) for (const p of pr.projects) if (!byId.has(p.id)) byId.set(p.id, p.name);
	return [...byId].map(([id, name]) => ({ id, name })).sort((a, b) => a.name.localeCompare(b.name));
}

/** "5m", "3h", "2d", or a date, for the row's last-activity stamp. */
export function activityAge(iso: string, now: number = Date.now()): string {
	const then = Date.parse(iso);
	if (Number.isNaN(then)) return '';
	const minutes = Math.max(0, Math.floor((now - then) / 60_000));
	if (minutes < 1) return 'now';
	if (minutes < 60) return `${minutes}m`;
	const hours = Math.floor(minutes / 60);
	if (hours < 24) return `${hours}h`;
	const days = Math.floor(hours / 24);
	if (days < 30) return `${days}d`;
	return new Date(then).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

export interface PrStanding {
	mark: LineState;
	note: string;
	/** The note is something to act on. */
	strong: boolean;
	/** Nothing left to wait for first, then what is broken, what runs, what waits for a review, and drafts. */
	order: number;
}

/**
 * How a pull request stands, in one line. GitHub's list does not say whether a
 * branch has conflicts, so a passed one is told as that, never as mergeable.
 */
export function prStanding(pr: Pick<InboxPullRequest, 'state' | 'review' | 'checks'>): PrStanding {
	if (pr.state === 'merged') return { mark: 'done', note: 'Merged', strong: false, order: 5 };
	if (pr.state === 'closed') return { mark: 'done', note: 'Closed without merging', strong: false, order: 6 };
	const checks = pr.checks === 'none' ? '' : { passing: 'checks passed', failing: 'checks failed', pending: 'checks running' }[pr.checks];
	const say = (...parts: string[]) => {
		const text = parts.filter(Boolean).join(', ');
		return text.charAt(0).toUpperCase() + text.slice(1);
	};
	const mark: LineState = pr.checks === 'failing' ? 'failed' : pr.checks === 'pending' ? 'working' : 'done';
	if (pr.state === 'draft') return { mark, note: say('draft', checks), strong: false, order: 4 };
	if (pr.review === 'changes_requested') return { mark: pr.checks === 'failing' ? 'failed' : 'needs', note: say('changes requested', checks), strong: true, order: 1 };
	const review = pr.review === 'approved' ? 'approved' : pr.review === 'review_required' ? 'waiting for a review' : '';
	if (pr.checks === 'failing') return { mark, note: say('checks failed', review), strong: true, order: 1 };
	if (pr.checks === 'pending') return { mark, note: say('checks running', review), strong: false, order: 2 };
	if (pr.review === 'review_required') return { mark, note: say(review, checks), strong: false, order: 3 };
	if (!checks && !review) return { mark, note: 'No checks or reviews', strong: false, order: 3 };
	return { mark, note: say(review, checks), strong: true, order: 0 };
}
