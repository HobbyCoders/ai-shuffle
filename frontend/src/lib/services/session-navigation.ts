import { activeSession } from '$lib/stores/active-session';
import { appData } from '$lib/stores/app-data.svelte';
import { appMode, normalizeSessionMode } from '$lib/stores/sessionMode.svelte';
import { layout, viewOwnsPanel, type ActiveView, type ViewType } from '$lib/stores/layout.svelte';
import { platform } from '$lib/stores/platform.svelte';
import { archivedChats } from '$lib/stores/archived-chats';
import { subagentChats } from '$lib/stores/subagent-chats';
import type { Session } from '$lib/api/client';
import { appHistory, asFollower, baseHistoryState, leaveOverlays, type OverlayEntry } from '$lib/navigation/app-history.svelte';
import { noteHomeEntry, phoneHome, stepsToHome } from '$lib/navigation/phone-home.svelte';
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

type PageType = Exclude<ViewType, 'session' | 'board' | 'settings'>;

/**
 * What a chat link's history entry carries in `page.state`: the chat, or
 * `newChat` for the New chat a first pick was made from. The phone's pages
 * (Agents, Files, Docs) are entries too, named by `featurePage`; the web UI
 * keeps the sidebar beside a page and adds none. `home` is the phone's chat
 * list, under all of them (navigation/phone-home).
 */
type ChatHistoryState = { chatSession?: string; newChat?: true; featurePage?: PageType; home?: true };
const HOME: ChatHistoryState = { home: true };
/** `historyChat` for an entry that stands for New chat; never a chat id. */
const NEW_CHAT = '\u0000new-chat';
/** The chat the current history entry stands for, as this module last set or followed it. */
let historyChat: string | null = null;

/** A chat's entry: the state under it, naming `sessionId` and nothing else of chat history. */
function chatEntry(base: ChatHistoryState, sessionId: string): ChatHistoryState {
	const { newChat: _newChat, featurePage: _page, home: _home, ...rest } = base;
	return { ...rest, chatSession: sessionId };
}

/** New chat's entry: the state under it, without a chat. */
function newChatEntry(base: ChatHistoryState): ChatHistoryState {
	const { chatSession: _chatSession, featurePage: _page, home: _home, ...rest } = base;
	return { ...rest, newChat: true };
}

/** The phone's feature page `view` is; null for a chat, Settings (an overlay) and all of the web UI. */
function phonePage(view: ActiveView | null | undefined): PageType | null {
	return platform.isMobile && view && viewOwnsPanel(view.type) && view.type !== 'settings' ? (view.type as PageType) : null;
}

/** The chat or New chat on screen, or under the page on screen. */
function chatPlace(sessionId: string | null): ChatHistoryState {
	return sessionId ? chatEntry({}, sessionId) : newChatEntry({});
}

const samePlace = (a: ChatHistoryState, b: ChatHistoryState) =>
	!!a.home === !!b.home && a.featurePage === b.featurePage && (!!a.featurePage || (a.chatSession === b.chatSession && !!a.newChat === !!b.newChat));

/** Name the current entry's place, unless it already names one. Settings' entries name none. */
function namePlace(place: ChatHistoryState): void {
	if (!place.featurePage && !place.home) historyChat = place.chatSession ?? NEW_CHAT;
	void appHistory.replace(
		(current) => (current.settingsOpen || current.chatSession || current.newChat || current.featurePage || current.home ? null : { ...current, ...place }),
		place.home ? noteHomeEntry : undefined
	);
}

/** Leave home for a place with an entry of its own: the entry under it is home's. */
function leaveHome(): void {
	phoneHome.open = false;
	void appHistory.replace(() => ((baseHistoryState() as ChatHistoryState).home ? null : { ...HOME }), noteHomeEntry);
}

/** Show home. A page over it closes, so what is under home is always a chat. */
function showHome(): void {
	phoneHome.open = true;
	if (viewOwnsPanel(layout.current.activeView?.type)) {
		const open = get(activeSession).sessionId;
		asFollower(() => layout.openChat(open));
	}
}

/**
 * Phone: go home from a chat or a page, taking every step over home away. Home
 * shows at once; the history steps follow. An app that was opened over no home
 * entry makes this one home.
 */
export function goHome(): void {
	if (!platform.isMobile || phoneHome.open) return;
	leaveOverlays();
	showHome();
	void appHistory.back(stepsToHome, () => stepsToHome() > 0);
	void appHistory.replace(() => ((baseHistoryState() as ChatHistoryState).home ? null : { ...HOME }), noteHomeEntry);
}

/** The phone's Back button on a page: the reader's own Back step, or home when there is none. */
export function stepBack(): void {
	if (stepsToHome() > 0) history.back();
	else goHome();
}

/**
 * Phone, once the app has loaded: the entry it loaded on names what is on
 * screen, so Back and Forward onto it show that place again. SvelteKit empties
 * the state of the entry a document loads on.
 */
export function nameLoadedPlace(): void {
	const view = layout.current.activeView;
	if (view?.type === 'settings') return;
	if (phoneHome.open) return namePlace(HOME);
	const featurePage = phonePage(view);
	const place: ChatHistoryState = featurePage ? { featurePage } : chatPlace(get(activeSession).sessionId);
	if (stepsToHome() > 0) return namePlace(place);
	// Opened by a link: home goes under the chat, so Back leads to it.
	if (!featurePage) historyChat = place.chatSession ?? NEW_CHAT;
	void appHistory.replace(() => ({ ...HOME }), noteHomeEntry);
	void appHistory.push(() => place);
}

