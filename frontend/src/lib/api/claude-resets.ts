/**
 * Claude subscription resets: banked grants (weekly, 5-hour, full and Fable
 * resets, under `weekly`) and the once-a-week 5-hour reset. Mirrors the
 * `/api/v1/usage/claude/resets` routes in `app/api/usage.py`. Owner only.
 *
 * The worker reads the Claude Code CLI's current sign-in for each call and
 * never refreshes it; an expired sign-in answers 409 with a message to run a
 * Claude turn first.
 */

import { api } from './client';

export type ClaudeResetKind = 'session' | 'weekly' | 'fable' | 'full';

export interface ClaudeWeeklyGrant {
	id: string;
	label: string;
	resets_total: number;
	resets_left: number;
	starts_at: string | null;
	ends_at: string | null;
	/** Window types a reset from this grant clears. */
	clears: string[];
	/** What the grant resets. A Fable reset refills Fable and gives back its share of the week. */
	kind: ClaudeResetKind;
	gives_back_weekly: boolean;
	paused: boolean;
	usable_now: boolean;
	/** The grant can only be used while a weekly limit is hit. */
	use_requires_limit: boolean;
	blocking: string[];
}

export interface ClaudeWeeklyResets {
	eligible: boolean;
	ineligible_reason: string | null;
	at_limit: boolean;
	exhausted: string[];
	grants: ClaudeWeeklyGrant[];
	next_grant_id: string | null;
	weekly_resets_at: string | null;
	cooldown_until: string | null;
}

export interface ClaudeSessionReset {
	eligible: boolean;
	ineligible_reason: string | null;
	available: boolean;
	next_available_at: string | null;
	weekly_resets_at: string | null;
	resets_per_week: number;
}

export interface ClaudeResetsResponse {
	/** Null when the account has no weekly reset program. */
	weekly: ClaudeWeeklyResets | null;
	/** Null when the account has no 5-hour reset program. */
	session: ClaudeSessionReset | null;
	/**
	 * The account these resets belong to: the sign-in the worker read them
	 * with. `account_key` is opaque and names the organization and the email
	 * together; send it back with a claim. The other two are for display.
	 */
	account_key?: string | null;
	account_email?: string | null;
	account_org?: string | null;
}

export interface ClaudeWeeklyResetResponse {
	result: 'reset' | 'already_used' | 'not_limited' | 'cooldown' | 'ineligible' | 'unavailable';
	reason: string | null;
	resets_left: number | null;
	cleared: string[];
	weekly_resets_at: string | null;
	cooldown_until: string | null;
}

export interface ClaudeSessionResetResponse {
	result: 'reset' | 'already_used' | 'not_limited' | 'ineligible' | 'unavailable';
	next_available_at: string | null;
}

export function getClaudeResets(): Promise<ClaudeResetsResponse> {
	return api.get('/usage/claude/resets');
}

/**
 * Spend one weekly reset. Reuse `idempotency_key` when retrying a failed call.
 * `account_key` is the account the resets were listed for: the worker answers
 * 409 when Claude Code is signed in to another account or organization by now.
 */
export function claimClaudeWeeklyReset(body: {
	grant_id: string;
	idempotency_key: string;
	account_key?: string;
}): Promise<ClaudeWeeklyResetResponse> {
	return api.post('/usage/claude/resets/weekly', body);
}

/** Use the 5-hour reset. A repeat answers `already_used`. `account_key` as above. */
export function claimClaudeSessionReset(body: { account_key?: string } = {}): Promise<ClaudeSessionResetResponse> {
	return api.post('/usage/claude/resets/session', body);
}
