/**
 * The chat actions shared by the header's session-title menu and the
 * sidebar row's right-click menu: copy the id, rename, fork, delete. Each one
 * reports its own outcome as a toast, so either menu only has to close itself
 * and call it.
 */
import { forkSession, getErrorMessage } from '$lib/api/client';
import { appData } from '$lib/stores/app-data.svelte';
import { activeSession } from '$lib/stores/active-session';
import { notify } from '$lib/stores/notifications';
import { copyText, COPY_ERROR_MESSAGE } from '$lib/utils/clipboard';
import type { ForkTarget } from './fork-targets';

/** Copy the chat's id, so another chat can be pointed at this one.
 *  Call it straight from the click handler: the clipboard write needs the
 *  click's user activation. */
export async function copySessionId(sessionId: string): Promise<void> {
	try {
		await copyText(sessionId);
		notify('Session ID copied', { severity: 'success' });
	} catch {
		notify(COPY_ERROR_MESSAGE, { severity: 'error' });
	}
}

/** Rename a chat. A blank or unchanged title does nothing. */
export async function renameSessionTo(sessionId: string, next: string, current: string): Promise<void> {
	const title = next.trim();
	if (!title || title === current.trim()) return;
	try {
		await appData.renameSession(sessionId, title);
		activeSession.setTitle(sessionId, title);
	} catch {
		notify('Failed to rename session', { severity: 'error' });
	}
}

/** Fork a chat (to another worker when `target` is given) and open the fork. */
export async function forkSessionTo(sessionId: string, target?: ForkTarget): Promise<void> {
	try {
		// Moving the fork pushes its branch and syncs the other worker: say
		// it started, it can take a while.
		if (target) notify(`Forking to ${target.label}…`, { severity: 'info' });
		const result = target ? await forkSession(sessionId, undefined, target.id) : await forkSession(sessionId);
		await appData.loadSessions();
		if (result.move_error) {
			notify(`Chat forked, but it could not move to ${target?.label ?? 'that worker'}: ${result.move_error}`,
				{ severity: 'warning' });
		} else {
			notify(target ? `Chat forked to ${target.label}` : 'Chat forked', { severity: 'success' });
		}
		window.dispatchEvent(new CustomEvent('open-session', { detail: { sessionId: result.session_id } }));
	} catch (e) {
		// The server says why (for a chat another worker runs: that worker
		// is unreachable, or could not fork it), so show that.
		notify(getErrorMessage(e, 'Failed to fork session'), { severity: 'error' });
	}
}

/** Delete a chat; the open one is replaced by a fresh composer. */
export async function deleteSessionById(sessionId: string): Promise<void> {
	try {
		await appData.deleteSession(sessionId);
		if (activeSession.current.sessionId === sessionId) activeSession.newChat();
	} catch {
		notify('Failed to delete session', { severity: 'error' });
	}
}
