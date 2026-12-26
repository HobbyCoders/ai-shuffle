import { get, writable } from 'svelte/store';
import { api } from '$lib/api/client';
import { draftsChanged } from './draft-persistence';

// The draft prefix makes account changes clear the note with other tab drafts.
export const OPENING_KEY = '__aihub_draft_worktree-opening';
const key = OPENING_KEY;
export interface Opening {
	id: string; project: string; shared: string | null; generation: number;
	prompt: string; paths?: string[]; dispatched?: boolean;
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
	draftsChanged();
}
export function finishOpening(id: string) {
	try { if (pendingOpening()?.id === id) sessionStorage.removeItem(key); } catch { /* unavailable */ }
	draftsChanged();
}
/** Query admission only. Never replay the create, even if the check fails. */
export async function admittedOpening(note: Opening): Promise<string | null> {
	if (!note.dispatched) return null;
	try {
		for (let attempt = 0; attempt < 8 && pendingOpening()?.id === note.id; attempt++) {
			const reply = await api.post<{ session_id: string | null }>('/sessions/with-worktree/receipt', {
				client_message_id: note.id, ...(note.project ? { project_id: note.project } : { project_v2_id: note.shared })
			});
			if (reply.session_id) return reply.session_id;
			await new Promise(done => setTimeout(done, 400));
		}
	} catch { /* old worker, offline, or no longer authorized: keep the draft */ }
	return null;
}
