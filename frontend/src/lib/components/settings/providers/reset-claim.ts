/**
 * What a usage-reset claim's failure proves. A spent reset cannot be given
 * back, so only the worker's own refusal is told as "not used"; every other
 * failure can come after the claim went through.
 */
import { getErrorMessage, isApiError } from '$lib/api/client';

const OPEN = 'may or may not have been used';
const UNREADABLE = 'The worker’s answer could not be read.';

/** Throws unless the worker answered with a result this app knows. */
export function requireAnswer(result: unknown, known: readonly string[]): void {
	if (typeof result !== 'string' || !known.includes(result)) throw new Error(UNREADABLE);
}

/**
 * The text to show for a failed claim and the one to announce. *refused* leads
 * the announcement of a refusal: a 4xx, except 408 (a timeout). A lost
 * connection, an unreadable reply and any 5xx say that it may have been used.
 */
export function claimFailure(error: unknown, refused: string): { shown: string; live: string } {
	// A body that is not JSON fails with the parser's own words.
	const detail = error instanceof SyntaxError ? UNREADABLE : getErrorMessage(error);
	if (isApiError(error) && error.status >= 400 && error.status < 500 && error.status !== 408)
		return { shown: detail, live: `${refused} ${detail}` };
	// The worker's own 502 says it already, and names the provider.
	const open = detail.includes(OPEN) ? detail : `The reset ${OPEN}. Refresh the resets to check. ${detail}`;
	return { shown: open, live: open };
}
