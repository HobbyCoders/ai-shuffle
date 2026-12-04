/**
 * Plain-language wording for a provider failure: what happened and what to do.
 *
 * A failed turn's row used to show the raw error ("provider returned HTTP 500:
 * …") under an "Error" title and an "error" badge. These helpers turn the typed
 * refusal fields the abort carries (HTTP status, the wait the provider asked
 * for, whether a 429 is a spent usage allowance) into one headline and one line
 * of advice. The raw text stays available, folded underneath, for whoever needs
 * it.
 */

/** The typed fields a failure row can read; every one may be missing. */
export interface FailureFacts {
	/** The raw error text (the transcript row's content). */
	message?: string;
	api_error_status?: unknown;
	/** Seconds the provider asked to wait before another request. */
	retry_after_seconds?: unknown;
	/** Epoch seconds before which the provider will refuse again. */
	retry_at?: unknown;
	/** A spent subscription or usage allowance rather than a per-minute limit. */
	usage_limit?: unknown;
	/** When the failure happened (epoch ms): ``retry_after_seconds`` counts from it. */
	failed_at_ms?: unknown;
}

export interface FailureWording {
	headline: string;
	advice: string;
	/** The HTTP status the wording is based on, when known. */
	status: number | null;
	/** When the provider will take requests again (epoch ms), if it said and
	 *  that time is still ahead. */
	retryAtMs: number | null;
}

function positive(value: unknown): number | null {
	return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : null;
}

/** The HTTP status of the failure: the typed field, else "HTTP 503" in the text. */
export function failureStatus(facts: FailureFacts): number | null {
	const typed = positive(facts.api_error_status);
	if (typed !== null) return Math.trunc(typed);
	const match = /\bHTTP (\d{3})\b/.exec(facts.message ?? '');
	return match ? Number(match[1]) : null;
}

/** "45s", "3m", "2h 10m": a wait short enough to read at a glance. */
export function formatWait(seconds: number): string {
	const s = Math.max(1, Math.ceil(seconds));
	if (s < 60) return `${s}s`;
	const minutes = Math.ceil(s / 60);
	if (minutes < 60) return `${minutes}m`;
	const hours = Math.floor(minutes / 60);
	const rest = minutes % 60;
	return rest ? `${hours}h ${rest}m` : `${hours}h`;
}

/**
 * When the provider will take requests again (epoch ms), from ``retry_at`` or
 * from ``retry_after_seconds`` counted from the failure; null when it did not
 * say or that time has passed. A clock time, not a countdown: the row is not
 * redrawn as time passes, and "try again in 5m" read ten minutes later is wrong.
 */
export function failureRetryAt(facts: FailureFacts, nowMs = Date.now()): number | null {
	const at = positive(facts.retry_at);
	const after = positive(facts.retry_after_seconds);
	const deadline = at !== null ? at * 1000 : after !== null ? (positive(facts.failed_at_ms) ?? nowMs) + after * 1000 : null;
	return deadline !== null && deadline > nowMs ? deadline : null;
}

/** "3:42 PM", or "Fri 3:42 PM" on another day, rounded up to the minute. */
export function formatClock(ms: number, nowMs = Date.now()): string {
	const at = new Date(Math.ceil(ms / 60_000) * 60_000);
	const time = at.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
	if (at.toDateString() === new Date(nowMs).toDateString()) return time;
	return `${at.toLocaleDateString([], { weekday: 'short' })} ${time}`;
}

/** The provider's own explanation: the text after "HTTP 402: ", first line. */
function providerWords(message: string | undefined): string | null {
	const words = (message ?? '').replace(/^[\s\S]*?\bHTTP \d{3}\b:?\s*/, '').split('\n')[0].trim();
	if (!words) return null;
	return words.length > 160 ? `${words.slice(0, 157)}…` : words;
}

/**
 * Headline and advice for a failed turn, or null when nothing about it is
 * recognisable (the caller keeps its generic wording then).
 */
export function describeFailure(facts: FailureFacts, nowMs = Date.now()): FailureWording | null {
	const status = failureStatus(facts);
	const retryAtMs = failureRetryAt(facts, nowMs);
	const clock = retryAtMs !== null ? formatClock(retryAtMs, nowMs) : null;
	const waitHint = clock !== null ? `Try again after ${clock}` : null;
	const word = (headline: string, advice: string): FailureWording => ({
		headline,
		advice,
		status,
		retryAtMs
	});
	if (facts.usage_limit === true) {
		return word(
			'Usage limit reached',
			clock !== null
				? `It resets at ${clock}. Pick another model to keep going now.`
				: 'Wait for it to reset, or pick another model to keep going now.'
		);
	}
	if (status === null) return null;
	if (status === 429) {
		return word(
			'Rate limited by the provider',
			waitHint ? `${waitHint}, or pick another model.` : 'Wait a minute and try again, or pick another model.'
		);
	}
	if (status === 503 || status === 529) {
		return word(
			'The provider is overloaded',
			waitHint ? `${waitHint}.` : 'This is usually brief. Try again in a moment, or pick another model.'
		);
	}
	if (status >= 500) {
		return word(
			`The provider had a server error (HTTP ${status})`,
			waitHint ? `${waitHint}.` : 'This is usually brief. Try again in a moment.'
		);
	}
	if (status === 401 || status === 403) {
		return word(
			'The provider rejected the sign-in',
			"Check this provider's key or sign-in in Settings, then try again."
		);
	}
	if (status >= 400) {
		// Any other refusal (a 402 can be an empty balance or a request larger
		// than the balance covers; a 400 a context that is too long): only the
		// provider knows which, so its own words are the advice.
		return word(
			`The provider refused the request (HTTP ${status})`,
			providerWords(facts.message) ?? 'Try again, or pick another model.'
		);
	}
	return null;
}

/** Whether a retry card is waiting out an HTTP refusal (429 or 5xx). */
export function isRefusalRetry(data: Record<string, unknown> | undefined): boolean {
	return (
		data?.cause === 'rate_limited' ||
		(data?.cause === 'provider_error' && /^HTTP \d{3}$/.test(String(data?.reason ?? '')))
	);
}

/**
 * Whether a spent retry card's failure is a provider refusal the failure row
 * words: the retries waited out one (`isRefusalRetry`), or the terminal error
 * folded into the card carries a typed refusal (an HTTP status or a usage
 * limit) whatever the earlier retries were about. The failure row, the banner
 * and the work log all decide with this one test.
 */
export function isRefusalFailure(data: Record<string, unknown> | undefined): boolean {
	return isRefusalRetry(data) || positive(data?.api_error_status) !== null || data?.usage_limit === true;
}

/**
 * The row for a retry that is waiting out a refusal. Live, it reads
 * "Rate limited · Retrying in 4s (attempt 2 of 3)" (``remaining`` is the wait
 * left; at zero the request is on its way again). Settled, it records how many
 * re-sends the turn took.
 */
export function refusalRetryText(
	data: Record<string, unknown>,
	remaining: number | null,
	live: boolean
): { title: string; content: string } {
	const title = data.cause === 'rate_limited' ? 'Rate limited' : `Provider error (${String(data.reason)})`;
	const attempt = typeof data.attempt === 'number' ? data.attempt : null;
	if (!live) {
		const times = attempt === null ? 'Retried' : `Retried ${attempt} ${attempt === 1 ? 'time' : 'times'}`;
		return { title, content: times };
	}
	const when = remaining !== null && remaining >= 0.5 ? `Retrying in ${formatWait(remaining)}` : 'Retrying now';
	return { title, content: `${when} (attempt ${attempt ?? '?'} of ${data.max_attempts ?? '?'})` };
}
