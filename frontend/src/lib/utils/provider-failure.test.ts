import { describe, expect, it } from 'vitest';
import {
	describeFailure,
	failureStatus,
	failureRetryAt,
	formatClock,
	isRefusalFailure,
	isRefusalRetry
} from './provider-failure';

describe('failureStatus', () => {
	it('prefers the typed status, else reads "HTTP NNN" from the text', () => {
		expect(failureStatus({ api_error_status: 503, message: 'HTTP 500' })).toBe(503);
		expect(failureStatus({ message: 'provider returned HTTP 429: slow down' })).toBe(429);
		expect(failureStatus({ message: 'API Error: 500' })).toBeNull();
	});
});

describe('failureRetryAt', () => {
	it('reads retry_at, else counts retry_after_seconds from the failure, and drops a passed time', () => {
		expect(failureRetryAt({ retry_at: 1_000 + 90 }, 1_000_000)).toBe(1_090_000);
		expect(failureRetryAt({ retry_at: 900 }, 1_000_000)).toBeNull();
		expect(failureRetryAt({ retry_after_seconds: 30, failed_at_ms: 1_000_000 }, 1_010_000)).toBe(1_030_000);
		// Ten minutes after a 5-minute wait began, there is nothing left to wait for.
		expect(failureRetryAt({ retry_after_seconds: 300, failed_at_ms: 1_000_000 }, 1_600_000)).toBeNull();
		expect(failureRetryAt({ retry_after_seconds: 30 }, 5_000)).toBe(35_000);
		expect(failureRetryAt({ retry_after_seconds: 0 })).toBeNull();
	});
});

describe('describeFailure', () => {
	it('reads a spent usage allowance as a usage limit, not a rate limit', () => {
		const w = describeFailure({ api_error_status: 429, usage_limit: true, retry_at: 1_000 + 3600 }, 1_000_000);
		expect(w?.headline).toBe('Usage limit reached');
		expect(w?.advice).toContain(`resets at ${formatClock(4_600_000, 1_000_000)}`);
	});

	it("keeps the provider's own words for a refusal only it can explain", () => {
		const w = describeFailure({
			message: 'provider returned HTTP 402: This request requires more credits, or fewer max_tokens. You requested up to 64000 tokens, but can only afford 12000.'
		});
		expect(w?.headline).toBe('The provider refused the request (HTTP 402)');
		expect(w?.advice).toContain('can only afford 12000');
		expect(w?.advice).not.toMatch(/add credit/i);
		expect(describeFailure({ api_error_status: 400 })?.advice).toBe('Try again, or pick another model.');
	});
});

describe('refusal retries', () => {
	it('recognises a 429 wait and an HTTP 5xx re-send, not an in-stream error', () => {
		expect(isRefusalRetry({ cause: 'rate_limited', reason: 'HTTP 429' })).toBe(true);
		expect(isRefusalRetry({ cause: 'provider_error', reason: 'HTTP 500' })).toBe(true);
		expect(isRefusalRetry({ cause: 'provider_error', reason: 'in-stream server_error' })).toBe(false);
		expect(isRefusalRetry({ cause: 'connection_dropped' })).toBe(false);
	});

	it('lets a typed terminal refusal decide a spent card, whatever the earlier retries were about', () => {
		const inStream = { cause: 'provider_error', reason: 'in-stream server_error' };
		expect(isRefusalFailure(inStream)).toBe(false);
		expect(isRefusalFailure({ ...inStream, api_error_status: 429 })).toBe(true);
		expect(isRefusalFailure({ cause: 'connection_dropped', usage_limit: true })).toBe(true);
		expect(isRefusalFailure({ cause: 'rate_limited', reason: 'HTTP 429' })).toBe(true);
	});
});
