import { activeSession } from '$lib/stores/active-session';
import { appData } from '$lib/stores/app-data.svelte';
import { appMode, normalizeSessionMode } from '$lib/stores/sessionMode.svelte';
import { layout } from '$lib/stores/layout.svelte';
import { archivedChats } from '$lib/stores/archived-chats';
import { subagentChats } from '$lib/stores/subagent-chats';
import type { Session } from '$lib/api/client';
import { appHistory, baseHistoryState, leaveOverlays } from '$lib/navigation/app-history.svelte';
import { get } from 'svelte/store';

/** A same-origin deep link whose fallback stays in the current desktop or phone UI. */
export function sessionHref(sessionId: string, pathname: string = typeof window === 'undefined' ? '/' : window.location.pathname): string {
	// Accept pathnames only, not origins, protocol-relative URLs, queries or fragments.
	const path = pathname.startsWith('/') && !pathname.startsWith('//') && !/[\\?#\x00-\x20\x7f]/.test(pathname)
		? pathname : '/';
	return `${path}?session=${encodeURIComponent(sessionId)}`;
}

function ordinarySessionClick(event: MouseEvent): boolean {
	return !event.defaultPrevented && event.button === 0 && !event.ctrlKey && !event.metaKey
		&& !event.shiftKey && !event.altKey;
}

/** Shared session selection for the sidebar, deep links and in-app links. */
/** Leave a full-page view for the chat that was open, or new chat when none was. */
export function backToChats(): void {
	const sessionId = get(activeSession).sessionId;
	if (sessionId) openSession(sessionId);
	else layout.openChat(null);
}

/**
 * `reopen`: the chat is already open and this only reloads it with its row
 * (boot after a `/?session=` link). Not a navigation, so a send waiting on
 * that chat goes on (#1350). A different chat by then is opened as usual.
 */
export function openSession(sessionId: string, openedSession?: Session, { reopen = false }: { reopen?: boolean } = {}): void {
	// Persistent assistant homes are intentionally absent from ordinary lists.
	const session = openedSession ?? appData.current.sessions.find((row) => row.id === sessionId);
	const worktreeInfo = session?.worktree_id || session?.worktree_branch || session?.branch ? {
		worktreeId: session.worktree_id ?? null,
		worktreeBranch: session.worktree_branch ?? session.branch ?? '',
		worktreeDeleted: session.worktree_deleted ?? false,
		worktreeIntent: 'worktree' as const,
	} : null;
	appMode.set(normalizeSessionMode(session?.mode), false);
	// An archived chat opens read-only; /live corrects a row this tab lacks.
	if (session) archivedChats.mark(sessionId, session.status === 'archived');
	// A subagent's chat opens without Git or Vault controls.
	if (session?.is_worker !== undefined) subagentChats.mark(sessionId, session.is_worker);
	const select = () => {
		// Only a reopen says so; every other open calls the store as before.
		const place = [sessionId, session?.project_id, worktreeInfo,
			session?.title || null, session?.project_v2_id ?? null] as const;
		if (reopen) activeSession.switchSession(...place, { reopen: true });
		else activeSession.switchSession(...place);
		layout.openChat(sessionId);
	};
	if (layout.current.sidebarOverlay && !layout.current.sidebarCollapsed) {
		layout.setSidebarCollapsed(true);
		requestAnimationFrame(select);
	} else {
		select();
	}
}

/** Open a Task or Swarm child's transcript, known to be a subagent's chat before /live answers. */
export function openSubagentLink(event: MouseEvent, sessionId: string): void {
	if (!ordinarySessionClick(event)) return;
	subagentChats.mark(sessionId, true);
	openSessionLink(event, sessionId);
}

/**
 * What a chat link's history entry carries in `page.state`: the chat, or
 * `newChat` for the New chat a first pick was made from.
 */
type ChatHistoryState = { chatSession?: string; newChat?: true };
/** `historyChat` for an entry that stands for New chat; never a chat id. */
const NEW_CHAT = '\u0000new-chat';
/** The chat the current history entry stands for, as this module last set or followed it. */
let historyChat: string | null = null;

/** A chat's entry: the state under it, naming `sessionId` and nothing else of chat history. */
function chatEntry(base: ChatHistoryState, sessionId: string): ChatHistoryState {
	const { newChat: _newChat, ...rest } = base;
	return { ...rest, chatSession: sessionId };
}

/** New chat's entry: the state under it, without a chat. */
function newChatEntry(base: ChatHistoryState): ChatHistoryState {
	const { chatSession: _chatSession, ...rest } = base;
	return { ...rest, newChat: true };
}

/** Open New chat in place, as the New chat button does. */
function openNewChat(): void {
	activeSession.newChat();
	if (layout.current.sidebarOverlay && !layout.current.sidebarCollapsed) {
		layout.setSidebarCollapsed(true);
		requestAnimationFrame(() => layout.openChat(null));
	} else {
		layout.openChat(null);
	}
}

/**
 * Make a chat link one Back step: mark the current entry with the chat being
 * left, then push the target. Open overlays (the drawer, Settings) leave
 * first, so the chat entries land where they were opened; the shared queue
 * applies the steps in this order, each once the one before it has landed.
 */
function pushChatHistory(sessionId: string): void {
	const from = get(activeSession).sessionId;
	if (from === sessionId) return;
	leaveOverlays();
	if (from) {
		void appHistory.replace(() => {
			const base = baseHistoryState() as ChatHistoryState;
			return base.chatSession === from && !base.newChat ? null : chatEntry(base, from);
		});
	} else {
		// From New chat: the entry under the pick stands for New chat, so Back
		// returns there instead of leaving the app (the phone app closed). An
		// entry still naming the chat New chat was pressed over keeps it: New
		// chat gets an entry of its own above it.
		void appHistory.replace(() => {
			const base = baseHistoryState() as ChatHistoryState;
			return base.newChat || base.chatSession ? null : newChatEntry(base);
		});
		void appHistory.push(() => {
			const base = baseHistoryState() as ChatHistoryState;
			return base.chatSession ? newChatEntry(base) : null;
		});
	}
	void appHistory.push(() => chatEntry(baseHistoryState() as ChatHistoryState, sessionId));
	historyChat = sessionId;
}

/**
 * The phone's New chat over an open chat: one Back step, so Android Back
 * returns to that chat instead of the place before it. Call it before the new
 * chat replaces the open one.
 */
export function pushNewChatHistory(): void {
	const from = get(activeSession).sessionId;
	if (!from) return;
	leaveOverlays();
	void appHistory.replace(() => {
		const base = baseHistoryState() as ChatHistoryState;
		return base.chatSession === from && !base.newChat ? null : chatEntry(base, from);
	});
	void appHistory.push(() => newChatEntry(baseHistoryState() as ChatHistoryState));
	historyChat = NEW_CHAT;
}

/**
 * Called by AppPage whenever `page.state` changes: a Back/Forward step onto
 * a chat link's entry opens that chat. Other entries (Settings, the phone
 * drawer) carry the same chat along or none at all, so they open nothing.
 * The app's own queued steps (an overlay's entry popped before a pick's
 * entry is pushed) are not the reader's Back: the pick decides the chat.
 */
export function followChatHistory(state: unknown): void {
	if (appHistory.busy) return;
	const entry = state as ChatHistoryState | undefined;
	const id = entry?.chatSession || (entry?.newChat ? NEW_CHAT : null);
	if (!id || id === historyChat) return;
	historyChat = id;
	if (id === NEW_CHAT) {
		if (get(activeSession).sessionId) openNewChat();
	} else if (get(activeSession).sessionId !== id) openSession(id);
}

/**
 * A chat picked from a chat list (the sidebar, the phone drawer): one Back
 * step returns to the chat being left, Forward opens the pick again (#953).
 * The first pick from New chat puts New chat's entry under it, so Back
 * returns to New chat. Picking the chat already open adds no entry.
 */
export function openSessionFromList(sessionId: string): void {
	pushChatHistory(sessionId);
	openSession(sessionId);
}

/** Consume ordinary link clicks in the current app; retain native new-tab gestures. */
export function openSessionLink(event: MouseEvent, sessionId: string): void {
	if (!ordinarySessionClick(event)) return;
	event.preventDefault();
	pushChatHistory(sessionId);
	openSession(sessionId);
}
