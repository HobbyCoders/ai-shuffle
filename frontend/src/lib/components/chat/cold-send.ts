/**
 * The warning before a costly send (#1831).
 *
 * When a chat's context is large and its provider cache has gone cold
 * (`GET /sessions/{id}/cache-state` says `warn`), the next message makes the
 * provider read the whole conversation again at full price. The composer says
 * so in plain words and offers "Compact first" beside "Send anyway", each with
 * its price (ColdSendCard). Thresholds
 * live on the backend (app/core/send_cost.py): at least 150k tokens and a
 * per-route idle policy. ChatGPT subscriptions have no idle expiry; Claude Code
 * normally gets one hour, or five minutes when the last real call used credits.
 *
 * "Send anyway" is remembered per chat, with the context size it was given
 * for, until the context changes materially (`materiallyChanged`).
 */
import type { CacheState } from '$lib/api/limit-resume';

const ACK_KEY = 'aishuffle.coldSendAck';
/** A change of at least this many tokens, or this fraction, is material. */
export const MATERIAL_TOKENS = 50_000;
export const MATERIAL_RATIO = 0.25;

/** "410k tokens", "1.2M tokens", "400 tokens". */
export function tokensInWords(tokens: number): string {
	if (tokens < 1000) return `${tokens} tokens`;
	if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(1).replace(/\.0$/, '')}M tokens`;
	return `${Math.round(tokens / 1000)}k tokens`;
}

/** "3 days", "2 hours", "45 minutes". */
export function idleInWords(seconds: number): string {
	const words = (count: number, unit: string) => `${count} ${unit}${count === 1 ? '' : 's'}`;
	const minutes = Math.max(1, Math.round(seconds / 60));
	if (minutes < 60) return words(minutes, 'minute');
	const hours = Math.round(minutes / 60);
	return hours < 48 ? words(hours, 'hour') : words(Math.round(hours / 24), 'day');
}

/** One of the two ways on: what it costs, and what it does. */
export interface ColdSendWay { price: string | null; note: string }
export interface ColdSendNotice {
	/** Why it asks. */
	why: string;
	compact: ColdSendWay;
	send: ColdSendWay;
	/** The lower total for this message; null when the model has no price. */
	cheaper: 'compact' | 'send' | null;
	/** How the prices were worked out, or why there are none. */
	estimate: string;
}

/** What to ask, or null when there is nothing to say. */
export function coldSendNotice(state: CacheState): ColdSendNotice | null {
	if (!state.warn || !state.context_tokens) return null;
	const size = tokensInWords(state.context_tokens);
	const why = state.idle_seconds
		? `This chat has been idle for ${idleInWords(state.idle_seconds)}, so sending will likely re-read all ${size} of it.`
		: `Sending will likely re-read all ${size} of this chat.`;
	const cost = state.cost_comparison;
	if (!cost) return {
		why, cheaper: null,
		compact: { price: null, note: 'Shrinks the history' },
		send: { price: null, note: 'Re-reads everything' },
		estimate: 'This model has no known price, so the two costs cannot be compared.'
	};
	const usd = (value: number) => `$${value.toFixed(2)}`;
	// Round the two parts to cents first and print their sum as the total, so
	// the printed parts always add up to the printed total (#1500).
	const cents = (value: number) => Math.round(value * 100);
	const compactionCents = cents(cost.compaction_usd);
	const continuedCents = cents(cost.continued_usd);
	const kept = tokensInWords(cost.compacted_context_tokens);
	const writes = state.leg === 'delegated' && state.cache_write_ttl
		? `Includes ${state.cache_write_ttl === '5m' ? '5-minute' : '1-hour'} cache writes and assumes no cache hits.`
		: 'Assumes no cache hits.';
	const compactWins = cost.recommendation === 'compact';
	return {
		why,
		cheaper: compactWins ? 'compact' : 'send',
		compact: {
			price: usd((compactionCents + continuedCents) / 100),
			note: compactWins ? `Cheaper, and shrinks it to about ${kept}` : `Shrinks it to about ${kept}`
		},
		send: { price: usd(cost.cold_resume_usd), note: compactWins ? 'Re-reads everything' : 'Cheaper for this message' },
		estimate: `Compact first is ${usd(compactionCents / 100)} to compact and ${usd(continuedCents / 100)} for your message. ` +
			`Prices are for ${cost.model}, assuming ${cost.summary_tokens ? `a summary of ${tokensInWords(cost.summary_tokens)} and ` : ''}a reply of ${tokensInWords(cost.reply_tokens)}. ` +
			`${writes} Later messages are extra${compactWins ? '.' : ', and compacting may save on those.'}`
	};
}

export function materiallyChanged(acknowledged: number, current: number): boolean {
	const diff = Math.abs(current - acknowledged);
	return diff >= MATERIAL_TOKENS || diff >= acknowledged * MATERIAL_RATIO;
}

function readAll(): Record<string, number> {
	try {
		const raw = globalThis.localStorage?.getItem(ACK_KEY);
		const parsed: unknown = raw ? JSON.parse(raw) : {};
		return parsed && typeof parsed === 'object' ? (parsed as Record<string, number>) : {};
	} catch {
		return {};
	}
}

/** The context size "Send anyway" was given for in this chat, if any. */
export function acknowledgedTokens(sessionId: string): number | null {
	const value = readAll()[sessionId];
	return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

export function acknowledge(sessionId: string, tokens: number): void {
	try {
		const all = readAll();
		all[sessionId] = tokens;
		// Keep the newest 200 chats.
		const keys = Object.keys(all);
		for (const key of keys.slice(0, Math.max(0, keys.length - 200))) delete all[key];
		globalThis.localStorage?.setItem(ACK_KEY, JSON.stringify(all));
	} catch {
		/* storage full or unavailable: the warning shows again next time */
	}
}

/** Whether to warn before this send. */
export function shouldWarn(state: CacheState | null, acknowledged: number | null): boolean {
	if (!state?.warn || !state.context_tokens) return false;
	return acknowledged === null || materiallyChanged(acknowledged, state.context_tokens);
}
