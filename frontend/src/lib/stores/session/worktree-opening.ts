import { get, writable } from 'svelte/store';
import { api } from '$lib/api/client';
import { restoreMessageDocument } from '$lib/components/chat/tiptap/serialization';
import { notify } from '../notifications';
import { sessionOwnerEpoch } from '../session-owner';
import { pendingQueue } from './pending-queue';

// The draft prefix makes account changes clear the note with other tab drafts.
const key = '__aihub_draft_worktree-opening';
export interface Opening {
	id: string; project: string; shared: string | null; generation: number;
	prompt: string; paths?: string[]; dispatched?: boolean;
	/** When it was sent, for when its words come back. */
	at?: number;
}
export function pendingOpening(): Opening | null {
	try { return JSON.parse(sessionStorage.getItem(key) || 'null'); } catch { return null; }
}
// Hold the surface from the first frame, before boot has established which
// account and project may see the words. Only a validated scope enables lookup.
const initial = pendingOpening();
export const recoveringOpening = writable<{ note: Opening; ready: boolean; adopt?: (id: string) => void } | null>(
	initial?.dispatched ? { note: initial, ready: false } : null);
/**
 * The compose shows the recovery of a dispatched opening (ChatView's rule):
 * its staged branch is that opening's, even with `isCreatingWorktree` false
 * after a reload (#1756). Ask before navigation advances `generation`.
 */
export function holdsDispatchedOpening(place: { sessionId: string | null; project: string; projectV2Id: string | null },
	generation: number): boolean {
	const shown = get(recoveringOpening);
	const note = pendingOpening();
	return !!shown && !!note?.dispatched && note.id === shown.note.id && !place.sessionId
		&& place.project === note.project && place.projectV2Id === note.shared
		&& (!shown.ready || shown.note.generation === generation);
}
export function keepOpening(note: Opening) {
	try { sessionStorage.setItem(key, JSON.stringify(note)); } catch { /* storage unavailable */ }
}
export function finishOpening(id: string) {
	try { if (pendingOpening()?.id === id) sessionStorage.removeItem(key); } catch { /* unavailable */ }
}
/** Query admission only. Never replay the create, even if the check fails.
 *  `wanted`: whether to keep asking; for the page's recovery, while it is the current note. */
export async function admittedOpening(note: Opening, wanted = () => pendingOpening()?.id === note.id): Promise<string | null> {
	if (!note.dispatched) return null;
	try {
		for (let attempt = 0; attempt < 8 && wanted(); attempt++) {
			const reply = await api.post<{ session_id: string | null }>('/sessions/with-worktree/receipt', {
				client_message_id: note.id, ...(note.project ? { project_id: note.project } : { project_v2_id: note.shared })
			});
			if (reply.session_id) return reply.session_id;
			await new Promise(done => setTimeout(done, 400));
		}
	} catch { /* old worker, offline, or no longer authorized: keep the draft */ }
	return null;
}

export const MAYBE_SENT_MESSAGE = 'Your message may already have been sent. It is kept as a draft in New chat. Check your chats, and its worker and branch, before you send it again.';

/** An opening whose answer was lost, once the user has left its page: the chat
 *  it made, if the worker has it. Else its words are kept for New chat, with a
 *  warning, as nothing says that they did not arrive. */
export async function returnOpening(note: Opening): Promise<string | null> {
	const owner = sessionOwnerEpoch(), mine = () => owner === sessionOwnerEpoch();
	const id = await admittedOpening(note, mine);
	finishOpening(note.id);
	if (id || !mine()) return mine() ? id : null;
	pendingQueue.keepWords({ doc: JSON.stringify(restoreMessageDocument(note.prompt, note.paths)), at: note.at ?? Date.now() });
	notify.banner(MAYBE_SENT_MESSAGE, { severity: 'warning', persist: false, duration_ms: 12000 });
	return null;
}
