/**
 * Whether the chat that created a watch still exists, for the per-chat watch
 * lists (running-tasks.ts `listedInChat`).
 *
 * A chat lists only the watches it created, but a watch outlives its chat: a
 * deleted chat's watches keep running (the watch row keeps its
 * `creating_session_id`), so they are listed in every chat instead, where
 * they can still be paused or stopped.
 *
 * Proof that a chat exists comes from two places. A chat in the loaded
 * sessions list exists (the caller checks that first). Any other is looked up
 * once with `GET /sessions/{id}/state`: an answer means it exists; a 404 means
 * this worker has no such chat (deleted, or a mirror that never arrived) and
 * anything else means it could not be confirmed. Both of those list the watch
 * everywhere: the only mistake allowed is showing a watch too widely, never
 * hiding one whose chat is gone. A 404 stands while the page lives; any other
 * answer is looked up again after a while, so a chat deleted later is noticed
 * (a chat that leaves the loaded sessions list was never looked up, so it is
 * looked up at once).
 */
import { writable } from 'svelte/store';
import { api } from '$lib/api/client';

/** `true`: the chat exists. `false`: it is gone, or could not be confirmed. */
export type ChatAnswer = boolean;

/** How long an answer stands before it is looked up again. */
export const CHAT_ANSWER_TTL_MS = 120_000;
/** A lookup that has not answered by then counts as not confirmed. */
export const CHAT_LOOKUP_TIMEOUT_MS = 10_000;

interface Answer {
	exists: ChatAnswer;
	at: number;
}

const answers = writable<Record<string, Answer>>({});
let current: Record<string, Answer> = {};
answers.subscribe((value) => (current = value));
const inflight = new Set<string>();

async function lookUp(id: string): Promise<void> {
	inflight.add(id);
	const abort = new AbortController();
	const timer = setTimeout(() => abort.abort(), CHAT_LOOKUP_TIMEOUT_MS);
	let exists = false;
	let at = Date.now();
	try {
		await api.get(`/sessions/${encodeURIComponent(id)}/state`, { signal: abort.signal });
		exists = true;
	} catch (error) {
		// A refusal, a timeout or no connection: not confirmed, so its watches
		// stay listed in every chat and it is asked again later. A 404 means no
		// such chat here: a deleted chat does not come back, so it is not asked
		// again while the page lives (one expected 404 per such watch).
		exists = false;
		if ((error as { status?: number } | null)?.status === 404) at = Number.POSITIVE_INFINITY;
	} finally {
		clearTimeout(timer);
		inflight.delete(id);
	}
	answers.update((all) => ({ ...all, [id]: { exists, at } }));
}

/**
 * Look up the chats in `ids` that have no answer yet, or whose answer is
 * older than CHAT_ANSWER_TTL_MS. An old answer stands until the new one comes.
 */
function confirm(ids: Iterable<string>, now = Date.now()): void {
	for (const id of ids) {
		if (!id || inflight.has(id)) continue;
		const known = current[id];
		if (known && (known.at === Number.POSITIVE_INFINITY || now - known.at < CHAT_ANSWER_TTL_MS)) continue;
		void lookUp(id);
	}
}

/** The answer for `id`: `null` while it has never been looked up. */
export function chatAnswer(all: Readonly<Record<string, Answer>>, id: string): ChatAnswer | null {
	return all[id]?.exists ?? null;
}

export const watchChats = {
	subscribe: answers.subscribe,
	confirm
};

/** Test hook: forget every answer. */
export function __resetWatchChats(): void {
	inflight.clear();
	answers.set({});
}
