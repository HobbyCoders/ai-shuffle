/**
 * Session Init — Initialization and destruction lifecycle.
 *
 * Handles:
 * - init() / destroy() lifecycle
 * - Session-restore guards (sessionStorage-based)
 *
 * Plain .ts file — no $state/$derived/$effect runes (rune-free so it can be imported before component init).
 */

import type { ActiveSessionState, PersistedSession } from '../active-session';
import type { InternalMutableState } from './ws-message-handlers';
// V2 Phase 1: the SSE-fed reducer owns the transcript; destroy() tears its feed down.
import { feedController } from './v2/feed-controller';
import { TAB_ACTIVE_SESSION_KEY } from '../device-id';
import { checkoutFields, pickOf } from './draft-checkout';
import { resolvePersistedProject } from './session-project';
import { normalizeSessionMode } from '../sessionMode.svelte';
import { DEFAULT_CONTEXT_WINDOW_CHOICE } from '$lib/constants/model-context';
import { ALL_BINDING_UNHYDRATED, restoreComposerBinding } from './composer-binding';
import { hasComposerDraft } from './composer-suggestion';
import { flushPendingDraft, readDraft } from './draft-persistence';
import { joinDrafts } from '$lib/components/chat/tiptap/serialization';

// ─── Interfaces ──────────────────────────────────────────────────────────────

export interface SessionInitDeps {
	update: (fn: (s: ActiveSessionState) => ActiveSessionState) => void;
	getState: () => ActiveSessionState;
	notifySubscribers: () => void;
	defaultState: () => ActiveSessionState;
	setState: (s: ActiveSessionState) => void;
	internal: InternalMutableState;

	// External modules
	wsConn: {
		activate: () => void;
		connect: () => void;
		disconnect: () => void;
		destroy: () => void;
	};
	switcher: {
		loadSelectionFromBackend: () => Promise<{ selectedProfile?: string; selectedProject?: string } | null>;
		loadPersistedSession: () => Promise<import('../active-session').PersistedSession | null>;
		getPersistedProfile: () => string;
		getPersistedProject: () => string;
		getPersistedWorktreeIntent: (projectId:string, projectV2Id:string | null) => 'local' | 'worktree';
		projectRejectsWorktrees: (projectId: string, projectV2Id?: string | null) => boolean;
		refreshSessionMetadata: (sessionId: string) => Promise<void>;
		destroy: () => void;
	};
	appData: {
		loadSessions: () => void;
	};
	disconnect: () => void;
	persistSession: () => void;
	persistTimer: {
		get: () => ReturnType<typeof setTimeout> | null;
		clear: () => void;
	};
}

// ─── Session-restore guards ─────────────────────────────────────────────────
// IMPORTANT: These use sessionStorage, NOT module-level variables.
// Module-level `let` variables in .svelte.ts files reset when the component
// remounts (Svelte re-evaluates the module), which defeated the previous
// design.  sessionStorage survives module re-evaluation and component
// destroy/init cycles within the same browser tab.

const SKIP_RESTORE_KEY = '__aihub_skipSessionRestore';
const INIT_GEN_KEY = '__aihub_initGeneration';

function getSkipRestore(): boolean {
	if (typeof window === 'undefined') return false;
	return sessionStorage.getItem(SKIP_RESTORE_KEY) === '1';
}

/**
 * The chat this page load is going to reopen: a `/?session=` link, or this tab's
 * own saved chat (and no "New chat" told it to stay new). Read synchronously, so
 * the first frame after a reload can show that chat loading, before init's first
 * round trip adopts it. The title is the saved one, empty for a link to another
 * chat.
 */
export function tabRestoreTarget(): { sessionId: string; title: string } | null {
	if (typeof window === 'undefined') return null;
	const saved = savedTabChat();
	const linked = new URLSearchParams(window.location.search).get('session');
	if (linked) return { sessionId: linked, title: linked === saved?.sessionId ? saved.title : '' };
	return saved && !getSkipRestore() ? saved : null;
}

/** This tab's saved chat, if the slot holds one that can be read. */
function savedTabChat(): { sessionId: string; title: string } | null {
	try {
		const raw = sessionStorage.getItem(TAB_ACTIVE_SESSION_KEY);
		const saved = raw ? JSON.parse(raw) : null;
		if (!saved || typeof saved.sessionId !== 'string' || !saved.sessionId) return null;
		return { sessionId: saved.sessionId, title: typeof saved.title === 'string' ? saved.title : '' };
	} catch {
		return null;
	}
}

