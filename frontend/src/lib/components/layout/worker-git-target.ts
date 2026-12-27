/**
 * The Git target of a chat that has not started yet: the worker picked in the
 * composer (or this one) and, optionally, a checkout branch.
 *
 * MainPanel derives it from `activeTab`, which is replaced on many unrelated
 * updates. Building a new object each time re-ran the Git load effect and
 * re-fetched status several times a second; on a failing status the Git button
 * then flashed between its error glyph and its normal state. Deriving a string
 * key first keeps the target's identity until its value really changes.
 */
import type { WorkerGitTarget } from '$lib/api/git';
import { draftCheckout, type WorkerWorktrees } from '$lib/stores/session/draft-checkout';

type DraftGitTab = Parameters<typeof draftCheckout>[0];

/** A value key for the draft's worker Git target, or null when it has none. */
export function workerGitTargetKey(tab: DraftGitTab | null | undefined, worktrees?: WorkerWorktrees): string | null {
	if (!tab || tab.sessionId) return null;
	const checkout = draftCheckout(tab, worktrees);
	// Only a worktree known to be there has a state of its own. Asking for one
	// the first send still makes answers 409 until the chat exists (#803, #949);
	// its session scope takes over once the send binds the chat.
	const branch = checkout.in === 'branch' && checkout.exists ? checkout.branch : null;
	const scoped = tab.deviceIntent || (checkout.in !== 'row' && (tab.projectV2Id || branch));
	return scoped ? JSON.stringify([tab.deviceIntent?.id ?? 'local', branch]) : null;
}

export function workerGitTargetFromKey(key: string | null): WorkerGitTarget | null {
	if (!key) return null;
	const [workerId, branch] = JSON.parse(key) as [string, string | null];
	return { workerId, branch };
}

/**
 * A new chat whose first send is still setting its project up on the picked
 * worker has no checkout there yet (#1342), so it has no Git state to show.
 *
 * `setupRunning` outlasts `setupNeeded`: the need clears when the worker
 * reports the project, a moment before the setup run ends and the held
 * message goes out. Without it the worker's main checkout loads in between.
 */
export function draftSetupPending(d: { sessionId?: string | null; setupNeeded: boolean; setupRunning: boolean }): boolean {
	return d.setupNeeded || (!d.sessionId && d.setupRunning);
}
