/**
 * Claude subscription resets (Settings > Usage): the banked grants (weekly,
 * 5-hour, full and Fable resets) and the once-a-week 5-hour reset, each spent
 * behind an inline confirm.
 *
 * A grant claim carries an idempotency key that is REUSED on retry, so an
 * ambiguous failure can never spend a second reset; cancelling forgets it.
 * The 5-hour claim needs no key: a repeat answers "already used". After any
 * claim the status and the usage meters are read again.
 */
import { SvelteMap } from 'svelte/reactivity';

import { getErrorMessage } from '$lib/api/client';
import {
	claimClaudeSessionReset,
	claimClaudeWeeklyReset,
	getClaudeResets,
	type ClaudeResetKind,
	type ClaudeResetsResponse,
	type ClaudeSessionReset,
	type ClaudeSessionResetResponse,
	type ClaudeWeeklyGrant,
	type ClaudeWeeklyResetResponse,
	type ClaudeWeeklyResets
} from '$lib/api/claude-resets';
import { providers } from '$lib/stores/providers.svelte';
import { randomUUID } from '$lib/utils/id';
import { claimFailure, requireAnswer } from './reset-claim';

/** The armed or running claim: a weekly grant id, or the 5-hour reset. */
export const SESSION_RESET = 'five_hour';

const dayFormatter = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric' });
const timeFormatter = new Intl.DateTimeFormat(undefined, {
	month: 'short',
	day: 'numeric',
	hour: 'numeric',
	minute: '2-digit'
});

function parse(iso: string | null | undefined): Date | null {
	if (!iso) return null;
	const date = new Date(iso);
	return Number.isNaN(date.getTime()) ? null : date;
}

/** "Oct 30" for an ISO date, or null. */
export function formatDay(iso: string | null | undefined): string | null {
	const date = parse(iso);
	return date ? dayFormatter.format(date) : null;
}

/** "Oct 9, 3:00 PM" for an ISO time, or null. */
export function formatTime(iso: string | null | undefined): string | null {
	const date = parse(iso);
	return date ? timeFormatter.format(date) : null;
}

const WEEKLY_INELIGIBLE: Record<string, string> = {
	tier: 'Not on this plan',
	seat: 'Not on this seat',
	cli_version: 'Update Claude Code',
	no_grant: 'No resets granted',
	tenure: 'Not offered yet'
};

const SESSION_INELIGIBLE: Record<string, string> = {
	tier: 'Not on this plan',
	cli_version: 'Update Claude Code',
	not_at_wall: 'Opens at the 5-hour limit',
	weekly_limit: 'Weekly limit hit',
	no_weekly_limit: 'Not on this plan',
	extra_usage: 'Off with extra usage',
	tenure: 'Not offered yet'
};

/**
 * What each kind of banked reset is called and does. A Fable reset refills
 * the Fable allowance and gives back what Fable used on the weekly limit; it
 * does not reset the whole week.
 */
export const RESET_KINDS: Record<ClaudeResetKind, { name: string; done: string; limit: string }> = {
	session: { name: '5-hour reset', done: '5-hour limit reset.', limit: 'the 5-hour limit' },
	weekly: { name: 'Weekly reset', done: 'Weekly limit reset.', limit: 'the weekly limit' },
	fable: {
		name: 'Fable reset',
		done: 'Fable allowance refilled. The rest of your week is unchanged.',
		limit: 'the Fable limit'
	},
	full: { name: 'Full reset', done: '5-hour and weekly limits reset.', limit: 'your limits' }
};

const SESSION_RESULTS = ['reset', 'already_used', 'not_limited', 'ineligible', 'unavailable'];
const WEEKLY_RESULTS = [...SESSION_RESULTS, 'cooldown'];

export function weeklyOutcome(result: ClaudeWeeklyResetResponse, kind: ClaudeResetKind = 'weekly'): string {
	const about = RESET_KINDS[kind];
	switch (result.result) {
		case 'reset':
			return result.resets_left === null
				? about.done
				: `${about.done} ${result.resets_left} ${result.resets_left === 1 ? 'reset' : 'resets'} left.`;
		case 'already_used':
			return 'That reset was already used.';
		case 'not_limited':
			return `Nothing to reset yet: you are under ${about.limit}.`;
		case 'cooldown': {
			const until = formatTime(result.cooldown_until);
			return until ? `Resets are cooling down until ${until}.` : 'Resets are cooling down. Try again later.';
		}
		case 'ineligible':
			return 'This account can’t use that reset right now.';
		default:
			return 'Claude couldn’t reset right now. Try again later.';
	}
}