/**
 * Whether this page load is going to reopen a chat, so the store starts in the
 * restore window and the first frame after a reload shows that chat loading.
 * Waiting for init's first round trip painted the new-chat screen for up to 1.5s
 * first (found by the reload-midstream journey). init clears the window on every
 * path that ends up restoring nothing.
 */
/**
 * This tab's own saved compose (an unbound new chat), if the slot holds one.
 * "New chat" makes a reload skip the saved-chat restore, but the compose it
 * opened is still this tab's own: a project picked there comes back with the
 * draft typed in it. A new tab has no slot, so it never borrows one.
 */
function savedTabCompose(): PersistedSession | null {
	try {
		const raw = sessionStorage.getItem(TAB_ACTIVE_SESSION_KEY);
		const saved = raw ? JSON.parse(raw) : null;
		return saved && typeof saved === 'object' && !saved.sessionId ? saved as PersistedSession : null;
	} catch {
		return null;
	}
}

export function tabWillRestoreChat(): boolean {
	return tabRestoreTarget() !== null;
}

export function setSkipRestore(value: boolean) {
	if (typeof window === 'undefined') return;
	if (value) {
		sessionStorage.setItem(SKIP_RESTORE_KEY, '1');
	} else {
		sessionStorage.removeItem(SKIP_RESTORE_KEY);
	}
}

/** Navigation epoch: session adoption during a send does not advance it. */
export function getInitGeneration(): number {
	if (typeof window === 'undefined') return 0;
	return parseInt(sessionStorage.getItem(INIT_GEN_KEY) || '0', 10);
}

export function bumpInitGeneration(): number {
	const next = getInitGeneration() + 1;
	if (typeof window !== 'undefined') {
		sessionStorage.setItem(INIT_GEN_KEY, String(next));
	}
	return next;
}

// A send can create its chat before init's preferences arrive (#821). Keep
// this claim separate from the navigation epoch: adopting one's own new chat
// is NOT navigation (ChatInput uses that distinction for draft recovery and
// collapsing the phone composer). AppPage retires it after both boot reconciles.
// The lifetime belongs to the original init, but a send belongs to its CURRENT
// navigation generation: New Chat can advance it while boot still awaits tags.
let bootSend: { generation: number; pendingSends: Map<symbol, number>; projectPicked: boolean } | null = null;

export function claimBootSend(): symbol | null {
	if (!bootSend) return null;
	const claim = Symbol('boot-send');
	bootSend.pendingSends.set(claim, getInitGeneration());
	return claim;
}

export function releaseBootSend(claim: symbol | null): void {
	if (claim !== null) bootSend?.pendingSends.delete(claim);
}

export function hasBootSendClaim(generation: number): boolean {
	return generation === getInitGeneration() && !!bootSend &&
		[...bootSend.pendingSends.values()].includes(generation);
}

/**
 * The user picked (or cleared) the new chat's project while boot's first loads
 * ran (#930). A slow boot shows the new-session screen well before AppPage's
 * landing reconcile; resetting that compose to a fresh chat there threw the
 * pick away, and the first send went out with no project.
 */
export function noteBootProjectPick(): void {
	if (bootSend?.generation === getInitGeneration()) bootSend.projectPicked = true;
}

export function hasBootProjectPick(generation: number): boolean {
	return bootSend?.generation === generation && bootSend.projectPicked;
}

/** The lane, project and checkout a boot project pick set on the compose. */
function pickedCheckout(s: ActiveSessionState) {
	const { mode, project, projectV2Id, workspaceProjectIds, worktreeIntent, worktreeBranch, worktreeCreateNewBranch,
		worktreeBaseBranch, worktreeId, worktreeMode, selectedWorktreeBranch, worktreeDeleted } = s;
	return { mode, project, projectV2Id, workspaceProjectIds, worktreeIntent, worktreeBranch, worktreeCreateNewBranch,
		worktreeBaseBranch, worktreeId, worktreeMode, selectedWorktreeBranch, worktreeDeleted };
}

export function finishBootReconciliation(generation: number): void {
	if (bootSend?.generation === generation) bootSend = null;
}

/**
 * The draft of a chat boot adopts under a composer that mounted first. Until
 * now that composer had no chat, so the store holds only its own first state:
 * an empty document once its debounced save has run, or words typed while boot
 * loaded. Neither may hide this chat's saved draft, and neither may be lost
 * (#1031).
 */
function draftForAdoptedChat(sessionId: string, composed: string): string {
	const saved = readDraft(sessionId) ?? '';
	if (!hasComposerDraft(composed)) return hasComposerDraft(saved) ? saved : '';
	return hasComposerDraft(saved) ? joinDrafts(saved, composed) : composed;
}

