import { beforeEach, describe, expect, it } from 'vitest';
import type { CacheState } from '$lib/api/limit-resume';
import {
	acknowledge,
	acknowledgedTokens,
	coldSendNotice,
	idleInWords,
	shouldWarn
} from './cold-send';

function state(over: Partial<CacheState> = {}): CacheState {
	return {
		leg: 'delegated',
		context_tokens: 412_000,
		last_call_at: 1,
		idle_seconds: 5400,
		cache_ttl_seconds: 3600,
		cache_write_ttl: '1h',
		threshold_tokens: 150_000,
		cold: true,
		large: true,
		warn: true,
		...over
	};
}

beforeEach(() => localStorage.clear());

describe('when to warn', () => {
	it('warns on a large chat with a cold cache', () => {
		expect(shouldWarn(state(), null)).toBe(true);
	});

	it('does not warn on a small chat or a warm cache', () => {
		expect(shouldWarn(state({ warn: false, large: false, context_tokens: 20_000 }), null)).toBe(false);
		expect(shouldWarn(state({ warn: false, cold: false }), null)).toBe(false);
		expect(shouldWarn(null, null)).toBe(false);
	});

	it('remembers Send anyway until the context changes materially', () => {
		acknowledge('s1', 412_000);
		expect(acknowledgedTokens('s1')).toBe(412_000);
		expect(shouldWarn(state({ context_tokens: 430_000 }), acknowledgedTokens('s1'))).toBe(false);
		expect(shouldWarn(state({ context_tokens: 470_000 }), acknowledgedTokens('s1'))).toBe(true);
		// Another chat is unaffected.
		expect(shouldWarn(state(), acknowledgedTokens('s2'))).toBe(true);
	});
});

describe('the words', () => {
	it('prints a compact total equal to the sum of the printed parts (#1500)', () => {
		const notice = coldSendNotice(state({ cost_comparison: {
			model: 'claude-sonnet-5', cold_resume_usd: 3.1, compaction_usd: 2.04624,
			continued_usd: 0.486655, compact_continue_usd: 2.04624 + 0.486655,
			compacted_context_tokens: 82_400, reply_tokens: 4_000, summary_tokens: 8_000,
			recommendation: 'compact'
		} }))!;
		expect(notice).toMatchObject({ cheaper: 'compact', compact: { price: '$2.54' }, send: { price: '$3.10' } });
		expect(notice.estimate).toContain('$2.05 to compact and $0.49 for your message');
	});

	it('says how long in one unit, and a short reply in tokens', () => {
		expect([90, 5400, 172_800, 267_480].map(idleInWords)).toEqual(['2 minutes', '2 hours', '2 days', '3 days']);
		const notice = coldSendNotice(state({ idle_seconds: 267_480, cost_comparison: {
			model: 'fixture', cold_resume_usd: 1.45, compaction_usd: 1.6, continued_usd: 0.38, compact_continue_usd: 1.98,
			compacted_context_tokens: 47_000, reply_tokens: 400, summary_tokens: 8_000, recommendation: 'send'
		} }))!;
		expect(notice.why).toContain('idle for 3 days');
		expect(notice.estimate).toContain('a summary of 8k tokens and a reply of 400 tokens');
		expect(notice).toMatchObject({ cheaper: 'send', send: { note: 'Cheaper for this message' }, compact: { note: 'Shrinks it to about 47k tokens' } });
	});

	it('names no price and no cheaper way for a model without one', () => {
		expect(coldSendNotice(state({ cost_comparison: null }))).toMatchObject({ cheaper: null, compact: { price: null }, send: { price: null } });
	});

	it('never warns on an idle-only Codex chat', () => {
		expect(coldSendNotice(state({ leg: 'openai_responses', cache_ttl_seconds: null,
			cache_write_ttl: null, idle_seconds: 36_000, cold: false, warn: false }))).toBeNull();
	});

	it('does not invent a model call or a cache-write charge for native compaction', () => {
		const text = coldSendNotice(state({ leg: 'openrouter', cost_comparison: {
			model: 'fixture', cold_resume_usd: 0.84, compaction_usd: 0,
			continued_usd: 0.2, compact_continue_usd: 0.2,
			compacted_context_tokens: 80_000, reply_tokens: 4_000, summary_tokens: 0,
			recommendation: 'compact'
		} }))!.estimate;
		expect(text).toContain('$0.00 to compact and $0.20 for your message');
		expect(text).not.toContain('summary');
		expect(text).not.toContain('cache writes');
	});
});
