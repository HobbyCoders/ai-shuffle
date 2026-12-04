import { describe, expect, it } from 'vitest';
import {
	describeFailure,
	failureStatus,
	failureWait,
	formatWait,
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

describe('failureWait', () => {
	it('counts down to retry_at, else uses retry_after_seconds', () => {
		expect(failureWait({ retry_at: 1_000 + 90 }, 1_000_000)).toBe(90);
		expect(failureWait({ retry_at: 900 }, 1_000_000)).toBeNull();
		expect(failureWait({ retry_after_seconds: 30 })).toBe(30);
		expect(failureWait({ retry_after_seconds: 0 })).toBeNull();
	});
});

describe('describeFailure', () => {
	it('names a rate limit and gives the wait the provider asked for', () => {
		const w = describeFailure({ message: 'provider returned HTTP 429: x', retry_after_seconds: 120 });
		expect(w?.headline).toBe('Rate limited by the provider');
		expect(w?.advice).toBe('Try again in 2m, or pick another model.');
	});

	it('gives generic advice for a rate limit without a wait', () => {
		expect(describeFailure({ api_error_status: 429 })?.advice).toBe(
			'Wait a minute and try again, or pick another model.'
		);
	});

	it('reads a spent usage allowance as a usage limit, not a rate limit', () => {
		const w = describeFailure({ api_error_status: 429, usage_limit: true, retry_at: 1_000 + 3600 }, 1_000_000);
		expect(w?.headline).toBe('Usage limit reached');
		expect(w?.advice).toContain('resets in 1h');
	});

	it.each([
		[500, 'The provider had a server error (HTTP 500)'],
		[529, 'The provider is overloaded'],
		[401, 'The provider rejected the sign-in'],
		[402, 'The provider account is out of credit'],
		[400, 'The provider refused the request (HTTP 400)']
	])('HTTP %s reads "%s"', (status, headline) => {
		expect(describeFailure({ api_error_status: status })?.headline).toBe(headline);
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
