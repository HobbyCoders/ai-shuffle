/**
 * When a "Check for updates" request counts as answered, and whether the check
 * really ran. Settings > Updates (updates-state.svelte.ts), the sidebar's manual
 * check and the phone's Workers sheet (DesktopUpdateButton.svelte,
 * update-check-result.ts) share these rules, so they wait for the same workers
 * and say the same of them.
 */

export const CHECK_POLL_MS = 2_000;
export const CHECK_TIMEOUT_MS = 90_000;

/** A worker that has not answered may still: the kept reading of a peer can hide its answer this long. */
export const CHECK_ANSWER_MS = 45_000;

/** Phases that already say how a check ended. */
export const OUTCOME_PHASES = new Set(['available', 'ready', 'error', 'image-required', 'unsupported', 'downloading']);

/**
 * A worker's refusal while its own check or download runs
 * (app/core/update_workers.py IN_PROGRESS_REASON). That worker is waited for
 * like one that accepted, and its own result is shown, not the refusal.
 */
export const IN_PROGRESS_REASON = 'An update is already in progress';

export interface CheckedWorker {
	device_id: string;
	online: boolean;
	phase: string;
	checked_at?: number | null;
	request_pending?: boolean | null;
	providers_checking?: boolean | null;
	error?: string | null;
	message?: string | null;
}
interface CheckReceipt {
	device_id?: string;
	accepted: boolean | null;
	reason: string;
}
/** One check that was sent, and what was seen of it. */
export interface SentCheck {
	/** Each worker's `checked_at` when the check was sent, or when it was first seen queued if its status could not be read then. */
	before: Map<string, number | null>;
	/** Why a worker did not take it. One that is already checking still answers. */
	refused: ReadonlyMap<string, string>;
	/** Workers seen queued or checking since. */
	seen: Set<string>;
}

/** Read before the check is sent. */
export const checkedAt = (workers: CheckedWorker[]) => new Map(workers.filter((w) => w.online && w.phase !== 'unknown').map((w) => [w.device_id, w.checked_at ?? null]));
export function sentCheck(before: SentCheck['before'], receipts: CheckReceipt[]): SentCheck {
	const declined = receipts.flatMap((r) => (!r.accepted && r.device_id ? [[r.device_id, r.reason] as const] : []));
	return {
		before,
		refused: new Map(declined.filter(([, reason]) => reason !== IN_PROGRESS_REASON)),
		seen: new Set(declined.filter(([, reason]) => reason === IN_PROGRESS_REASON).map(([id]) => id))
	};
}

/** What went wrong, in any phase: a desktop goes back to idle, a container to "ready" when one is staged. */
export const checkError = (w: CheckedWorker) =>
	w.error || (w.phase === 'error' ? 'Update check failed' : w.phase === 'image-required' ? w.message || 'Needs a new Docker image' : '');

/** The worker's own word that the check ran: a newer `checked_at`, or having been seen at it when it reports none.
 *  A request that left the queue may have expired there. One that cannot be read says nothing. */
export function checkRan(w: CheckedWorker, sent: SentCheck): boolean {
	if (w.phase === 'unknown') return false;
	const before = sent.before.get(w.device_id);
	return typeof w.checked_at === 'number' ? before !== undefined && w.checked_at > (before ?? 0) : sent.seen.has(w.device_id);
}

/** Whether its answer may still come: queued or checking is not done, afterwards its own word that the check ran is,
 *  or a reason why not. One that says neither is waited for as long as a kept reading of a peer can hide its answer.
 *  Also notes that it was seen at it: call it for every worker of every reading. */
export function checkAwaited(w: CheckedWorker, sent: SentCheck, elapsed: number): boolean {
	if (!w.online) return false;
	// A worker already checking refuses a second check ("already in progress"),
	// but its check can still find an update: wait for it either way.
	if (w.phase === 'checking' || w.request_pending) {
		sent.seen.add(w.device_id);
		if (!sent.before.has(w.device_id)) sent.before.set(w.device_id, w.checked_at ?? null);
		return true;
	}
	// Waited for, but no sign that the app's own check ran.
	if (w.providers_checking) return true;
	return !(OUTCOME_PHASES.has(w.phase) || !!checkError(w) || sent.refused.has(w.device_id) || checkRan(w, sent)) && elapsed < CHECK_ANSWER_MS;
}