/** Phone: Settings opens from an address, so the loaded entry becomes home's, under it. */
export function placeUnderSettings(): void {
	void appHistory.replace(() => ({ ...HOME }), noteHomeEntry);
}

/**
 * Phone: the view changed from `left` to `view`, with a feature page or
 * Settings on either side. A page is one Back step like a picked chat: the entry
 * left names what was on it, and the new place gets its own, unless the app
 * already stands on that place's entry (a pick pushed it, or Settings closed
 * onto it). Two chats after each other are `pushChatHistory`'s.
 */
export function recordPlace(left: ActiveView | null, view: ActiveView | null, settings: OverlayEntry): void {
	if (appHistory.following) return;
	const paged = (at: ActiveView | null) => viewOwnsPanel(at?.type);
	if (left?.type === view?.type || (!paged(left) && !paged(view))) return;
	const fromHome = phoneHome.open;
	phoneHome.open = false;
	const leftPage = phonePage(left);
	const toSettings = view?.type === 'settings';
	const toPage = phonePage(view);
	// Settings keeps its entries under a page opened from it (Cloud's docs link),
	// so Back returns to it; for a chat it closes, as from the sidebar.
	const overSettings = left?.type === 'settings' && !!toPage;
	leaveOverlays(overSettings ? settings : undefined);
	if (overSettings) settings.covered();
	const target: ChatHistoryState = toPage ? { featurePage: toPage } : chatPlace(view?.sessionId ?? null);
	if (left?.type !== 'settings') {
		const from: ChatHistoryState = fromHome ? HOME : leftPage ? { featurePage: leftPage } : chatPlace(get(activeSession).sessionId);
		if (!leftPage && !fromHome) historyChat = from.chatSession ?? NEW_CHAT;
		void appHistory.replace(() => {
			const base = baseHistoryState() as ChatHistoryState;
			// A page's entry already names it; a chat's may name the New chat it was started from.
			// A Settings link has put home under it already (placeUnderSettings).
			return base.featurePage || (toSettings && base.home) || samePlace(base, from) || (!toSettings && samePlace(base, target)) ? null : { ...from };
		}, fromHome ? noteHomeEntry : undefined);
	}
	if (toSettings) return;
	if (!toPage) historyChat = target.chatSession ?? NEW_CHAT;
	void appHistory.push(() => (samePlace(baseHistoryState() as ChatHistoryState, target) ? null : target));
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
	if (from === sessionId && !phoneHome.open) return;
	leaveOverlays();
	if (phoneHome.open) leaveHome();
	else if (from) {
		void appHistory.replace(() => {
			const base = baseHistoryState() as ChatHistoryState;
			// A pick from a phone page: its entry stays the page's.
			if (base.featurePage) return null;
			return base.chatSession === from && !base.newChat ? null : chatEntry(base, from);
		});
	} else {
		// From New chat: the entry under the pick stands for New chat, so Back
		// returns there instead of leaving the app (the phone app closed). An
		// entry still naming the chat New chat was pressed over keeps it: New
		// chat gets an entry of its own above it.
		void appHistory.replace(() => {
			const base = baseHistoryState() as ChatHistoryState;
			return base.newChat || base.chatSession || base.featurePage ? null : newChatEntry(base);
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
 * Open a chat the reader did not pick from a list: a fork, a tapped
 * notification, a task's transcript. On the phone every chat opened is a Back
 * step; the web UI opens it in place.
 */
export function visitSession(sessionId: string): void {
	if (platform.isMobile) openSessionFromList(sessionId);
	else openSession(sessionId);
}

/**
 * The phone's New chat over an open chat: one Back step, so Android Back
 * returns to that chat instead of the place before it. Call it before the new
 * chat replaces the open one.
 */
export function pushNewChatHistory(): void {
	const from = get(activeSession).sessionId;
	if (!from && !phoneHome.open) return;
	leaveOverlays();
	if (phoneHome.open || !from) leaveHome();
	else void appHistory.replace(() => {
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
 * On the phone an entry can also stand for a page, and a page covers the chat:
 * landing on the chat's entry then shows the chat that was open under it.
 */
export function followChatHistory(state: unknown): void {
	if (appHistory.busy) return;
	const entry = state as (ChatHistoryState & { settingsOpen?: unknown }) | undefined;
	if (entry?.home) {
		showHome();
		return;
	}
	if (entry?.chatSession || entry?.newChat || entry?.featurePage || entry?.settingsOpen) phoneHome.open = false;
	const shown = phonePage(layout.current.activeView);
	const place = platform.isMobile ? entry?.featurePage : undefined;
	if (place) {
		if (place !== shown) asFollower(() => layout.openFeaturePage(place));
		return;
	}
	const id = entry?.chatSession || (entry?.newChat ? NEW_CHAT : null);
	if (!id || (id === historyChat && !shown)) return;
	const kept = id === historyChat;
	historyChat = id;
	const open = get(activeSession).sessionId;
	asFollower(() => {
		// The entry already stood for the chat under the page, whatever it was
		// named when written (a New chat whose first message made it a chat).
		if (kept) layout.openChat(open);
		else if (id === NEW_CHAT) {
			if (open) openNewChat();
			else if (shown) layout.openChat(null);
		} else if (open !== id) openSession(id);
		else if (shown) layout.openChat(id);
	});
}

/**
 * A chat picked from a chat list (the sidebar, the phone's home): one Back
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
