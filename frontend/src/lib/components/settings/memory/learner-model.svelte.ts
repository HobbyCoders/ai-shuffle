/**
 * How agents learn: the learner's setup, recent passes and the guidance that
 * ships with the app (GET /learner), and the on/off switch and daily call
 * budget in the owner policy (/settings/owner-policy). What was learned is in
 * memory-model.svelte.ts with every other memory.
 */
import { api, getErrorMessage, isApiError } from '$lib/api/client';
import { agoText } from './memory-model.svelte';

export interface LearnerSetup {
	enabled: boolean;
	daily_calls_setting: number;
	daily_cap: number;
	cap_source: 'setting' | 'subscription_default' | 'metered_default';
	calls_today: number;
	/** The model the latest pass ran on (passes use each chat's own model). */
	model: string | null;
	/** How the latest pass was billed. */
	billing: 'subscription' | 'metered';
	/** Most prompt text one pass may send. */
	pass_chars: number;
	/** `reflection` (one pass per finished chat, the default) or the rollback `continuous` learner. */
	mode?: 'reflection' | 'continuous';
	/** The newest reflection, ran or skipped; null before the first one. */
	reflection?: LastReflection | null;
}

export interface LastReflection {
	at: number | null;
	outcome: 'ok' | 'error' | 'budget' | 'skipped';
	/** Why a reflection was skipped: `no_signal`, `backoff` or `busy`. */
	reason: string | null;
	/** What made the chat worth a reflection: correction, frustration, remember, friction, said before. */
	signals: string[];
	model: string | null;
	billing: string | null;
}

export interface LearnerPass {
	at: number | null;
	kind: string;
	ran: boolean;
	read: number;
	rules: { id: string; text: string | null }[];
	memories: number;
	/** Near-duplicates archived into this pass's rules. */
	merged?: number;
	moved?: number;
	/** Their text (null when the archive no longer holds it). */
	merged_rules?: { id: string; text: string | null }[];
	input_tokens: number | null;
	output_tokens: number | null;
	outcome: 'ok' | 'error' | 'budget' | 'skipped';
	error_kind: string | null;
	reason?: string | null;
	signals?: string[];
	model?: string | null;
}

export interface GuidanceBlock {
	title: string;
	text: string;
	families: string[];
}

export interface LearnerOverview {
	setup: LearnerSetup;
	activity: LearnerPass[];
	guidance: GuidanceBlock[];
}

export function setupSummary(s: LearnerSetup): string {
	if (!s.enabled) return 'Off: no learning calls';
	return `On · ${s.calls_today.toLocaleString()} of ${s.daily_cap.toLocaleString()} calls today`;
}

export function capText(s: LearnerSetup): string {
	if (s.cap_source === 'setting') return `${s.daily_cap.toLocaleString()} calls a day (your limit)`;
	return s.cap_source === 'subscription_default'
		? `${s.daily_cap.toLocaleString()} calls a day (automatic, flat-rate subscription)`
		: `${s.daily_cap.toLocaleString()} calls a day (automatic, pay-per-use provider)`;
}

const SKIP_REASONS: Record<string, string> = {
	no_signal: 'no correction, frustration, “remember this”, repeated request or repeated friction',
	backoff: 'this chat’s model is backing off after errors',
	busy: 'another learning pass was running'
};

const SIGNALS: Record<string, string> = {
	correction: 'a correction',
	frustration: 'frustration',
	remember: '“remember this”',
	friction: 'repeated friction',
	'said before': 'something you’ve said before'
};

/** "Skipped: no correction, …" for a skip reason the worker recorded. */
export function skipText(reason: string | null | undefined): string {
	const why = reason ? SKIP_REASONS[reason] : '';
	return why ? `Skipped: ${why}` : 'Skipped, no model call';
}

export function signalText(signals: readonly string[] | undefined): string {
	return (signals ?? []).map((s) => SIGNALS[s] ?? s).join(', ');
}

