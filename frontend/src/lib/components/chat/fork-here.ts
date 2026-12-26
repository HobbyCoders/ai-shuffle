/**
 * "Fork here" — continue a session whose owning worker is unreachable.
 *
 * The chat WebSocket sends `{type:'error', session_id, offer_fork:true}` when
 * a send cannot reach the owner; the error banner then offers this action. It
 * creates a new LOCAL session carrying the mirrored transcript and opens it.
 */

import { forkSessionHere } from '$lib/api/network';
import { getErrorMessage } from '$lib/api/client';
import { openSessionFromList } from '$lib/services/session-navigation';
import { activeSession } from '$lib/stores/active-session';
import { appData } from '$lib/stores/app-data.svelte';
import { notify } from '$lib/stores/notifications';
import { platform } from '$lib/stores/platform.svelte';

export async function forkOfferedSessionHere(sessionId: string): Promise<boolean> {
	try {
		const result = await forkSessionHere(sessionId);
		activeSession.clearError();
		// The phone's Back returns to the chat that was forked.
		if (platform.isMobile) openSessionFromList(result.session_id);
		else activeSession.switchSession(result.session_id);
		void appData.loadSessions();
		return true;
	} catch (e: unknown) {
		notify.error(getErrorMessage(e, 'Could not fork the session on this worker'));
		return false;
	}
}
