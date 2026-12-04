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
}

export interface FailureWording {
	headline: string;
	advice: string;
	/** The HTTP status the wording is based on, when known. */
	status: number | null;
	/** Seconds still to wait before trying again, when the provider said. */
	waitSeconds: number | null;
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

/** Seconds still to wait, from ``retry_at`` or ``retry_after_seconds``. */
export function failureWait(facts: FailureFacts, nowMs = Date.now()): number | null {
	const at = positive(facts.retry_at);
	if (at !== null) {
		const left = at - nowMs / 1000;
		return left > 0 ? left : null;
	}
	return positive(facts.retry_after_seconds);
}

/**
 * Headline and advice for a failed turn, or null when nothing about it is
 * recognisable (the caller keeps its generic wording then).
 */
export function describeFailure(facts: FailureFacts, nowMs = Date.now()): FailureWording | null {
	const status = failureStatus(facts);
	const waitSeconds = failureWait(facts, nowMs);
	const waitHint = waitSeconds !== null ? `Try again in ${formatWait(waitSeconds)}` : null;
	const word = (headline: string, advice: string): FailureWording => ({
		headline,
		advice,
		status,
		waitSeconds
	});
	if (facts.usage_limit === true) {
		return word(
			'Usage limit reached',
			waitSeconds !== null
				? `It resets in ${formatWait(waitSeconds)}. Pick another model to keep going now.`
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
	if (status === 402) {
		return word('The provider account is out of credit', 'Add credit, or pick another model.');
	}
	if (status >= 400) {
		return word(
			`The provider refused the request (HTTP ${status})`,
			'Try again, or pick another model.'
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
