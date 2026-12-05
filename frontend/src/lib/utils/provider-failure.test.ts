import { describe, expect, it } from 'vitest';
import {
	describeFailure,
	failureStatus,
	failureRetryAt,
	formatClock,
	formatWait,
	isRefusalFailure,
	isRefusalRetry,
	refusalRetryText
} from './provider-failure';

describe('failureStatus', () => {
	it('prefers the typed status, else reads "HTTP NNN" from the text', () => {
		expect(failureStatus({ api_error_status: 503, message: 'HTTP 500' })).toBe(503);
		expect(failureStatus({ message: 'provider returned HTTP 429: slow down' })).toBe(429);
		expect(failureStatus({ message: 'API Error: 500' })).toBeNull();
	});
});

describe('formatWait', () => {
	it.each([
		[0.2, '1s'],
		[45, '45s'],
		[61, '2m'],
		[3600, '1h'],
		[7800, '2h 10m']
	])('%s seconds reads %s', (seconds, text) => {
		expect(formatWait(seconds)).toBe(text);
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

describe('formatClock', () => {
	it('rounds up to the minute and names the day only when it is not today', () => {
		const now = new Date(2026, 11, 3, 15, 0, 0).getTime();
		const same = new Date(2026, 11, 3, 15, 41, 10).getTime();
		const time = (d: Date) => d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
		expect(formatClock(same, now)).toBe(time(new Date(2026, 11, 3, 15, 42)));
		const next = new Date(2026, 11, 4, 9, 0, 0);
		expect(formatClock(next.getTime(), now)).toBe(
			`${next.toLocaleDateString([], { weekday: 'short' })} ${time(next)}`
		);
	});
});

describe('describeFailure', () => {
	it('names a rate limit and gives the wait the provider asked for', () => {
		const now = new Date(2026, 11, 3, 15, 0, 0).getTime();
		const w = describeFailure({ message: 'provider returned HTTP 429: x', retry_after_seconds: 120, failed_at_ms: now }, now);
		expect(w?.headline).toBe('Rate limited by the provider');
		expect(w?.advice).toBe(`Try again after ${formatClock(now + 120_000, now)}, or pick another model.`);
	});

	it('gives generic advice for a rate limit without a wait', () => {
		expect(describeFailure({ api_error_status: 429 })?.advice).toBe(
			'Wait a minute and try again, or pick another model.'
		);
	});

	it('reads a spent usage allowance as a usage limit, not a rate limit', () => {
		const w = describeFailure({ api_error_status: 429, usage_limit: true, retry_at: 1_000 + 3600 }, 1_000_000);
		expect(w?.headline).toBe('Usage limit reached');
		expect(w?.advice).toContain(`resets at ${formatClock(4_600_000, 1_000_000)}`);
	});

	it.each([
		[500, 'The provider had a server error (HTTP 500)'],
		[529, 'The provider is overloaded'],
		[401, 'The provider rejected the sign-in'],
		[402, 'The provider refused the request (HTTP 402)'],
		[400, 'The provider refused the request (HTTP 400)']
	])('HTTP %s reads "%s"', (status, headline) => {
		expect(describeFailure({ api_error_status: status })?.headline).toBe(headline);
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

	it('returns null when nothing is recognisable', () => {
		expect(describeFailure({ message: 'something broke' })).toBeNull();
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

	it('counts down while live and records the re-sends once settled', () => {
		const data = { cause: 'rate_limited', reason: 'HTTP 429', attempt: 2, max_attempts: 3 };
		expect(refusalRetryText(data, 4, true)).toEqual({
			title: 'Rate limited',
			content: 'Retrying in 4s (attempt 2 of 3)'
		});
		expect(refusalRetryText(data, 0, true).content).toBe('Retrying now (attempt 2 of 3)');
		expect(refusalRetryText(data, null, false).content).toBe('Retried 2 times');
		expect(refusalRetryText({ cause: 'provider_error', reason: 'HTTP 500', attempt: 1 }, null, false)).toEqual({
			title: 'Provider error (HTTP 500)',
			content: 'Retried 1 time'
		});
	});
});
