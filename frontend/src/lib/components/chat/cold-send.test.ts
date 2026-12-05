import { beforeEach, describe, expect, it } from 'vitest';
import type { CacheState } from '$lib/api/limit-resume';
import {
	acknowledge,
	acknowledgedTokens,
	coldSendText,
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
		const text = coldSendText(state({ cost_comparison: {
			model: 'claude-sonnet-5', cold_resume_usd: 3.1, compaction_usd: 2.04624,
			continued_usd: 0.486655, compact_continue_usd: 2.04624 + 0.486655,
			compacted_context_tokens: 82_400, reply_tokens: 4_000, summary_tokens: 8_000,
			recommendation: 'compact'
		} }))!;
		expect(text).toContain('Compact and continue total: ~$2.54 ($2.05 compaction + $0.49 continuation)');
	});

	it('never warns on an idle-only Codex chat', () => {
		expect(coldSendText(state({ leg: 'openai_responses', cache_ttl_seconds: null,
			cache_write_ttl: null, idle_seconds: 36_000, cold: false, warn: false }))).toBeNull();
	});

	it('does not invent a model call or a cache-write charge for native compaction', () => {
		const text = coldSendText(state({ leg: 'openrouter', cost_comparison: {
			model: 'fixture', cold_resume_usd: 0.84, compaction_usd: 0,
			continued_usd: 0.2, compact_continue_usd: 0.2,
			compacted_context_tokens: 80_000, reply_tokens: 4_000, summary_tokens: 0,
			recommendation: 'compact'
		} }))!;
		expect(text).toContain('$0.00 compaction + $0.20 continuation');
		expect(text).not.toContain('summary');
		expect(text).not.toContain('cache writes');
	});
});