// ─── Factory ─────────────────────────────────────────────────────────────────

export function createSessionInit(deps: SessionInitDeps) {
	const {
		update, notifySubscribers, defaultState, setState,
		wsConn, switcher,
		disconnect: disconnectFn, persistTimer,
	} = deps;

	/** Mounts and teardowns so far: tells a navigation during init from a destroy(). */
	let lifecycle = 0;

	function openSocket(): void {
		wsConn.activate();
		wsConn.connect();
	}

	// ─── init ────────────────────────────────────────────────────────

	/**
	 * @param options.deepLinkSessionId A `/?session=<id>` link this load opens.
	 *   It is adopted as the open session before anything awaits, and the
	 *   tab's previously open chat is not restored at all: otherwise that chat's
	 *   title, sidebar highlight and composer showed (and took sends) until the
	 *   link opened after the first loads.
	 */
	/**
	 * The lane, project and checkout of a saved unbound compose, as the restore
	 * below puts them back (a compose is a project session only when it was
	 * saved with the project the user picked there).
	 */
	/** The checkout a saved chat or compose holds. A compose keeps its own
	 *  Worktree on or off, unless its project is known not to have worktrees;
	 *  off means there is no checkout to come back. */
	function savedCheckout(saved: PersistedSession, worker: ActiveSessionState['deviceIntent']) {
		const place = resolvePersistedProject(saved, '');
		if (!saved.sessionId) {
			const worktreeIntent = !saved.worktreeIntent ? switcher.getPersistedWorktreeIntent(place.project, place.projectV2Id)
				: switcher.projectRejectsWorktrees(place.project, place.projectV2Id) ? 'local' : saved.worktreeIntent;
			return checkoutFields(pickOf({ ...saved, worktreeIntent }), worker);
		}
		return {
			worktreeIntent: saved.worktreeIntent || 'local',
			worktreeBranch: saved.worktreeBranch || '',
			worktreeCreateNewBranch: saved.worktreeCreateNewBranch ?? false,
			worktreeId: saved.worktreeId ?? null,
			worktreeMode: saved.worktreeMode || 'new',
			selectedWorktreeBranch: saved.selectedWorktreeBranch ?? null,
			worktreeDeleted: saved.worktreeDeleted ?? false,
			worktreeBaseBranch: saved.worktreeBaseBranch || '',
		};
	}

	function savedComposePlace(saved: PersistedSession, worker: ActiveSessionState['deviceIntent']) {
		const place = resolvePersistedProject(saved, '');
		return {
			mode: (place.project || place.projectV2Id ? 'code' : 'chat') as ActiveSessionState['mode'],
			...place,
			workspaceProjectIds: saved.workspaceProjectIds ?? [],
			...savedCheckout(saved, worker),
		};
	}

	async function init(options: { deepLinkSessionId?: string | null } = {}) {
		const initGen = bumpInitGeneration();
		const mount = ++lifecycle;
		bootSend = { generation: initGen, pendingSends: new Map(), projectPicked: false };

		const deepLinkSessionId = options.deepLinkSessionId || null;
		const skipRestore = getSkipRestore() || deepLinkSessionId !== null;

		if (deepLinkSessionId) {
			// What a mounted composer holds has to be in the store before it moves.
			flushPendingDraft();
			update(s => ({
				...s,
				sessionId: deepLinkSessionId,
				...(s.sessionId ? {} : { draft: draftForAdoptedChat(deepLinkSessionId, s.draft) }),
				// Unknown until /live answers; never the previous chat's title.
				title: '',
				messages: [],
				// Same restore window as a reload: the surface shows its loading
				// state and a send waits until the linked chat's history is in.
				isRestoringSession: true,
				// Run binding: the linked chat is an EXISTING session, so it
				// opens on its own row's model, effort and window, exactly as a
				// reload does. The state here is the fresh-tab seed, which holds
				// the last-used compose picks (`aihub_lastModel` and friends);
				// keeping them showed another chat's model in the picker, sized
				// the context meter for it and sent it with the next message.
				// Cleared BEFORE refreshSessionMetadata below snapshots them, so
				// /live treats them as holes and fills them from the session row.
				modelOverride: null,
				permissionModeOverride: null,
				effortLevelOverride: null,
				contextWindowChoice: DEFAULT_CONTEXT_WINDOW_CHOICE,
				contextWindowPin: undefined,
				effortPin: undefined,
				// Agent, access and Fast are the linked chat's own too (#418): the
				// seed's last-used picks are not, so they wait for /live as
				// placeholders that are neither shown as its binding nor sent.
				profile: '',
				fastMode: false,
				ultrafastMode: false,
				bindingUnhydrated: { ...ALL_BINDING_UNHYDRATED },
				bindingPicks: {},
			}));
			feedController.start(deepLinkSessionId);
			void switcher.refreshSessionMetadata(deepLinkSessionId);
		}

		try {
			// Boot waterfall (finding S5): these two preference reads are
			// INDEPENDENT — the device selection (profile/project) and this tab's
			// persisted session. Awaiting them in series added a whole round trip
			// before anything could be rendered or fetched. The restore read is
			// skipped entirely (not just ignored) when skipRestore is set, so the
			// parallel form costs nothing extra on that path.
			const [backendSelection, persisted] = await Promise.all([
				switcher.loadSelectionFromBackend(),
				skipRestore
					? Promise.resolve(null)
					: switcher.loadPersistedSession(),
			]);

			if (initGen !== getInitGeneration()) {
				// A chat opened while this loaded supersedes the restore, not the
				// socket: without it that chat registers with no worker, and a
				// message queued from another device never shows until a reload.
				if (mount === lifecycle) openSocket();
				return;
			}

			const defaultProfile = backendSelection?.selectedProfile || switcher.getPersistedProfile();
			// Only an EXISTING session saved without its project falls back to
			// the device's last pick; a compose never does (a new session starts
			// without a project, owner decision 2026-11-13).
			const defaultProject = backendSelection?.selectedProject || switcher.getPersistedProject();

			if (deepLinkSessionId) {
				// The linked chat's project comes from its own row (/live, then the
				// open after the first loads). A device default written here would
				// read as a pick made during that fetch and block it.
				// Its agent is the chat's own, from /live — not the device default.
				update(s => ({ ...s, profile: s.profile || (s.bindingUnhydrated?.profile ? '' : defaultProfile) }));
			} else if (skipRestore || hasBootSendClaim(initGen)) {
				// A send owns the live chat, not init's saved snapshot. Still fill
				// missing defaults and re-arm the socket below, even after remount.
				// After "New chat", a reload still brings back this tab's own
				// compose's project (a draft typed in it keeps it): unless a send
				// or a pick made while this loaded (#930) already owns the compose.
				const ownCompose = hasBootSendClaim(initGen) || hasBootProjectPick(initGen) ? null : savedTabCompose();
				update(s => {
					const restoreOwn = !!ownCompose && !s.sessionId && !s.project && !s.projectV2Id
						&& !!(ownCompose.project || ownCompose.projectV2Id);
					return {
						...s,
						isRestoringSession: false,
						profile: s.profile || defaultProfile,
						newChatAway: s.newChatAway || (!s.sessionId && !hasBootSendClaim(initGen) && savedTabCompose()?.newChatAway === true),
						// A new session starts without a project (owner decision
						// 2026-11-13); a compose keeps exactly the project it holds.
						...(restoreOwn && ownCompose ? savedComposePlace(ownCompose, s.deviceIntent)
							: s.mode === 'chat' || !s.sessionId ? {} : resolvePersistedProject(
								{ project: s.project, projectV2Id: s.projectV2Id },
								defaultProject,
							)),
					};
				});
			} else {
				if (persisted) {
					// An existing session's agent, access and Fast: the snapshot's
					// real values, else placeholders /live fills (#418). A snapshot
					// written before that record existed may hold fabricated ones.
					const binding = persisted.sessionId ? restoreComposerBinding(persisted, null) : null;
					// A saved unbound compose must not overwrite the project the
					// user picked while this loaded (#930): keep that pick's lane
					// and checkout. An existing session restores as before.
					const keepPick = !persisted.sessionId && hasBootProjectPick(initGen);
					// What a mounted composer holds has to be in the store before it moves.
					if (persisted.sessionId) flushPendingDraft();
					update(s => ({
						...s,
						sessionId: persisted.sessionId ?? null,
						...(persisted.sessionId && !s.sessionId ? { draft: draftForAdoptedChat(persisted.sessionId, s.draft) } : {}),
						// Lane. A restored EXISTING session must NOT inherit the
						// lane the sidepanel happens to be showing: `appMode` is
						// device-wide localStorage, so another tab moving the
						// switcher would repaint this tab's restored code session
						// as chat on reload (dropping the whole context pill bar),
						// or hang the code controls off a restored chat session.
						// The snapshot is the lane that session was actually open
						// in; +page's reconcile re-reads the row once the session
						// list lands and corrects a stale snapshot. An unbound
						// compose is a project session only when it was saved
						// with the project the user picked (#371 step 4).
						mode: persisted.sessionId
							? normalizeSessionMode(persisted.mode)
							: (persisted.project || persisted.projectV2Id ? 'code' : 'chat'),
						// Adopting a sessionId whose history hasn't rendered yet opens
						// the restore-race window: the UI shows "New Chat" while sends
						// would land in the old session. Mark it until onConnected's
						// feed start settles. !! (not `!== null`): a persisted entry
						// missing the key yields undefined, which must not strand the
						// flag as true with nothing to restore.
						isRestoringSession: !!persisted.sessionId,
						title: persisted.title || 'New Chat',
						profile: binding
							? (binding.profile || (binding.bindingUnhydrated.profile ? '' : defaultProfile))
							: (persisted.profile || defaultProfile),
						bindingUnhydrated: binding?.bindingUnhydrated ?? {},
						bindingPicks: binding?.bindingPicks ?? {},
						// An unbound compose saved without a project stays without one,
						// and so does a restored chat: the device default would read
						// as the session's own project, hiding a later attach from
						// reconcile (which then keeps the wrong project and a stale
						// Bypass, #371).
						...(persisted.sessionId && normalizeSessionMode(persisted.mode) === 'chat'
							? { project: persisted.project ?? '', projectV2Id: persisted.projectV2Id ?? null }
							: resolvePersistedProject(persisted, persisted.sessionId ? defaultProject : '')),
						// Run binding. A restored EXISTING session keeps whatever the
						// record holds — null included, which lets the backend fall
						// back to what that session actually last ran on. Only an
						// unbound compose (no sessionId) inherits the seeded
						// last-used pick, so reopening an old chat never reroutes it
						// onto the model the user happened to choose elsewhere.
						modelOverride:
							persisted.modelOverride ?? (persisted.sessionId ? null : s.modelOverride),
						permissionModeOverride: binding
							? binding.permissionModeOverride
							: (persisted.permissionModeOverride ?? s.permissionModeOverride),
						effortLevelOverride:
							persisted.effortLevelOverride ?? (persisted.sessionId ? null : s.effortLevelOverride),
						effortPin: persisted.sessionId ? persisted.effortPin : undefined,
						fastMode: binding ? binding.fastMode : (persisted.fastMode ?? s.fastMode),
						ultrafastMode: binding
							? binding.ultrafastMode
							: persisted.fastMode != null ? !!persisted.fastMode && persisted.ultrafastMode === true : s.ultrafastMode,
						workspaceProjectIds: persisted.workspaceProjectIds ?? [],
						contextWindowChoice:
							persisted.contextWindowChoice ??
							(persisted.sessionId ? DEFAULT_CONTEXT_WINDOW_CHOICE : s.contextWindowChoice),
						...savedCheckout(persisted, s.deviceIntent),
						newChatAway: !persisted.sessionId && (s.newChatAway || persisted.newChatAway === true),
						...(keepPick ? pickedCheckout(s) : {}),
					}));

					// Start the transcript feed the moment the session id is known
					// (finding S5). The SSE feed is a cookie-authed fetch — it needs
					// no WebSocket at all, yet history used to wait for the WS
					// handshake below because the only start call sat in
					// `onConnected`. Starting here removes that round trip from the
					// critical path for the restored session.
					//
					// The single-feed invariant is preserved: start() is idempotent
					// for the session already feeding, `onConnected` re-checks
					// isFeeding() before starting (and only revives otherwise), and
					// sse-feed itself closes any earlier reader for the same session.
					if (persisted.sessionId) {
						feedController.start(persisted.sessionId);
						void switcher.refreshSessionMetadata(persisted.sessionId);
					}
				} else {
					// No saved compose: a new session, without a project. One the
					// user picked while this loaded is theirs (#930) and stays.
					update(s => ({ ...s, isRestoringSession: false, profile: defaultProfile }));
				}
			}

			openSocket();
		} catch (error) {
			console.error('[ActiveSession] Failed to initialize:', error);
			if (mount !== lifecycle) return;
			// A live send only vetoes stale restore writes, never error recovery.
			if (initGen === getInitGeneration()) update(s => ({ ...s, isRestoringSession: false }));
			openSocket();
		}
	}

	// ─── destroy ─────────────────────────────────────────────────────

	function destroy() {
		bootSend = null;
		lifecycle++;
		bumpInitGeneration();
		disconnectFn();
		feedController.stop();
		wsConn.destroy();
		switcher.destroy();
		persistTimer.clear();
		setState(defaultState());
		notifySubscribers();
	}

	return { init, destroy };
}
