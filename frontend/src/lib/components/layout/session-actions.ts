/**
 * The chat actions shared by the header's session-title menu and the
 * sidebar row's right-click menu: copy the id, rename, fork, delete. Each one
 * reports its own outcome as a toast, so either menu only has to close itself
 * and call it.
 */
import { forkSession, getErrorMessage, type Session } from '$lib/api/client';
import { appData } from '$lib/stores/app-data.svelte';
import { activeSession } from '$lib/stores/active-session';
import { ownerAgent } from '$lib/stores/agent.svelte';
import { agentActions } from '$lib/stores/agentActions.svelte';
import { notify } from '$lib/stores/notifications';
import { platform } from '$lib/stores/platform.svelte';
import { copyText, COPY_ERROR_MESSAGE } from '$lib/utils/clipboard';
import type { ForkTarget } from './fork-targets';
import { isSnoozeDue, snoozeLabel } from './session-card-data';

/**
 * The always-on agent's conversation (#2261): both menus drop Rename (the
 * agent is renamed by talking to it) and Delete (the pinned row would open a
 * dead chat; the server refuses it too). Fork, Copy session ID and the
 * exports stay, and the title menu adds "Retire agent…", the way back.
 */
export function pinnedAgentChat(sessionId: string | null | undefined): boolean {
	return ownerAgent.isConversation(sessionId);
}

/** The confirmation "Retire agent…" opens, in plain words. */
export const RETIRE_AGENT_CONFIRM = {
	title: 'Retire agent',
	message:
		'Your agent stops, and its duties stop running. This conversation becomes an ordinary chat ' +
		'you can rename, settle or delete. You can start a new agent later from the "Runs on" menu.',
	confirmLabel: 'Retire agent'
} as const;

/** Retire the always-on agent; its conversation stays open as an ordinary chat. */
export async function retireAgent(): Promise<void> {
	try {
		await ownerAgent.retire();
		// Its actions were cancelled with it: forget the old answers and ask
		// again for the cards still drawn, so none keeps offering Approve.
		agentActions.reset();
		void agentActions.refresh();
		notify('Agent retired', { severity: 'success' });
	} catch (e) {
		// The server says why (its worker is offline, or needs an update).
		notify(getErrorMessage(e, 'Failed to retire the agent'), { severity: 'error' });
	}
}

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

const NOTICE_MS = 8000;

/**
 * Settle a chat, snooze it until `until`, or bring it back (`active`), as its
 * sidebar row does, and say so with an Undo that restores where it was.
 * `onUndo` runs as Undo is pressed. False when the change was refused.
 */
export async function moveChat(
	chat: Pick<Session, 'id' | 'is_active' | 'snoozed_until' | 'status'>,
	active: boolean,
	until: Date | null,
	onUndo?: () => void
): Promise<boolean> {
	const wasActive = !!chat.is_active || isSnoozeDue(chat, Date.now());
	const wokeAt = wasActive ? null : (chat.snoozed_until ?? null);
	const apply = async (toActive: boolean, wakeAt: string | null) => {
		try {
			await appData.setSessionActive(chat.id, toActive, wakeAt);
			return true;
		} catch (e) {
			// The server says why (owner offline, owner still syncing).
			notify.banner(getErrorMessage(e, 'Failed to update the chat'), { severity: 'error', persist: false, duration_ms: NOTICE_MS });
			return false;
		}
	};
	if (!(await apply(active, until?.toISOString() ?? null))) return false;
	const said = active ? 'Chat moved to Active' : until ? `Chat snoozed ${snoozeLabel(until.getTime(), Date.now())}` : 'Chat settled';
	notify.banner(said, {
		severity: 'success',
		persist: false,
		duration_ms: NOTICE_MS,
		action: { label: 'Undo', onClick: () => { void apply(wasActive, wokeAt); onUndo?.(); } }
	});
	return true;
}

/** The phone says "chat" everywhere. */
const noun = () => (platform.isMobile ? 'chat' : 'session');

/** Rename a chat. A blank or unchanged title does nothing. */
export async function renameSessionTo(sessionId: string, next: string, current: string): Promise<void> {
	const title = next.trim();
	if (!title || title === current.trim()) return;
	try {
		await appData.renameSession(sessionId, title);
		activeSession.setTitle(sessionId, title);
	} catch (e) {
		// The row has its old name back; so has the header if it took the new one meanwhile.
		activeSession.adoptSavedTitle(appData.current.sessions);
		// The server says why (another worker runs the chat and is offline, or needs an update).
		notify(getErrorMessage(e, `Failed to rename ${noun()}`), { severity: 'error' });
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
		notify(getErrorMessage(e, `Failed to fork ${noun()}`), { severity: 'error' });
	}
}

/** Delete a chat; the open one is replaced by a fresh composer. */
export async function deleteSessionById(sessionId: string): Promise<void> {
	try {
		await appData.deleteSession(sessionId);
		if (activeSession.current.sessionId === sessionId) activeSession.newChat();
	} catch {
		notify(`Failed to delete ${noun()}`, { severity: 'error' });
	}
}