export function sessionOutcome(result: ClaudeSessionResetResponse): string {
	const next = formatTime(result.next_available_at);
	switch (result.result) {
		case 'reset':
			return '5-hour limit reset.';
		case 'already_used':
			return next ? `The 5-hour reset is used until ${next}.` : 'The 5-hour reset is already used.';
		case 'not_limited':
			return 'Nothing to reset yet: you are under the 5-hour limit.';
		case 'ineligible':
			return 'This account can’t use the 5-hour reset right now.';
		default:
			return 'Claude couldn’t reset right now. Try again later.';
	}
}

export class ClaudeResets {
	status = $state<ClaudeResetsResponse | null>(null);
	hasLoaded = $state(false);
	loading = $state(false);
	loadError = $state<string | null>(null);
	claimError = $state<string | null>(null);
	outcomeMessage = $state<string | null>(null);
	armed = $state<string | null>(null);
	claiming = $state<string | null>(null);
	liveMessage = $state('');

	/**
	 * The request key of each grant's unfinished claim, by grant id. A key
	 * lives until its claim gets an answer or its own Cancel: opening another
	 * grant's confirm must not drop it, or a retry could spend a second reset.
	 */
	#pending = new SvelteMap<string, string>();

	/**
	 * The live text of the load error and the claim error shown now. Clearing
	 * an error takes its text out of the live region too, so a screen reader
	 * does not find a failure the page no longer shows (and a repeat of the
	 * same failure changes the region again, so it is announced again).
	 */
	#loadFailure = '';
	#claimFailure = '';