/** The Setup row for the newest reflection: what happened, when, on what. */
export function reflectionText(r: LastReflection | null | undefined): string {
	if (!r) return 'None yet. One runs when a chat settles.';
	const ago = agoText(r.at);
	const when = ago ? ` · ${ago}` : '';
	if (r.outcome === 'skipped') return `${skipText(r.reason)}${when}`;
	if (r.outcome === 'budget') return `Stopped: daily call limit reached${when}`;
	const how = [r.model, r.billing === 'subscription' ? 'flat-rate subscription' : r.billing ? 'pay-per-use' : '']
		.filter(Boolean)
		.join(', ');
	const head = r.outcome === 'error' ? 'Failed' : 'Ran';
	const why = r.signals.length ? ` for ${signalText(r.signals)}` : '';
	return `${head}${why}${how ? ` on ${how}` : ''}${when}`;
}

export function passSummary(p: LearnerPass): string {
	const reflection = p.kind === 'reflection';
	if (p.outcome === 'budget') return 'Stopped: daily call limit reached';
	if (p.outcome === 'skipped') return reflection ? `Reflection ${skipText(p.reason).toLowerCase()}` : 'Skipped, no model call';
	const moved = p.moved ?? 0;
	const movedText = `${moved} ${moved === 1 ? 'memory' : 'memories'} moved to the project ${moved === 1 ? "it's" : "they're"} about`;
	if (p.outcome === 'error') {
		const failed = `Failed${p.error_kind ? ` (${p.error_kind})` : ''}`;
		return moved ? `${failed} · ${movedText}` : failed;
	}
	const merged = p.merged ?? 0;
	const mergedText = `${merged} ${merged === 1 ? 'duplicate' : 'duplicates'} merged`;
	if (p.kind === 'memory-sort') return moved ? movedText : 'Checked where memories apply · none moved';
	if (p.kind === 'rule-merge') {
		if (!merged) return 'Checked for duplicates · none found';
		const into = p.rules.length;
		return `${mergedText} into ${into}`;
	}
	const parts = [
		reflection
			? `Reflected on ${p.read.toLocaleString()} ${p.read === 1 ? 'line' : 'lines'}`
			: `Read ${p.read.toLocaleString()} ${p.read === 1 ? 'entry' : 'entries'}`
	];
	const learned = p.rules.length + p.memories;
	parts.push(learned ? `${learned} ${learned === 1 ? 'memory' : 'memories'}` : 'nothing new');
	if (merged) parts.push(mergedText);
	return parts.join(' · ');
}

export function tokenText(p: LearnerPass): string {
	if (!p.input_tokens && !p.output_tokens) return '';
	return `${(p.input_tokens ?? 0).toLocaleString()} in / ${(p.output_tokens ?? 0).toLocaleString()} out tokens`;
}

const FORBIDDEN = 'Sign in as the owner to manage learning.';

function failure(e: unknown, fallback: string): string {
	return isApiError(e) && e.status === 403 ? FORBIDDEN : getErrorMessage(e, fallback);
}

export class LearnerModel {
	data = $state<LearnerOverview | null>(null);
	loading = $state(false);
	loadError = $state('');
	busy = $state(false);
	error = $state('');

	async load(): Promise<void> {
		this.loading = true;
		try {
			this.data = await api.get<LearnerOverview>('/learner');
			this.loadError = '';
		} catch (e) {
			this.loadError = failure(e, 'Could not load how agents learn.');
		} finally {
			this.loading = false;
		}
	}

	/** Owner-policy write (shared with every worker); false when it failed. */
	async setPolicy(changes: { learner_enabled?: boolean; learner_daily_calls?: number }): Promise<boolean> {
		this.busy = true;
		this.error = '';
		try {
			await api.put('/settings/owner-policy', changes);
			await this.load();
			return true;
		} catch (e) {
			this.error = failure(e, 'Could not save this setting.');
			return false;
		} finally {
			this.busy = false;
		}
	}
}