	#unsay(failure: string): void {
		if (failure && this.liveMessage === failure) this.liveMessage = '';
	}

	get weekly(): ClaudeWeeklyResets | null {
		return this.status?.weekly ?? null;
	}

	get session(): ClaudeSessionReset | null {
		return this.status?.session ?? null;
	}

	/**
	 * Which account the listed resets belong to (the sign-in the worker read
	 * them with): its organization and email together, opaque. Null when the
	 * CLI named neither.
	 */
	get accountKey(): string | null {
		return this.status?.account_key || null;
	}

	/**
	 * That account for the owner to read: its email, and its organization
	 * when the name says more than the email does (a personal plan's is
	 * "<email>'s Organization"; a team's tells two plans under one email apart).
	 */
	get accountLabel(): string {
		const email = this.status?.account_email || '';
		const org = this.status?.account_org || '';
		const plain = email && org.toLowerCase().includes(email.toLowerCase());
		return [email, plain ? '' : org].filter(Boolean).join(' · ');
	}

	/** Sent with a claim, so it can't spend another account's reset after a CLI sign-in switch. */
	#account(): { account_key?: string } {
		const key = this.accountKey;
		return key ? { account_key: key } : {};
	}

	get busy(): boolean {
		return this.claiming !== null;
	}

	/** Banked resets usable right now, across grants. */
	get weeklyLeft(): number {
		return (this.weekly?.grants ?? []).filter((g) => this.canUseGrant(g)).reduce((n, g) => n + g.resets_left, 0);
	}

	canUseGrant(grant: ClaudeWeeklyGrant): boolean {
		const weekly = this.weekly;
		return !!weekly?.eligible && grant.usable_now && !grant.paused && grant.resets_left > 0;
	}

	grantHint(grant: ClaudeWeeklyGrant): string {
		if (grant.resets_left === 0) return 'All used';
		if (grant.paused) return 'Paused';
		const cooldown = formatTime(this.weekly?.cooldown_until);
		if (cooldown) return `Cooling down until ${cooldown}`;
		if (!grant.usable_now && grant.use_requires_limit && !this.weekly?.at_limit)
			return `Opens at ${RESET_KINDS[grant.kind].limit}`;
		const by = formatDay(grant.ends_at);
		const left = `${RESET_KINDS[grant.kind].name}, ${grant.resets_left} of ${grant.resets_total || grant.resets_left} left`;
		return by ? `${left}, by ${by}` : left;
	}

	weeklyIneligible(): string {
		const reason = this.weekly?.ineligible_reason ?? '';
		return WEEKLY_INELIGIBLE[reason] ?? 'Not on this account';
	}

	canUseSession(): boolean {
		const s = this.session;
		return !!s?.eligible && s.available;
	}

	sessionHint(): string {
		const s = this.session;
		if (!s) return '';
		if (!s.eligible) return SESSION_INELIGIBLE[s.ineligible_reason ?? ''] ?? 'Not on this account';
		if (!s.available) {
			const next = formatTime(s.next_available_at);
			return next ? `Used, back ${next}` : 'Used this week';
		}
		return s.resets_per_week === 1 ? 'Once a week' : `${s.resets_per_week} a week`;
	}

	retryPending(grantId: string): boolean {
		return this.#pending.has(grantId) && this.claiming !== grantId;
	}

	async load(): Promise<void> {
		if (this.busy || this.loading) return;
		this.loading = true;
		this.loadError = null;
		this.#unsay(this.#loadFailure);
		try {
			const listed = this.hasLoaded;
			const before = this.accountKey;
			this.status = await getClaudeResets();
			this.hasLoaded = true;
			if (listed && before !== this.accountKey) {
				// Another account's resets now: an armed confirm or a retry key
				// from the previous list must not carry over to them. (The page
				// rebuilds its rows on the same change, closing an open confirm.)
				this.armed = null;
				this.#pending.clear();
				this.claimError = null;
				this.#unsay(this.#claimFailure);
				this.outcomeMessage = null;
			}
		} catch (error) {
			this.loadError = getErrorMessage(error);
			this.liveMessage = this.#loadFailure = `Claude resets could not be loaded. ${this.loadError}`;
		} finally {
			this.loading = false;
		}
	}

	/** Read once per sign-in while the section is open; Refresh reads again. */
	loadOnce(): void {
		if (!this.hasLoaded && !this.loadError) void this.load();
	}

	arm(id: string): void {
		if (this.busy) return;
		this.armed = id;
		this.claimError = null;
		this.#unsay(this.#claimFailure);
	}

	cancel(id: string): void {
		if (this.busy) return;
		if (this.armed === id) this.armed = null;
		this.#pending.delete(id);
		this.claimError = null;
		this.#unsay(this.#claimFailure);
	}

	async useWeekly(grantId: string): Promise<void> {
		if (this.busy) return;
		const key = this.#pending.get(grantId) ?? randomUUID();
		this.#pending.set(grantId, key);
		const kind = this.weekly?.grants.find((g) => g.id === grantId)?.kind ?? 'weekly';
		await this.#claim(grantId, `Using ${RESET_KINDS[kind].name}…`, async () => {
			const result = await claimClaudeWeeklyReset({ grant_id: grantId, idempotency_key: key, ...this.#account() });
			requireAnswer(result?.result, WEEKLY_RESULTS);
			this.#pending.delete(grantId);
			return weeklyOutcome(result, kind);
		});
	}

	async useSession(): Promise<void> {
		if (this.busy) return;
		await this.#claim(SESSION_RESET, 'Using 5-hour reset…', async () => {
			const result = await claimClaudeSessionReset(this.#account());
			requireAnswer(result?.result, SESSION_RESULTS);
			return sessionOutcome(result);
		});
	}

	async #claim(id: string, progress: string, run: () => Promise<string>): Promise<void> {
		this.claiming = id;
		this.claimError = null;
		this.outcomeMessage = null;
		this.liveMessage = progress;
		try {
			this.outcomeMessage = await run();
			this.liveMessage = this.outcomeMessage;
			this.armed = null;
		} catch (error) {
			const { shown, live } = claimFailure(error, 'The reset could not be used.');
			this.claimError = shown;
			this.liveMessage = this.#claimFailure = live;
			return;
		} finally {
			this.claiming = null;
		}
		await Promise.all([this.load(), providers.loadUsage()]);
	}
}
