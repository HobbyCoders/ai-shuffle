/**
 * WebSocket Message Handlers — Notification + control dispatch for incoming WS messages.
 *
 * Architecture (SSE-fed):
 * - The SSE-fed reducer (feedController) owns the session transcript and its
 *   streaming state — it is the sole writer of `messages` and isStreaming for
 *   the active session. These handlers NEVER render stream content.
 * - WS handlers DO manage non-transcript state: permissions, questions, the
 *   cross-session streaming map, git state, session adoption (session_created/
 *   start → start the feed), and fire side-effect callbacks (completion
 *   notifications, error banners, etc).
 * - Session history loads via the feed's from_seq=0 replay, not WS.
 */

import { noteAppWritten } from './app-written';
import { forgetProseQuestion, noteLocalRowStamp, observeLastUserMessage } from './prose-questions';
import type { PermissionRequest as PermissionRequestType, UserQuestionRequest } from '$lib/api/client';
import type { ActiveSessionState, StreamingSessionInfo } from '../active-session';
import { notify, type NotificationAction, type NotificationSeverity, type NotificationSurface } from '../notifications';
import { rateLimit } from '../rate-limit';
import { clearCompactRetry } from './compact-first-retry';
import { reportClientError } from '$lib/services/error-reporter';
import { serverNotificationActions } from '$lib/services/error-actions';
// The SSE-fed reducer store — the transcript authority for a session.
import { feedController, OPTIMISTIC_STREAMING_ON } from './v2/feed-controller';
// Arbiter of which pending ("not seen yet") bubbles survive.
import { KEPT_UNSENT_MESSAGE, pendingQueue, reconcilePendingPeerMessages, restoredDraftFields, SEND_MAYBE_APPLIED_MESSAGE } from './pending-queue';
import { queueHydration } from './queue-hydration';
import { composerSuggestion } from './composer-suggestion';
import { swarms } from '../swarms';
import { setVaultPending } from '../vault';
import { contextChoiceFromWindow } from '$lib/constants/model-context';
import { getDefaultModel } from '$lib/constants/models';
import { markChatUnavailable } from '../unavailable-chat';
import { dismissSettledSessionPrompts } from './settle-prompts';
import { sessionEphemeralCache } from '../session-cache';
import { fixedAgentChats } from '../subagent-chats';
import { dropBindingPick, markBindingHydrated } from './composer-binding';
import { unmarkQuestionSent } from './sent-questions';
import { serverAttention, withAttention, withQueue, type AttentionMap, type SessionAttention } from './attention';
import { keepStopRecovery } from '$lib/utils/not-sent-hold';
import { retireSends } from './send-run';
import { takeSentEffortPin } from './sent-effort-pin';
import { watchChats } from '../watch-chats';
import { checkoutFields } from './draft-checkout';
import { awayMode } from '../away-mode.svelte';
import { thoughtChoices } from './thought-choices';

// ─── Interfaces ──────────────────────────────────────────────────────────────

/**
 * Mutable internal state shared between active-session.ts and the handlers.
 * Simplified: removed guards that were only needed for the dual-authority pattern.
 */
export interface InternalMutableState {
	pendingTools: Set<string>;
	/** True when sendMessage() sent a query for a NEW session (no sessionId yet).
	 *  Used by session_created/start to know whether to accept the sessionId. */
	awaitingNewSession: boolean;
	/** Client-generated id attached to the outgoing new-session `query` frame while
	 *  awaitingNewSession. handle_query echoes it in the `session_created` and first
	 *  `start` frames, and the awaiting-branch adoption predicates accept ONLY when
	 *  the incoming frame's request_id matches. This authenticates adoption so a
	 *  server-initiated turn for ANOTHER session (unpark follow-up / queue drain) —
	 *  which carries NO request_id — can never be adopted during the awaiting
	 *  window on the shared device socket. null when not awaiting a new session. */
	pendingRequestId: string | null;
	/** True when the user clicked Stop on a brand-new session BEFORE the backend
	 *  minted its sessionId (stopGeneration had no id to send, so the stop would
	 *  otherwise be dropped — "Stop fired before the session started"). Consumed
	 *  by the session_created/start handlers: once the id is known they send the
	 *  deferred stop so the backend can discard the orphan (no-output) turn. */
	stopRequestedBeforeSession: boolean;
	/** Monotonic counter incremented on every session switch / new-chat.
	 *  autoCreateWorktree captures the value at start and bails if it changes
	 *  during an await, preventing the async callback from clobbering the
	 *  active session after the user navigated away. */
	worktreeCreationGeneration: number;
	/** AbortController for the currently in-flight autoCreateWorktree request,
	 *  if any. session-switcher aborts this on every session switch / new-chat
	 *  so we don't leak orphan worktrees on the backend when the user navigates
	 *  away mid-creation (e.g. phone lock). */
	worktreeCreateAbort: AbortController | null;
}


/**
 * Dependencies injected from the active-session store factory.
 */
export interface MessageHandlerDeps {
	// Store access
	update: (fn: (s: ActiveSessionState) => ActiveSessionState) => void;
	getState: () => ActiveSessionState;

	// WebSocket
	wsSend: (data: Record<string, unknown>) => boolean;

	// External store access
	streamingSessions: {
		/** `sessionId` names the session a live change is about (#1527). */
		update: (fn: (m: Map<string, StreamingSessionInfo>) => Map<string, StreamingSessionInfo>, sessionId?: string) => void;
		set: (m: Map<string, StreamingSessionInfo>) => void;
	};
	/** Chats compacting right now (see `compactingSessions`). */
	compactingSessions?: {
		set: (ids: Iterable<string>) => void;
		mark: (sessionId: string, compacting: boolean) => void;
	};
	backgroundPermissions: {
		update: (fn: (m: AttentionMap) => AttentionMap) => void;
	};

	// Callbacks for git
	gitRefreshStatus: () => void;
	gitRefreshDiffStats: () => void;
	/** Optional: refresh session-scoped PR state (merges the git store's throttle). */
	gitRefreshPrState?: () => void;
	gitGetProjectId: () => string | null;
	gitGetLoading: () => boolean;
	// Callbacks for app-level side effects
	appLoadSessions: () => void;
	appLoadApiUserSessions: () => void;
	/** Merge a server-pushed field patch into the sidebar session list without a
	 *  refetch (e.g. is_active from user_session_updated). Returns true when the
	 *  row exists locally and was updated. */
	mergeSessionPatch: (sessionId: string, patch: Record<string, unknown>) => boolean;

	// Internal mutable state (shared reference)
	internal: InternalMutableState;

	// Callbacks for complex side effects that remain in active-session.ts
	onNewChat: () => void;
	onPersistSession: () => void;
	/** The open chat's saved agent is now another one than its composer shows or last sent. */
	onAgentChanged?: (sessionId: string) => void;
	onNotifySessionComplete: (info: {
		sessionId: string;
		sessionTitle: string | null;
		durationSeconds?: number;
		totalCostUsd?: number;
		tokensIn?: number;
		tokensOut?: number;
		model?: string;
	}) => void;
	onNotifyWaitingForResponse: (type: 'permission' | 'question', details?: { toolName?: string; questionCount?: number }) => void;

	// WebSocket connection helpers
	wsIsConnected: () => boolean;

	// Stop timeout management (owned by active-session.ts)
	clearStopTimeout: () => void;
}

// ─── Session-list refresh policy ─────────────────────────────────────────────

/**
 * Trailing-edge debounce for full session-list reloads.
 *
 * Every `done` / `session_updated` / `user_session_*` frame used to trigger an
 * uncapped re-page of the whole session list — ⌈N/100⌉ sequential HTTP
 * round-trips and a full sidebar re-derive per completion event, from every
 * device and every background session, with no coalescing
 * (PERFORMANCE_REVIEW_2026-08 W1). Row-level changes are now merged into the
 * sidebar row directly; a full reload is reserved for changes that reshape the
 * LIST (a session appearing/disappearing, a tag/hidden flip the server filters
 * on) and is coalesced over this window.
 */
export const SESSION_LIST_RELOAD_DEBOUNCE_MS = 700;

export { SEND_MAYBE_APPLIED_MESSAGE } from './pending-queue';

/**
 * Fields of a `session_updated` / `user_session_updated` payload that can be
 * merged straight into the local sidebar row. Everything here is displayed
 * from the row itself, so patching is equivalent to refetching it.
 */
const ROW_PATCHABLE_FIELDS: ReadonlySet<string> = new Set([
	'title',
	'is_active',
	// A snooze's wake time; null when it ends (wake, unsnooze, settle).
	'snoozed_until',
	'hidden',
	'status',
	'updated_at',
	'branch',
	'worktree_branch',
	'worktree_id',
	'worktree_deleted',
	'degraded',
	'device_name',
	'instance_id',
	'is_remote',
	// A hand-off committed (#2308): the source worker publishes the new owner on
	// the global feed. The row is the hand-off row's owner (handoff-episodes.ts
	// settleByOwner), so this patch is what settles it live; see
	// STALE_COMPANION_FIELDS for the owner's name and remote flag.
	'owner_device_id',
	'placement',
	'turn_count',
	'total_cost_usd',
	'pr_number',
	'pr_url',
	'pr_state',
	'pull_requests',
	'parked_task_kind',
	// The turn is held until the database has room: the row says Queued, not Working.
	'start_queued',
	'has_running_tasks',
	'next_wake_at',
	// A turn started or ended: a sidebar not watching that chat learns here
	// whether its latest turn failed or was stopped.
	'last_turn_failed',
	'last_turn_stopped',
	'work_ms',
	'work_started_at',
	'work_baseline_ms',
	// A context-window pick made on another tab or device (#1895).
	'context_window',
	// An effort pick, or Auto (null), made on another tab or device (#1579).
	'effort',
	// A speed pick made on another tab or device (the pair a switch-in reads).
	'fast',
	'speed',
	// The agent a send from another tab or device changed the chat to.
	'profile_id',
	// A user message was persisted (any device): patched at once so a
	// remembered prose question clears (spec §5); see STALE_COMPANION_FIELDS.
	'last_user_message_at',
	'last_user_message_seq',
	'last_user_message_epoch',
	// The trailing prose question changed (#2263): marks or clears Needs you on
	// a row this tab has not opened.
	'last_assistant_question_seq',
	'last_assistant_question_epoch',
]);

/**
 * Fields whose change also reshapes the list SERVER-side (membership of the
 * paginated/tag-filtered query), so the row patch is only half the story and an
 * authoritative reload still has to follow — debounced.
 */
const LIST_SHAPE_FIELDS: ReadonlySet<string> = new Set(['hidden', 'tags', 'project_id']);

/**
 * Fields the server changes together with others the frame does not carry, so
 * the row patch lands at once and a debounced reload still follows to catch
 * the rest. Recording a user message also bumps `updated_at`, which orders the
 * sidebar and drives the card's last activity (#2249).
 */
const STALE_COMPANION_FIELDS: ReadonlySet<string> = new Set([
	'last_user_message_at',
	// The hand-off frame carries the new owner's id but not its `device_name`,
	// `is_remote` or pin, which the reload brings.
	'owner_device_id',
]);

/**
 * A retired worker version can still send these. They mean nothing to this
 * client: no patch, and no reload, since a change to one says nothing about the
 * rest of the list.
 */
const RETIRED_ROW_FIELDS: ReadonlySet<string> = new Set(['pending_task_chips']);

// ─── Factory ─────────────────────────────────────────────────────────────────

/** A rate_limit frame without a window type is logged once per page load. */
let warnedUntypedRateLimit = false;

export function createMessageHandlers(deps: MessageHandlerDeps): {
	handleMessage: (data: Record<string, unknown>) => void;
} {
	const {
		update, getState, wsSend,
		streamingSessions, compactingSessions, backgroundPermissions,
		gitRefreshStatus, gitRefreshDiffStats, gitRefreshPrState, gitGetProjectId, gitGetLoading,
		appLoadSessions, appLoadApiUserSessions, mergeSessionPatch,
		internal,
		onNewChat, onPersistSession,
		onNotifySessionComplete, onNotifyWaitingForResponse,
		clearStopTimeout,
	} = deps;

	// ── Debounced list reloads ───────────────────────────────────────
	// Trailing edge: a burst of lifecycle frames (several sessions finishing,
	// a reconnect backfill) collapses into ONE reload.
	let reloadTimer: ReturnType<typeof setTimeout> | null = null;
	let reloadApiUsers = false;

	function scheduleSessionsReload(alsoApiUsers = false): void {
		if (alsoApiUsers) reloadApiUsers = true;
		if (reloadTimer !== null) return;
		reloadTimer = setTimeout(() => {
			reloadTimer = null;
			const withApiUsers = reloadApiUsers;
			reloadApiUsers = false;
			appLoadSessions();
			if (withApiUsers) appLoadApiUserSessions();
		}, SESSION_LIST_RELOAD_DEBOUNCE_MS);
	}

	/**
	 * Merge a metadata-update payload into the sidebar row instead of refetching
	 * the world (W1). Schedules a debounced reload only when the row is unknown
	 * locally, the change reshapes the list server-side, or the server changed
	 * fields the frame does not carry (STALE_COMPANION_FIELDS).
	 */
	function applyRowUpdates(sessionId: string | undefined, updates: Record<string, unknown>): void {
		const keys = Object.keys(updates).filter((key) => !RETIRED_ROW_FIELDS.has(key));
		if (keys.length === 0 && Object.keys(updates).length > 0) return;
		// Also for rows not loaded here: the remembered question is per session.
		// Ordered by its `updated_at` when the server sent one, else in arrival
		// order; a stamp from this tab's clock is excluded (noteLocalRowStamp).
		observeLastUserMessage(sessionId, updates);
		const patch: Record<string, unknown> = {};
		let needsReload = false;
		for (const key of keys) {
			if (ROW_PATCHABLE_FIELDS.has(key)) patch[key] = updates[key];
			else needsReload = true;
			if (LIST_SHAPE_FIELDS.has(key) || STALE_COMPANION_FIELDS.has(key)) needsReload = true;
		}
		const patched =
			!!sessionId && Object.keys(patch).length > 0 && mergeSessionPatch(sessionId, patch);
		// Nothing patchable, or the row isn't loaded here (paged out / brand new):
		// only then is the list itself out of date.
		if (!patched || needsReload) scheduleSessionsReload();
	}

	/**
	 * The plain reason for an answer the server refused but left waiting, or
	 * null when the ack closes the card (answered, or already gone).
	 */
	function answerRefusal(result: Record<string, unknown>): string | null {
		const error = typeof result.error === 'string' ? result.error : '';
		if (!error || error === 'Request not found') return null;
		if (error === 'Remember scope unavailable') {
			return "This answer can't be saved for an agent here. Choose how long it lasts again.";
		}
		return error;
	}

	/** One get_pending_permissions per burst of new permission cards. */
	let rememberScopesQueued = false;
	function requestRememberScopes(): void {
		if (rememberScopesQueued) return;
		rememberScopesQueued = true;
		queueMicrotask(() => {
			rememberScopesQueued = false;
			wsSend({ type: 'get_pending_permissions' });
		});
	}

	function mapPermissionRequests(
		requests: PermissionRequestType[],
		sessionId?: string
	): PermissionRequestType[] {
		return requests.map(req => ({
			...req,
			session_id: req.session_id ?? sessionId,
		}));
	}

	function mapUserQuestions(
		questions: UserQuestionRequest[],
		sessionId?: string
	): UserQuestionRequest[] {
		return questions.map(question => ({
			...question,
			session_id: question.session_id ?? sessionId,
		}));
	}

	function clearAttention(sessionId: string): void {
		backgroundPermissions.update(map => withAttention(map, sessionId, null));
	}

	/** The two prompt queues are reported independently (a switch asks for both,
	 *  and an update names one): each sets its own part and leaves the other. */
	function setQueueAttention(sessionId: string | null | undefined, kind: SessionAttention['kind'], size: number): void {
		if (sessionId) backgroundPermissions.update(map => withQueue(map, sessionId, kind, size));
	}

	// ── Handler: done ────────────────────────────────────────────────

	/** Drop the estimate of this chat's turn. Another chat's estimate stays. */
	function clearLiveThinking(sessionId: string | null | undefined): void {
		if (sessionId && getState().liveThinking?.sessionId === sessionId) update(s => ({ ...s, liveThinking: null }));
	}

	function handleDone(data: Record<string, unknown>): void {
		const metadata = data.metadata as Record<string, unknown>;
		const sessionId = data.session_id as string;
		// done event — the SSE feed folds the streaming→ended transition into
		// the transcript; this handler only fires the completion notification
		// and cleans cross-session bookkeeping.

		const currentState = getState();
		const isActiveSession = !sessionId || sessionId === currentState.sessionId;
		const doneSessionId = sessionId || currentState.sessionId;
		clearLiveThinking(doneSessionId);

		if (isActiveSession) {
			clearStopTimeout();
			internal.pendingTools.clear();

			// Fire completion notification with metadata from the WS event.
			// State (isStreaming, messages) is owned by the SSE feed.
			const durationSeconds = currentState.streamStartTime
				? (Date.now() - currentState.streamStartTime) / 1000
				: undefined;

			// Runtime done frames carry the outcome after the background-work
			// park gate. Legacy frames without an outcome remain compatible.
			if (data.outcome == null || data.outcome === 'completed') {
				onNotifySessionComplete({
					sessionId: sessionId || '',
					sessionTitle: currentState.title ?? null,
					durationSeconds,
					totalCostUsd: metadata?.total_cost_usd as number | undefined,
					tokensIn: metadata?.tokens_in as number | undefined,
					tokensOut: metadata?.tokens_out as number | undefined,
					model: metadata?.model as string | undefined,
				});
			}

			onPersistSession();
		}

		// A terminal frame describes one turn, not the session's current run.
		// It can arrive after a successor's user_streaming_changed(true) on the
		// other socket. Only the durable run-status channel may clear that map.

		// Nothing here clears Needs you: a posted question and a worker's approval
		// (held by its parent) outlive the turn. The server's count clears it.

		// A completed turn only moves the row's last-activity time (and with it
		// its place in the sidebar order) — patch that in rather than re-paging
		// the entire session list on every `done`, from every device and every
		// background session (W1). A `done` for a session we don't hold locally
		// (paged out, or created elsewhere) does change the list, so that case
		// falls back to a debounced reload.
		if (doneSessionId) {
			// This tab's clock: sorts the row, never orders revisions (#2263).
			const stamp = new Date().toISOString();
			noteLocalRowStamp(doneSessionId, stamp);
			const patched = mergeSessionPatch(doneSessionId, { updated_at: stamp });
			// Open but not in the sidebar: a key's chat, whose wake-up and running
			// work are pushed to its own user and not to us.
			if (!patched) scheduleSessionsReload(isActiveSession);
		}
	}

	// ── Handler: stopped / interrupted ───────────────────────────────

	function handleStoppedOrInterrupted(data: Record<string, unknown>): void {
		// Route by the EVENT's session_id, not the active session — mirror
		// handleDone. A stopped/interrupted event for a BACKGROUND session must
		// not clobber the ACTIVE session's pendingTools. Pre-fix this handler
		// ignored data.session_id entirely and always mutated whatever session
		// was in view.
		const sessionId = data.session_id as string | undefined;
		const currentState = getState();
		const isActiveSession = !sessionId || sessionId === currentState.sessionId;
		const stoppedSessionId = sessionId || currentState.sessionId;
		clearLiveThinking(stoppedSessionId);

		if (isActiveSession) {
			clearStopTimeout();
			internal.pendingTools.clear();
		}

		// As with done, a late stop/interrupt acknowledgement must not clear a
		// newer run's user-wide streaming state.

		// Needs you stays the server's to clear, as with done.
	}

	// ── Main dispatch ────────────────────────────────────────────────

	function handleMessage(data: Record<string, unknown>): void {
		const msgType = data.type as string;
		const eventType = data.event_type as string;

		// Lifecycle events logged only on error path (see 'error' case below)

		const state = getState();
		const eventSessionId = data.session_id as string | undefined;
		if (msgType === 'swarm.updated' || eventType === 'swarm.updated') {
			swarms.receive(data.swarm ?? data.payload, eventSessionId);
			return;
		}
		if (msgType === 'composer_suggestion') {
			composerSuggestion.receive(data);
			return;
		}
		if (['turn.started', 'message.user'].includes(msgType || eventType) &&
			eventSessionId === state.sessionId) composerSuggestion.receive(data);
		if (['stopped', 'interrupted', 'error'].includes(msgType) &&
			(!eventSessionId || eventSessionId === state.sessionId)) composerSuggestion.invalidate();

		// Handle sync events from other devices / server-originated broadcasts
		if (eventType) {
			// stream_frame: the per-session sync fan-out envelope
			// (session_runtime.py::_default_broadcast / SyncEvent) sent to every
			// OTHER device watching this session over the shared /ws/chat socket
			// (registered via watch_session). It wraps the SAME legacy WS frame the
			// owning device gets un-enveloped on its origin socket (tool_use,
			// permission_request, done, error, ...) under `data`. Unwrap it and feed
			// it back through this same dispatcher so those devices get the same
			// tool-tracking / permission-modal / completion-notification handling
			// instead of the frame being silently dropped. The inner frame carries
			// its own `session_id` (stamped server-side), so every case's existing
			// cross-session routing applies unchanged.
			if (eventType === 'stream_frame') {
				const inner = data.data as Record<string, unknown> | undefined;
				if (inner) handleMessage(inner);
				return;
			}

			// queue_updated is handled here directly since queue state
			// is not part of the poll response — it's server-side only.
			// Scope to the active session: a late/cross-session event (e.g. a
			// stale queue_updated for the session we just switched away from, or
			// the watch_session restore racing the switch) must not clobber the
			// current session's queue.
			if (eventType === 'queue_updated' &&
				(!eventSessionId || eventSessionId === state.sessionId)) {
				const syncData = data.data as Record<string, unknown> | undefined;
				// #524: `unavailable` means the executing worker's queue could not
				// be read. Its arrays are omitted on purpose — it is NOT an empty
				// queue, so the bubbles on screen stay (marked stale) and the watch
				// is retried. Legacy mutation frames carry no status: available.
				if (syncData?.queue_status === 'unavailable') {
					queueHydration.snapshot(state.sessionId, 'unavailable');
					return;
				}
				queueHydration.snapshot(state.sessionId, 'available');
				const messages = (syncData?.queued_messages ?? []) as Array<{
					id: string; content: string; created_at: string; client_message_id?: string; command_id?: string; upload_paths?: string[]; recorded?: boolean; owner_words?: string;
				}>;
				const rows = messages.map(m => {
					const clientMessageId = m.client_message_id ?? m.command_id;
					// The row's recorded attachments, or (from an older worker) this
					// page's own record of what its send carried.
					// Sent from another device, it can still be unsent and edited here.
					if (typeof m.owner_words === 'string') noteAppWritten(m.content, m.owner_words);
					const uploadPaths = Array.isArray(m.upload_paths) && m.upload_paths.length
						? m.upload_paths : pendingQueue.sendUploadPaths(clientMessageId);
					return {
						id: m.id, content: m.content, queuedAt: new Date(m.created_at).getTime(), clientMessageId,
						...(uploadPaths.length ? { uploadPaths } : {}),
						...(m.recorded ? { recorded: true } : {}),
					};
				});
				// The snapshot is authoritative about what EXISTS, but it is not
				// ordered against the other producer of this frame (the turn pump's
				// clearing broadcast), so a pre-absorption snapshot can land last and
				// resurrect an answered bubble. pendingQueue is what remembers.
				const sid = state.sessionId;
				if (sid) for (const row of rows) {
					if (row.clientMessageId) clearCompactRetry(sid, row.clientMessageId);
				}
				pendingQueue.noteAuthoritative(sid, rows);
				// #1052: the snapshot drops a row the moment it is taken to run, but
				// the delivered row comes on the events feed, usually later. Keep the
				// bubble until that row shows (or a bounded wait). Not after Stop:
				// its rows become "Not sent" rows, which the Stop hold covers.
				if (!state.stopRequestedTurnId) pendingQueue.holdDelivering(sid, state.queuedMessages, rows, () => {
					update(s => s.sessionId === sid ? { ...s, queuedMessages: pendingQueue.reconcile(sid, s.queuedMessages) } : s);
				}, command => state.messages.some(m => m.role === 'user' && m.commandId === command));
				const reconciled = pendingQueue.reconcile(sid, rows);
				const peers = (syncData?.pending_peer_messages ?? []) as Array<{
					id: string; content: string; sender_label: string; sender_session_id?: string; created_at: string;
				}>;
				const peerRows = peers.map(m => ({
					id: m.id, content: m.content, senderLabel: m.sender_label,
					senderSessionId: m.sender_session_id || undefined,
					queuedAt: new Date(m.created_at).getTime()
				}));
				update(s => ({
					...s, queuedMessages: reconciled,
					pendingPeerMessages: reconcilePendingPeerMessages(peerRows, s.messages)
				}));
			}

			// session_updated carries metadata changes (e.g. a backfilled title
			// for sessions created without one, like via auto-worktree, or a
			// settled session re-activated by a new send). Apply the title to
			// the active session immediately and refresh the sidebar list so
			// the change is visible everywhere.
			if (eventType === 'session_updated') {
				const syncData = data.data as Record<string, unknown> | undefined;
				const updates = (syncData?.updates ?? {}) as Record<string, unknown>;
				const updatedTitle = typeof updates.title === 'string' ? updates.title : undefined;
				const updatedSessionId = data.session_id as string | undefined;
				if (updatedTitle) {
					const currentState = getState();
					if (updatedSessionId && updatedSessionId === currentState.sessionId) {
						update(s => ({ ...s, title: updatedTitle }));
						onPersistSession();
					}
				}
				// A context-window pick saved from another tab, device or worker:
				// adopt it, so this composer neither shows nor sends the older one.
				const pickedChoice = contextChoiceFromWindow(
					updates.context_window as number | null | undefined,
					getState().modelOverride || getDefaultModel()
				);
				if (pickedChoice && updatedSessionId && updatedSessionId === getState().sessionId) {
					update(s => ({
						...s, contextWindowChoice: pickedChoice,
						contextWindowPin: updates.context_window as number,
					}));
					onPersistSession();
				}
				// An effort pick saved from another tab or device, Auto (null)
				// included (#1579): adopt it on screen and in the cached copy a
				// switch-back restores, or this composer's next send carries the
				// older level and pins it again. The row patch below covers the rest.
				if (updatedSessionId && 'effort' in updates
					&& (updates.effort === null || typeof updates.effort === 'string')) {
					const effort = updates.effort as string | null;
					const cached = sessionEphemeralCache.restore(updatedSessionId);
					if (cached) sessionEphemeralCache.save(updatedSessionId, { ...cached, effortLevelOverride: effort, effortPin: effort });
					if (updatedSessionId === getState().sessionId) {
						update(s => ({ ...s, effortLevelOverride: effort, effortPin: effort }));
						onPersistSession();
					}
				}
				// A speed pick saved from another tab or device, the same way: an
				// older tab would otherwise send its stale Fast or Ultrafast again.
				if (updatedSessionId && typeof updates.fast === 'boolean') {
					const fastMode = updates.fast;
					const ultrafastMode = fastMode && updates.speed === 'ultrafast';
					const cached = sessionEphemeralCache.restore(updatedSessionId);
					if (cached) sessionEphemeralCache.save(updatedSessionId, {
						...cached, fastMode, ultrafastMode, bindingHydrated: { ...cached.bindingHydrated, fast: true },
					});
					if (updatedSessionId === getState().sessionId) {
						update(s => ({ ...s, fastMode, ultrafastMode, ...markBindingHydrated(s, 'fast') }));
						onPersistSession();
					}
				}
				// The agent a send changed this chat to, from any tab or device: a
				// composer still showing the earlier one would send it and put it
				// back. An unsent pick here is newer and stays, except in a subagent
				// that keeps this agent from now on.
				if (updatedSessionId && typeof updates.profile_id === 'string' && updates.profile_id) {
					const profile = updates.profile_id;
					const fixed = updates.agent_fixed === true;
					if (fixed) fixedAgentChats.mark(updatedSessionId, true);
					const cached = sessionEphemeralCache.restore(updatedSessionId);
					if (cached && (fixed || !cached.bindingPicks?.profile)) sessionEphemeralCache.save(updatedSessionId, {
						...cached, profile, ...dropBindingPick(cached, 'profile'), bindingHydrated: { ...cached.bindingHydrated, profile: true },
					});
					const current = getState();
					const picked = !fixed && current.bindingPicks?.profile;
					if (updatedSessionId === current.sessionId && !picked) {
						update(s => ({ ...s, profile, ...dropBindingPick(s, 'profile'), ...markBindingHydrated(s, 'profile') }));
						onPersistSession();
					}
					if (updatedSessionId === current.sessionId && (picked || current.profile !== profile)) {
						deps.onAgentChanged?.(updatedSessionId);
					}
				}
				// A settle dismisses the session's waits server-side (#2324);
				// drop the local copies so the card and composer follow. A snooze
				// keeps them: a wait is what wakes it early.
				if (updates.is_active === false && !updates.snoozed_until) {
					dismissSettledSessionPrompts(updatedSessionId, { backgroundPermissions, getState, update });
				}
				// Row-level metadata (title backfill, is_active flip, …) is merged
				// straight into the sidebar row — no refetch, so no chance of a
				// stale paginated response re-flipping the card the user just
				// settled/unsettled, and no reload storm per turn (W1). Only an
				// unknown row or a list-reshaping field falls back to a reload.
				applyRowUpdates(updatedSessionId, updates);
			}

			// message_added from server-side queue processing (_process_next_queued)
			// needs no handling here: the SSE feed delivers the queued user message
			// to the transcript.

			return;
		}

		// ── User-level messages (not per-session) ─────────────────────

		if (msgType === 'tabs_sync') return;

		// Per-install Claude usage snapshot from the backend poller (not tied to
		// the active session). Each install runs a different account, so the
		// payload carries a `snapshots` array (one bucket per install) plus
		// `self_instance_id`; the legacy top-level fields describe the LOCAL
		// install and are folded into a self bucket when `snapshots` is absent.
		// Feeds the usage-limits store that drives the header pill + popover.
		if (msgType === 'usage_snapshot') {
			rateLimit.applySnapshot({
				windows: (data.windows as { type: string; utilization: number; resets_at?: string | null }[]) ?? [],
				fetched_at: (data.fetched_at as number | null) ?? null,
				available: (data.available as boolean) ?? false,
				generation: (data.generation as number | null) ?? undefined,
				snapshots: (data.snapshots as import('$lib/stores/rate-limit').SnapshotInstance[] | undefined) ?? undefined,
				// Without it every live update would drop the merged account reading.
				accounts: (data.accounts as import('$lib/stores/rate-limit').SnapshotAccount[] | undefined) ?? undefined,
				self_instance_id: (data.self_instance_id as string | null | undefined) ?? undefined,
				self_device_id: (data.self_device_id as string | null | undefined) ?? undefined,
				// `false` is meaningful (off a network): keep it, never coalesce it away.
				self_networked: typeof data.self_networked === 'boolean' ? data.self_networked : undefined,
			});
			return;
		}

		if (msgType === 'user_session_created') {
			// A genuine list-shape change (a row appeared) — reload, debounced so
			// a burst of creations costs one round-trip, not one each.
			scheduleSessionsReload(true);
			return;
		}

		// A session's list-facing metadata changed without any device watching
		// it — e.g. the voice attach backfill hiding a wake-word "command"
		// session (the list queries exclude hidden rows, so a refetch drops the
		// card that flashed during the create→attach window).
		if (msgType === 'user_session_updated') {
			const updates = (data.updates ?? {}) as Record<string, unknown>;
			const sessionId = data.session_id as string | undefined;
			// A rename (e.g. through the API) also retitles the chat on screen,
			// which may not be registered on the session to get session_updated.
			if (typeof updates.title === 'string' && updates.title && sessionId && sessionId === getState().sessionId) {
				const title = updates.title;
				update(s => ({ ...s, title }));
				onPersistSession();
			}
			// A settle (from any device, or the SettleSession tool) dismisses the
			// session's pending permission/question server-side (#2324): drop the
			// local attention entry and the open session's prompt cards so the
			// card status is derived fresh. Unsettle clears nothing.
			if (updates.is_active === false && !updates.snoozed_until) {
				dismissSettledSessionPrompts(sessionId, { backgroundPermissions, getState, update });
			}
			// A project attached from another tab or device (#371). The attach
			// also put the session back on Ask. A tab still showing the old
			// Bypass would send Bypass with its next message, and a send stores
			// its pick as the session's binding, so adopt both here: on screen
			// and in the cached copy a later switch-back restores (it wins over
			// the row).
			const attachedProject = typeof updates.project_id === 'string' && updates.project_id
				&& 'mode' in updates && updates.mode === null ? updates.project_id : null;
			if (sessionId && attachedProject) {
				const permissionMode = typeof updates.permission_mode === 'string' ? updates.permission_mode : 'default';
				const projectV2Id = typeof updates.project_v2_id === 'string' ? updates.project_v2_id : null;
				const cached = sessionEphemeralCache.restore(sessionId);
				if (cached) sessionEphemeralCache.save(sessionId, { ...cached, permissionModeOverride: permissionMode, bindingHydrated: { ...cached.bindingHydrated, permission: true } });
				const open = getState();
				// A chat's `project` can only be a filled-in device default, so
				// it must not stop the open tab adopting the attach.
				if (sessionId === open.sessionId && open.mode === 'chat') {
					update(s => ({
						...s, mode: 'code', project: attachedProject, projectV2Id,
						...checkoutFields({ kind: 'off' }),
						permissionModeOverride: permissionMode, ...markBindingHydrated(s, 'permission'),
					}));
					onPersistSession();
				}
			}
			// Same policy as session_updated: patch the row, and only reload when
			// the row is unknown here or the change reshapes the list server-side
			// (hidden / tags / project move).
			applyRowUpdates(sessionId, updates);
			return;
		}

		// A session's conversation was wiped IN PLACE (POST /sessions/{id}/clear
		// — another device/tab, an API user, or this tab's own request echoed
		// back). The row survives, but its event log was rewritten out-of-band:
		// any cached transcript is now for a log that no longer exists, and a
		// feed resuming at from_seq=lastSeq would match nothing and leave the
		// deleted conversation on screen.
		if (msgType === 'user_session_cleared') {
			const sessionId = data.session_id as string | undefined;
			if (!sessionId) return;
			// R3: drop the cached transcript so a later switch-in replays from 0.
			feedController.invalidate(sessionId);
			// If the cleared session is on screen, re-hydrate from seq 0: the
			// emptied log folds to zero messages and the view collapses to the
			// "Conversation cleared" hero instead of keeping the stale transcript.
			if (feedController.isFeeding(sessionId)) {
				feedController.restart(sessionId);
			}
			// A cleared conversation has nothing left awaiting the user's input.
			clearAttention(sessionId);
			forgetProseQuestion(sessionId, { cleared: true });
			// This tab's clock: sorts the row, never orders revisions (#2263).
			const clearedAt = new Date().toISOString();
			noteLocalRowStamp(sessionId, clearedAt);
			// Sidebar row: the server zeroed the counters and both revision pairs
			// as part of the clear — mirror that on the row (all patchable fields)
			// instead of re-paging.
			applyRowUpdates(sessionId, {
				turn_count: 0,
				total_cost_usd: 0,
				updated_at: clearedAt,
				last_user_message_seq: null,
				last_user_message_epoch: null,
				last_assistant_question_seq: null,
				last_assistant_question_epoch: null,
			});
			return;
		}

		// A session row was deleted (counterpart of user_session_created). Drop
		// everything this tab holds for it: the cached transcript (R3), any
		// attention/streaming dot, the sidebar row (via reload — the list's
		// shape changed), and the open view if this tab is sitting on the
		// deleted session (mirrors the session_not_found case).
		if (msgType === 'user_session_deleted') {
			const sessionId = data.session_id as string | undefined;
			if (!sessionId) return;
			feedController.invalidate(sessionId);
			// Its watches keep running: list them in every chat at once.
			watchChats.markDeleted(sessionId);
			thoughtChoices.forget(sessionId);
			streamingSessions.update(map => {
				if (!map.has(sessionId)) return map;
				const next = new Map(map);
				next.delete(sessionId);
				return next;
			}, sessionId);
			compactingSessions?.mark(sessionId, false);
			scheduleSessionsReload();
			if (getState().sessionId === sessionId) {
				onNewChat();
			}
			// After the switch away, which records the leaving session.
			clearAttention(sessionId);
			forgetProseQuestion(sessionId);
			pendingQueue.forgetSession(sessionId);
			return;
		}

		// Unified notification funnel: server emitted a user-facing message via
		// app/services/notification_service.emit_notification. Already persisted
		// server-side — feed it to the store for live render + the bell. Actions
		// can't cross the wire as closures, so we rebuild interactive ones
		// ("Send report to support", and "Fix with AI" on source checkouts)
		// here, keyed on `category`.
		if (msgType === 'notification') {
			const n = data.notification as
				| {
						id: string;
						severity: NotificationSeverity;
						surface?: NotificationSurface;
						category?: string;
						title?: string;
						message: string;
						session_id?: string;
						read?: boolean;
						created_at?: number;
						action?: { kind?: string; payload?: Record<string, unknown> } | null;
				  }
				| undefined;
			if (!n) return;

			let action: NotificationAction | undefined;
			let secondaryAction: NotificationAction | undefined;
			let duration_ms: number | undefined;
			if (n.category === 'api_error') {
				// Mirror the legacy api_error UX: 429 is transient (5s, no action),
				// other errors get 10s + "Send report to support" (and "Fix with
				// AI" only when the capabilities say this is a source checkout).
				// History loaded after a reload rebuilds the same buttons.
				duration_ms = n.severity === 'warning' ? 5000 : 10000;
			}
			({ action, secondaryAction } = serverNotificationActions(n));

			// Drop the server-side `{kind, payload}` action descriptor — it can't be
			// rendered directly; the rebuilt closure (if any) is passed separately.
			const { action: _serverAction, ...payload } = n;
			notify.ingest({ ...payload, duration_ms }, action, secondaryAction);
			return;
		}

		if (msgType === 'user_streaming_changed') {
			if (!data.session_id) return;
			const ssId = data.session_id as string;
			const isStreamingFlag = data.is_streaming as boolean;
			const projectId = (data.project_id as string | null) ?? null;
			const worktreeId = (data.worktree_id as string | null) ?? null;
			const worktreeBranch = ((data.worktree_branch as string | null) ?? null) || null;
			streamingSessions.update(map => {
				const newMap = new Map(map);
				if (isStreamingFlag) {
					newMap.set(ssId, { projectId, worktreeId, worktreeBranch });
				} else {
					newMap.delete(ssId);
				}
				return newMap;
			}, ssId);
			// A compaction lives inside a turn: once the turn ends, it has too,
			// even if its "ended" frame never arrived.
			if (!isStreamingFlag) compactingSessions?.mark(ssId, false);
			return;
		}

		// A chat started or stopped compacting. Only the open chat reads its own
		// feed, so this is what lets a background row say Compacting.
		if (msgType === 'user_compaction_changed') {
			if (typeof data.session_id !== 'string' || !data.session_id) return;
			compactingSessions?.mark(data.session_id, data.compacting === true);
			return;
		}

		// Durable pending prompts, sent on every chat WS connect. It REPLACES the
		// map: live session_attention frames missed while disconnected would
		// otherwise leave stale dots, and a fresh page load has no other source.
		if (msgType === 'session_attention_snapshot') {
			const sessions = data.sessions as Array<{ session_id?: string; count?: number; kind?: string; questions?: number }> | undefined;
			const next: AttentionMap = new Map();
			for (const s of sessions ?? []) {
				const entry = serverAttention(s);
				if (s.session_id && entry) next.set(s.session_id, entry);
			}
			backgroundPermissions.update(() => next);
			return;
		}

		if (msgType === 'user_streaming_sessions') {
			const sessions = data.sessions as Array<{ session_id: string; project_id: string | null; worktree_id?: string | null; worktree_branch?: string | null; compacting?: boolean }> | undefined;
			const sessionIds = data.session_ids as string[] | undefined;
			const newMap = new Map<string, StreamingSessionInfo>();
			if (sessions) {
				for (const s of sessions) {
					newMap.set(s.session_id, {
						projectId: s.project_id ?? null,
						worktreeId: s.worktree_id ?? null,
						worktreeBranch: s.worktree_branch ?? null
					});
				}
			} else if (sessionIds) {
				for (const sid of sessionIds) {
					newMap.set(sid, { projectId: null, worktreeId: null });
				}
			}
			streamingSessions.set(newMap);
			// Replaces the set: an "ended" missed while disconnected must not
			// leave a row saying Compacting.
			compactingSessions?.set((sessions ?? []).filter((s) => s.compacting === true).map((s) => s.session_id));
			return;
		}

		if (msgType === 'user_branch_changed') {
			const projectId = data.project_id as string;
			const gitProjectId = gitGetProjectId();
			if (gitProjectId === projectId && !gitGetLoading()) {
				gitRefreshStatus();
				gitRefreshDiffStats();
				// Also fired after PR create/merge (backend reuses this channel),
				// so re-query PR lifecycle to keep Finish/Create-PR fresh everywhere.
				gitRefreshPrState?.();
			}
			return;
		}

		// ── Per-session message switch ────────────────────────────────

		switch (msgType) {
			// ── Session lifecycle ─────────────────────────────────────
			// These handlers accept the sessionId and start the SSE feed,
			// which owns the transcript and streaming state from there on.

			case 'session_created': {
				if (!data.session_id) break;
				const sessionId = data.session_id as string;
				const title = (data.title as string) || undefined;
				const currentState = getState();
				// Authenticate new-session adoption: while awaiting, accept ONLY
				// when the frame echoes our client-generated request_id. This blocks
				// the session-adoption hijack — a server-initiated turn for another
				// session (unpark follow-up / queue drain) unparking on the shared
				// device socket during the awaiting window carries no request_id, so
				// it can never be adopted here. See `pendingRequestId`.
				const createdRequestId = data.request_id as string | undefined;
				if (createdRequestId && pendingQueue.creationMade(createdRequestId)) {
					awayMode.created(sessionId, data.away_mode as boolean | undefined);
				}
				const createdAwaitingMatch = !currentState.sessionId && internal.awaitingNewSession &&
					!!internal.pendingRequestId && createdRequestId === internal.pendingRequestId;
				const acceptCreated = currentState.sessionId === sessionId || createdAwaitingMatch;
				if (acceptCreated) {
					if (createdAwaitingMatch) pendingQueue.adoptSession(sessionId, currentState.messages.map(m => m.commandId));
					internal.awaitingNewSession = false;
					internal.pendingRequestId = null;
					// Set the sessionId and title so the header shows the correct
					// session title immediately (not stale 'New Chat'). Reset
					// activeTasks to [] on session commit (mirrors PR #448) so a
					// prior/foreign session's running-task strip can't flash on the
					// freshly-adopted session before the feed settles.
					update(s => ({ ...s, sessionId, activeTasks: [], ...(title ? { title } : {}) }));
					// Deliver a Stop the user clicked before the id existed (see
					// stopRequestedBeforeSession). Now that we have the id, the
					// backend can interrupt and discard the no-output orphan turn.
					if (internal.stopRequestedBeforeSession) {
						internal.stopRequestedBeforeSession = false;
						wsSend({ type: 'stop', session_id: sessionId, ...(getState().liveTurnId ? { turn_id: getState().liveTurnId } : {}) });
					}
					// Adopt a freshly-minted session by starting the SSE feed
					// (idempotent — start() no-ops if already feeding this id).
					// The feed's replay renders the turn.
					if (!feedController.isFeeding(sessionId)) {
						feedController.start(sessionId);
					}
					onPersistSession();
				}
				// A new row exists server-side — a real list-shape change, but a
				// debounced one (the create is usually followed by title/start/done
				// frames for the same session).
				scheduleSessionsReload();
				break;
			}

			case 'start': {
				if (!data.session_id) break;
				const sessionId = data.session_id as string;
				const currentState = getState();
				// Authenticate new-session adoption (see session_created): while
				// awaiting, accept the `start` frame ONLY when it echoes our
				// client-generated request_id. A server-initiated turn for a foreign
				// session unparking on the shared device socket carries no request_id
				// and so can never hijack the awaiting new chat. See `pendingRequestId`.
				const startRequestId = data.request_id as string | undefined;
				const startAwaitingMatch = !currentState.sessionId && internal.awaitingNewSession &&
					!!internal.pendingRequestId && startRequestId === internal.pendingRequestId;
				const acceptStart = currentState.sessionId === sessionId || startAwaitingMatch;
				// activeTasks is reset only when this frame actually adopts a NEW
				// sessionId (mirrors PR #448) — a `start` for the already-open session
				// (e.g. a pending message becoming the next turn) must not wipe its
				// live task strip.
				const startAdoptsNewSession = currentState.sessionId !== sessionId;
				// A new turn of this chat owes nothing to the last one's estimate.
				clearLiveThinking(sessionId);
				if (acceptStart) {
					if (startAwaitingMatch) pendingQueue.adoptSession(sessionId, currentState.messages.map(m => m.commandId));
					internal.awaitingNewSession = false;
					internal.pendingRequestId = null;
					// Deliver a Stop deferred before the id existed (see
					// stopRequestedBeforeSession) in case 'start' beat
					// 'session_created' here. The flag self-clears so we never
					// double-send.
					if (internal.stopRequestedBeforeSession) {
						internal.stopRequestedBeforeSession = false;
						wsSend({ type: 'stop', session_id: sessionId, ...(getState().liveTurnId ? { turn_id: getState().liveTurnId } : {}) });
					}
					// The SSE feed owns the transcript and streaming state. Adopt the
					// sessionId and start the feed; the feed's replay renders the turn.
					update(s => ({
						...s,
						sessionId,
						...OPTIMISTIC_STREAMING_ON,
						streamStartTime: Date.now(),
						...(startAdoptsNewSession ? { activeTasks: [] } : {}),
					}));
					if (!feedController.isFeeding(sessionId)) {
						feedController.start(sessionId);
					}
					feedController.noteTurnStart?.(sessionId);
					onPersistSession();
				}
				break;
			}

			// hook_event, subagent_*, plugin_message and stream_message_delta fall
			// to the default no-op: the SSE feed replays them from the session's
			// event log, so handling them here would double-render.
			case 'tool_use': {
				const tuSessionId = data.session_id as string | undefined;
				if (!tuSessionId || tuSessionId !== getState().sessionId) break;
				const toolId = data.id as string;
				if (toolId) internal.pendingTools.add(toolId);
				clearLiveThinking(tuSessionId);
				break;
			}

			case 'thinking_progress': {
				const thinkingSessionId = data.session_id as string | undefined;
				const tokens = Number(data.estimated_tokens);
				if (!thinkingSessionId || thinkingSessionId !== getState().sessionId) break;
				if (!Number.isFinite(tokens) || tokens <= 0) break;
				update(s => ({ ...s, liveThinking: { sessionId: thinkingSessionId, tokens, at: Date.now() } }));
				break;
			}

			case 'tool_result': {
				const trSessionId = data.session_id as string | undefined;
				if (!trSessionId || trSessionId !== getState().sessionId) break;
				const toolUseId = data.tool_use_id as string;
				if (toolUseId) internal.pendingTools.delete(toolUseId);
				break;
			}

			case 'subagent_tool_use': {
				const satuSessionId = data.session_id as string | undefined;
				if (!satuSessionId || satuSessionId !== getState().sessionId) break;
				const toolId = data.id as string;
				if (toolId) internal.pendingTools.add(toolId);
				break;
			}

			case 'subagent_tool_result': {
				const satrSessionId = data.session_id as string | undefined;
				if (!satrSessionId || satrSessionId !== getState().sessionId) break;
				const toolUseId = data.tool_use_id as string;
				if (toolUseId) internal.pendingTools.delete(toolUseId);
				break;
			}

			case 'done':
				handleDone(data);
				break;

			case 'stopped':
			case 'interrupted':
				handleStoppedOrInterrupted(data);
				break;

			case 'stop_result': {
				// The worker says this page's Stop reached nothing: the turn it named
				// had already ended and left no work running (#1109). The Stop is
				// over, for no turn, so nothing below waits on it or restores for it.
				const current = getState();
				if (data.stopped !== false || (data.session_id && data.session_id !== current.sessionId)) break;
				const turnId = typeof data.turn_id === 'string' ? data.turn_id : null;
				if (!turnId || current.stopRequestedTurnId !== turnId) break;
				clearStopTimeout();
				update(s => ({
					...s,
					stopRequestedTurnId: null,
					stopTimedOutTurnId: s.stopTimedOutTurnId === turnId ? null : s.stopTimedOutTurnId,
					error: typeof data.message === 'string' && data.message ? data.message : s.error,
				}));
				break;
			}

			case 'error': {
				// A refused send says nothing about the turn already running.
				if (typeof data.client_message_id === 'string') {
					const current = getState();
					const refused = current.messages.find(m => m.role === 'user' && m.commandId === data.client_message_id
						&& m.id.startsWith('user-') && !m.serverId && m.seq == null);
					const owner = pendingQueue.sendOwner(data.client_message_id);
					// null is a real New Chat owner, never a wildcard for the active chat.
					// Prefer command identity even when the refusal names another session.
					const sid = owner ? owner.sessionId : refused ? current.sessionId
						: typeof data.session_id === 'string' ? data.session_id : null;
					// The owner may have taken it, its answer lost: not a refusal. Decide
					// that before anything treats it as one. The send stays unconfirmed:
					// its chip or row stays, nothing is restored for resending (that would
					// run it twice), it stays in the run, and later owner snapshots still
					// apply. Its receipt, a snapshot or an Unsend verdict settles it.
					if (data.maybe_applied === true) {
						const hadChip = pendingQueue.answerLost(sid, data.client_message_id);
						if (sid === getState().sessionId && !hadChip) {
							update(s => ({ ...s, error: SEND_MAYBE_APPLIED_MESSAGE }));
						}
						break;
					}
					// The chat this page waits for will not come.
					if (owner?.creating && owner.creating === internal.pendingRequestId) {
						internal.awaitingNewSession = false;
						internal.pendingRequestId = null;
						internal.stopRequestedBeforeSession = false;
					}
					// Retract/cache the draft before the active-session guard: a refusal
					// can arrive after switching away from an optimistic idle send.
					const recovered = feedController.retractOptimisticSend(sid, data.client_message_id);
					pendingQueue.rejectSend(sid, data.client_message_id, recovered ?? refused?.content, data.not_created === true);
					// A refused send will never run, so a Stop cannot be pressed on it.
					const refusedId = data.client_message_id;
					update(s => retireSends(s, refusedId));
					// It saved no effort either: undo the pin its dispatch moved (#1609),
					// unless a newer one replaced it since.
					const unpin = takeSentEffortPin(refusedId);
					if (unpin) {
						const cached = sessionEphemeralCache.restore(unpin.sessionId);
						if (cached && cached.effortPin === unpin.after) {
							sessionEphemeralCache.save(unpin.sessionId, { ...cached, effortPin: unpin.before });
						}
						if (getState().sessionId === unpin.sessionId && getState().effortPin === unpin.after) {
							update(s => ({ ...s, effortPin: unpin.before }));
							onPersistSession();
						}
					}
					// The feed owns the flip of the chat it feeds: it withdraws it once
					// nothing is left behind it, but never over a turn the socket
					// announced ahead of the feed (#1258, #1499).
					feedController.settleRetiredSends?.(sid);
					if (sid === null && owner && !refused) { // Its page was left.
						notify.banner(`${KEPT_UNSENT_MESSAGE} ${data.message ?? ''}`.trim(), { severity: 'warning', persist: false, duration_ms: 12000 });
						break;
					}
					if (sid !== getState().sessionId) break;
					const fed = sid !== null && feedController.isFeeding(sid);
					// New chat's composer collects its own (`collectKeptWords`).
					const restored = sid === null ? null : pendingQueue.takeWithdrawnRestore(sid);
					// Idle sends echo on the transcript, not in the pending queue.
					// Only recover an unconfirmed local row, never a durable receipt.
					update(s => {
						const recovered = restored ?? (sid !== null && refused?.content != null
							? { prompt: refused.content, uploadPaths: [], uploadReferences: [] } : null);
						// Unfed (a New Chat's first send): only the row raised the flip.
						const optimisticOnly = !fed && refused && s.optimisticStreaming && !s.liveTurnId;
						// The feed may already have withdrawn the flip: nothing runs, no clock.
						const idle = optimisticOnly || (!s.isStreaming && !s.liveTurnId);
						return { ...s,
							...(refused ? { messages: s.messages.filter(m => m !== refused), ...(fed ? {} : { optimisticStreaming: false }) } : {}),
							...(idle ? { isStreaming: false, streamStartTime: null } : {}),
							queuedMessages: pendingQueue.reconcile(s.sessionId, s.queuedMessages),
							error: `Message not sent: ${data.message || 'Please try again.'}`,
							// Still the page it was sent from: its worker is picked again.
							...(owner?.worker && !s.deviceIntent ? { deviceIntent: owner.worker } : {}),
							...restoredDraftFields(s, recovered),
						};
					});
					break;
				}

				// Route by the EVENT's session_id, not the active session — mirror
				// handleDone / handleStoppedOrInterrupted. A BACKGROUND session's
				// error must never reset the ACTIVE session's isStreaming. The
				// backend now stamps session_id
				// on error events (interactive + headless paths); fall back to the
				// active session only when the id is absent (e.g. a synchronous
				// pre-stream command error like an empty prompt).
				const errSessionId = data.session_id as string | undefined;
				const errState = getState();
				const isActiveError = !errSessionId || errSessionId === errState.sessionId;
				const erroredSessionId = errSessionId || errState.sessionId;
				const errMessage = data.message as string;

				// Error frames (including rejected commands) do not establish that
				// the session has no live run. The run-status channel owns the map.

				// Always log for observability (keyed to the session that errored).
				reportClientError({
					source: 'ws',
					message: errMessage || 'Stream error',
					detail: typeof data.detail === 'string' ? data.detail : undefined,
					session_id: erroredSessionId ?? undefined,
				});

				// Only the in-view session surfaces the banner and resets its
				// streaming flag (so the user can send again).
				if (isActiveError) {
					// `offer_fork`: the worker that owns this session is unreachable —
					// the chat renders a "Fork here" action for POST /network/sessions/{id}/fork-here.
					const forkOffer = data.offer_fork === true && erroredSessionId ? erroredSessionId : null;
					// The banner belongs to the failed turn the log records, so the feed
					// clears it once that failure is rewound away or a later turn
					// finishes cleanly (turn-error-banner.ts, #1082 / #1175). The frame
					// names that turn (#1238); one naming a turn the log has already
					// moved past raises nothing.
					const frameTurnId = typeof data.turn_id === 'string' && data.turn_id ? data.turn_id : null;
					if (erroredSessionId && feedController.raiseTurnError(erroredSessionId, errMessage, frameTurnId) === 'outlived') break;
					clearLiveThinking(erroredSessionId);
					update(s => ({
						...s,
						error: errMessage,
						forkOfferSessionId: forkOffer,
						isStreaming: false,
						optimisticStreaming: false,
						streamStartTime: null,
						// A refused Stop refused nothing: its queue is not waiting on rows.
						stopRequestedTurnId: null,
						stopTimedOutTurnId: keepStopRecovery(s.stopTimedOutTurnId, s.liveTurnId),
					}));
				}
				break;
			}

			case 'session_not_found': {
				if (!data.session_id) break;
				const missingId = data.session_id as string;
				console.warn(`[ActiveSession] Session not found: ${missingId}`);
				// The row is gone server-side: a list-shape change, debounced.
				scheduleSessionsReload();
				const currentId = getState().sessionId;
				if (currentId === missingId) {
					onNewChat();
					// The notice replaces the old one-line error, which the
					// New Chat reset cleared before anyone could read it.
					markChatUnavailable(missingId, 404);
				}
				break;
			}

			case 'queued_message_removal': {
				const removalSessionId = data.session_id as string | undefined;
				const sid = removalSessionId ?? getState().sessionId;
				const key = (data.client_message_id ?? data.message_id) as string;
				const rawVerdict = data.verdict ?? (data.outcome === 'cancelled' ? 'withdrawn' : data.outcome);
				// Old workers cannot fence an unknown id. Retire the orphan without
				// claiming it was withdrawn, and warn before the words are resent.
				const verdict = rawVerdict === 'not_found' ? 'withdrawn' : rawVerdict;
				const state = getState();
				const entry = state.queuedMessages.find(m => (m.clientMessageId ?? m.id) === key);
				if (verdict !== 'withdrawn' && verdict !== 'already_delivered') {
					pendingQueue.removalFailed(sid, key);
					if (sid !== state.sessionId) break;
					update(s => ({ ...s,
						queuedMessages: s.queuedMessages.map(m => m === entry ? { ...m, status: undefined } : m),
						error: typeof data.message === 'string' ? data.message : 'Cancellation was not confirmed. The message has not been withdrawn. Please try again.',
					}));
					break;
				}
				pendingQueue.applyRemovalVerdict(sid, key, rawVerdict === 'not_found' ? rawVerdict : verdict,
					typeof data.message_id === 'string' ? data.message_id : undefined);
				// A withdrawn message will never run, so a Stop cannot be pressed on
				// it. One already delivered won the race and stays (send-run.ts).
				if (verdict === 'withdrawn') {
					update(s => retireSends(s, key, entry?.clientMessageId));
					feedController.settleRetiredSends?.(sid);
				}
				if (sid !== state.sessionId) break; // retain for that session's next switch-in
				const restored = pendingQueue.takeWithdrawnRestore(sid);
				update(s => ({ ...s,
					queuedMessages: pendingQueue.reconcile(s.sessionId, s.queuedMessages),
					error: rawVerdict === 'not_found' ? 'No pending message was found. Your text was recovered; check the conversation before resending.' : null,
					...restoredDraftFields(s, restored),
				}));
				if (verdict !== 'already_delivered') break;
				notify.warning(
					'Already sent: the agent read this message before it could be cancelled. Send a follow-up to correct it.',
					{ category: 'queued-message-already-delivered', session_id: removalSessionId, persist: false }
				);
				break;
			}

			case 'query_queued':
				if (typeof data.client_message_id === 'string') {
					pendingQueue.acknowledgeSend((data.session_id as string | undefined) ?? getState().sessionId, data.client_message_id);
				}
				// Ack that a send landed in the queue instead of starting a turn —
				// the ordinary outcome of sending while a turn is live. The live turn
				// is untouched, so this frame must NOT clear isStreaming or prune the
				// streaming map (`turn.*` sync events own that). The pending bubble
				// itself is driven by the separate `queue_updated` broadcast.
				break;

			case 'ping': {
				wsSend({ type: 'pong' });
				break;
			}

			case 'api_error': {
				// API-level errors (e.g. Anthropic 429/5xx) are now surfaced through
				// the unified notification funnel: the backend emits a `notification`
				// event (persisted + the bell + every device) which the handler above
				// renders — including the report / "Fix with AI" actions. We no longer toast
				// here (that would double up). We DO still log to the durable
				// error_log for observability (GetAppErrors), keyed off `status`.
				const status = Number(data.status ?? 0);
				const customMessage = typeof data.message === 'string' ? data.message : '';
				let message: string;
				if (status === 429) {
					message = customMessage || 'Rate limited — slow down or wait for the next window.';
				} else if (status >= 500 && status < 600) {
					message = customMessage || `Service error: HTTP ${status}`;
				} else if (status > 0) {
					message = customMessage || `API error: HTTP ${status}`;
				} else {
					message = customMessage || 'An API error occurred.';
				}
				const apiErrSessionId = getState().sessionId ?? undefined;
				reportClientError({
					source: 'ws',
					message,
					status_code: status > 0 ? status : undefined,
					session_id: apiErrSessionId,
				});
				break;
			}

			case 'rate_limit': {
				// Live SDK rate-limit event — refines a single usage window of the
				// EMITTING install's bucket. `instance_id` tags which install it came
				// from (relayed remote-session events carry the worker's id); the
				// store routes by it so an offloaded session's usage lands in the
				// right bucket. ContextUsageBar reads the store reactively.
				// The backend keys every window on the CLI's `rate_limit_type`; a
				// frame without one names no window, so it is dropped (never filed
				// under a made-up "unknown" row).
				const rateLimitType = data.rate_limit_type;
				if (typeof rateLimitType !== 'string' || !rateLimitType) {
					if (!warnedUntypedRateLimit) {
						warnedUntypedRateLimit = true;
						console.warn('[ws] dropping rate_limit frame without a window type', data);
					}
					break;
				}
				rateLimit.applyLiveEvent({
					status: typeof data.status === 'string' ? data.status : undefined,
					rate_limit_type: rateLimitType,
					resets_at: data.resets_at as string | undefined,
					utilization: data.utilization as number | undefined,
					session_id: data.session_id as string | undefined,
					instance_id: (data.instance_id as string | null | undefined) ?? undefined,
				});
				break;
			}

			case 'heartbeat': {
				const pendingPermCount = data.pending_permissions as number | undefined;
				const pendingQCount = data.pending_questions as number | undefined;
				if (pendingPermCount && pendingPermCount > 0) {
					const cs = getState();
					if (!cs.pendingPermissions || cs.pendingPermissions.length === 0) {
						wsSend({ type: 'get_pending_permissions' });
					}
				}
				if (pendingQCount && pendingQCount > 0) {
					const cs = getState();
					if (!cs.pendingQuestions || cs.pendingQuestions.length === 0) {
						wsSend({ type: 'get_pending_questions' });
					}
				}
				break;
			}

			case 'permission_request': {
				const requestSessionId = data.session_id as string | undefined;
				const currentSessionId = getState().sessionId;
				if (requestSessionId && requestSessionId !== currentSessionId) {
					// `queue_total` is the server's own count of this queue, so the
					// echo on the second socket changes nothing. An older worker
					// publishes no other count for a prompt relayed to its parent.
					setQueueAttention(requestSessionId, 'permission', Math.max(1, Number(data.queue_total) || 1));
					break;
				}
				const request = {
					session_id: requestSessionId ?? currentSessionId ?? undefined,
					request_id: data.request_id as string,
					tool_name: data.tool_name as string,
					tool_input: data.tool_input as Record<string, unknown>,
					queue_position: data.queue_position as number | undefined,
					queue_total: data.queue_total as number | undefined,
					// Slice D enrichment (SDK 0.1.81+) — forwarded only when present.
					title: data.title as string | undefined,
					display_name: data.display_name as string | undefined,
					description: data.description as string | undefined,
					decision_reason: data.decision_reason as string | undefined,
					blocked_path: data.blocked_path as string | undefined,
					// Asked in the assistant's conversation instead of on a card.
					...(data.assistant_confirm && typeof data.assistant_confirm === 'object'
						? { assistant_confirm: data.assistant_confirm as PermissionRequestType['assistant_confirm'] }
						: {}),
					// Who asked, on a subagent's prompt (names the worker of a relayed one).
					...(data.provider_agent && typeof data.provider_agent === 'object'
						? { provider_agent: data.provider_agent as PermissionRequestType['provider_agent'] }
						: {}),
					// A prompt the server will not let anyone defer (Switch model).
					...(data.deferrable === false ? { deferrable: false } : {}),
				} as PermissionRequestType;

				// The same prompt now arrives twice by design: once on the origin
				// socket that owns the query and once on the user-wide device
				// fan-out (both legs are best-effort, so neither can be dropped).
				// Ignore the echo — re-appending would double the modal queue and
				// fire a second "waiting for response" notification.
				if (getState().pendingPermissions.some(p => p.request_id === request.request_id)) {
					break;
				}

				setQueueAttention(request.session_id, 'permission', 0);
				onNotifyWaitingForResponse('permission', { toolName: request.tool_name });
				// The live frame never says how long an answer may be kept; only
				// the pending_permissions projection does (`remember_scopes`).
				// Ask for it now. Until it arrives the card offers one-shot only.
				requestRememberScopes();
				update(s => ({
					...s,
					pendingPermissions: [...s.pendingPermissions, request],
					// Slice B: if this request was previously deferred and is now
					// being re-broadcast (after `requeue_deferred_permissions`),
					// drop it from the deferred queue to avoid duplicates.
					deferredPermissions: s.deferredPermissions.filter(
						p => p.request_id !== request.request_id
					),
				}));
				break;
			}

			case 'permission_queue_update': {
				const queueSessionId = data.session_id as string | undefined;
				if (queueSessionId && queueSessionId !== getState().sessionId) {
					const remainingCount = data.remaining_count as number | undefined;
					if (remainingCount !== undefined) setQueueAttention(queueSessionId, 'permission', remainingCount);
					break;
				}
				// The requeue reply names `requeued_ids` and carries no `resolved_ids`;
				// the requeued requests arrive again as permission_request frames.
				const resolvedIds = Array.isArray(data.resolved_ids) ? data.resolved_ids as string[] : [];
				if (resolvedIds.length === 0) break;
				update(s => ({
					...s,
					pendingPermissions: s.pendingPermissions.filter(p => !resolvedIds.includes(p.request_id)),
				}));
				break;
			}

			case 'permission_response_ack':
			case 'permission_timeout': {
				const responseSessionId = data.session_id as string | undefined;
				if (responseSessionId && responseSessionId !== getState().sessionId) break;
				const requestId = data.request_id as string;
				// An answer the server refused but left waiting (say a kept answer
				// it cannot save here) keeps its card, with the reason and any
				// fresher remember_scopes, so it can be answered again.
				const result = (data.result && typeof data.result === 'object' ? data.result : {}) as Record<string, unknown>;
				const refusal = data.type === 'permission_response_ack' ? answerRefusal(result) : null;
				if (refusal) {
					update(s => ({
						...s,
						pendingPermissions: s.pendingPermissions.map(p => p.request_id !== requestId ? p : {
							...p,
							answer_error: refusal,
							...(Array.isArray(result.remember_scopes)
								? { remember_scopes: (result.remember_scopes as unknown[]).filter((x): x is string => typeof x === 'string') }
								: {}),
						}),
					}));
					break;
				}
				update(s => ({
					...s,
					pendingPermissions: s.pendingPermissions.filter(p => p.request_id !== requestId),
				}));
				break;
			}

			case 'pending_permissions': {
				// `session_id: null` is the server's empty reply for a socket with no
				// session selected (no load_session / watch_session yet). It says
				// nothing about the active session, so it must not clear its modal.
				if (data.session_id === null) break;
				const pendingSessionId = data.session_id as string | undefined;
				// A cross-install relay-read failure replies with `stale: true` and a
				// non-authoritative (local, empty) list. Replacing pendingPermissions /
				// deferredPermissions with it would wipe an open permission modal on
				// every reconnect/switch resync. Leave state untouched; a later
				// authoritative reply (no marker) reconciles. A successful relay, even
				// with zero items, is authoritative and omits the marker so it flows
				// through below.
				if (data.stale === true) {
					console.debug('[ws] ignoring stale pending_permissions (relay to owner failed)');
					break;
				}
				// Some backends spell the active-queue field `requests`, others
				// (per SDK 0.1.81 contract) ship it under `pending`. Accept both.
				const activeRaw =
					(data.requests as PermissionRequestType[] | undefined) ??
					(data.pending as PermissionRequestType[] | undefined) ??
					[];
				const requests = mapPermissionRequests(activeRaw, pendingSessionId);
				// Slice B: a fresh-server (SDK 0.1.81+) also reports deferred items.
				const deferredRaw = (data.deferred as PermissionRequestType[] | undefined) ?? [];
				const deferred = mapPermissionRequests(deferredRaw, pendingSessionId);

				if (pendingSessionId && pendingSessionId !== getState().sessionId) {
					setQueueAttention(pendingSessionId, 'permission', requests.length);
					break;
				}
				update(s => ({
					...s,
					pendingPermissions: requests,
					deferredPermissions: deferred,
				}));
				setQueueAttention(pendingSessionId, 'permission', 0);
				break;
			}

			case 'user_question': {
				const questionSessionId = data.session_id as string | undefined;
				const currentSessionId = getState().sessionId;
				// The server's count follows this frame and marks a chat that is not open.
				if (questionSessionId && questionSessionId !== currentSessionId) break;
				const rawQuestions = data.questions as Array<Record<string, unknown>>;
				const normalizedQuestions = rawQuestions.map((q, idx) => ({
					question: q.question as string || '',
					header: q.header as string || `Question ${idx + 1}`,
					options: Array.isArray(q.options) ? q.options.map((opt: unknown) => ({
						label: typeof opt === 'object' && opt !== null ? (opt as Record<string, unknown>).label as string || '' : String(opt),
						description: typeof opt === 'object' && opt !== null ? (opt as Record<string, unknown>).description as string || '' : '',
					})) : [],
					multiSelect: Boolean(q.multiSelect),
					// A question answered with a picker instead of options (#1827).
					...(q.picker === 'model' ? { picker: 'model' as const } : {}),
				}));

				const request = {
					session_id: questionSessionId ?? currentSessionId ?? undefined,
					request_id: data.request_id as string,
					tool_use_id: data.tool_use_id as string,
					questions: normalizedQuestions,
					nonblocking: data.nonblocking === true,
				} as UserQuestionRequest;

				setQueueAttention(request.session_id, 'question', 0);
				onNotifyWaitingForResponse('question', { questionCount: request.questions.length });
				// Dedup by request_id: a reconnect resync (get_pending_questions ->
				// pending_questions) can race with this live event, and without this
				// guard the same question would render twice.
				update(s => s.pendingQuestions.some(q => q.request_id === request.request_id)
					? s
					: { ...s, pendingQuestions: [...s.pendingQuestions, request] });
				break;
			}

			case 'user_question_response_ack':
			case 'user_question_timeout': {
				const responseSessionId = data.session_id as string | undefined;
				const requestId = data.request_id as string;
				// The sent mark is global (#891): drop it whatever chat is open, or
				// an ack that lands after a chat switch leaves the question hidden
				// when the user comes back (the resync restores it, the mark hides it).
				unmarkQuestionSent(requestId);
				if (responseSessionId && responseSessionId !== getState().sessionId) break;
				// A failed ack carries WHY it failed. Only a retryable delivery
				// failure (`reason: 'relay_offline'` — owner install unreachable)
				// keeps the modal up so the user's in-progress answer isn't lost.
				// Every other failure (`not_pending`, or a legacy ack without a
				// reason) means the owner authoritatively has no such pending
				// question — the modal is stale and must be dismissed, matching
				// pre-relay behavior. The shared `user_question_timeout` type
				// carries NO success field, so it also removes unconditionally.
				if (
					data.type === 'user_question_response_ack' &&
					data.success === false &&
					data.reason === 'relay_offline'
				) {
					// The tray closed on the tap (#891); bring it back, draft intact.
					unmarkQuestionSent(requestId);
					notify.error(
						"Couldn't deliver your answer — the owning device is unreachable. Try again.",
						{ category: 'user-question-relay-error', session_id: responseSessionId }
					);
					break;
				}
				update(s => ({
					...s,
					pendingQuestions: s.pendingQuestions.filter(q => q.request_id !== requestId),
				}));
				unmarkQuestionSent(requestId);
				break;
			}

			case 'pending_questions': {
				// See pending_permissions: a null session_id is the no-session reply.
				if (data.session_id === null) break;
				const pendingSessionId = data.session_id as string | undefined;
				// A cross-install relay-read failure replies with `stale: true` and a
				// non-authoritative (local, empty) list. Replacing pendingQuestions with
				// it would wipe a locally-open question modal (losing in-progress
				// answers) on every reconnect/switch resync. Leave state untouched; a
				// later authoritative reply (no marker) reconciles. A successful relay,
				// even with zero questions, is authoritative and still clears stale
				// modals — that omits the marker so it flows through below.
				if (data.stale === true) {
					console.debug('[ws] ignoring stale pending_questions (relay to owner failed)');
					break;
				}
				const questions = mapUserQuestions(
					(data.questions as UserQuestionRequest[] | undefined) ?? [],
					pendingSessionId
				);
				if (pendingSessionId && pendingSessionId !== getState().sessionId) {
					setQueueAttention(pendingSessionId, 'question', questions.length);
					break;
				}
				update(s => {
					const existingIds = new Set(s.pendingQuestions.map(q => q.request_id));
					const newIds = new Set(questions.map(q => q.request_id));
					const same = existingIds.size === newIds.size && [...existingIds].every(id => newIds.has(id));
					if (same) return s;
					return { ...s, pendingQuestions: questions };
				});
				setQueueAttention(pendingSessionId, 'question', 0);
				break;
			}

			case 'vault_changed': {
				// The worker says a session's Vault changed and how many
				// requests/approvals now wait for the owner (#1807). The open chat's
				// panel refetches through resourceSync and publishes its own count;
				// this keeps every other session's "Needs you" mark current. An
				// older worker sends no count: leave the mark as it is.
				const accessSessionId = data.session_id;
				const pending = data.pending;
				if (typeof accessSessionId === 'string' && accessSessionId
					&& typeof pending === 'number' && Number.isFinite(pending)) {
					setVaultPending(accessSessionId, pending);
				}
				break;
			}

			case 'session_attention': {
				// User-level broadcast: a (possibly background) session is awaiting
				// the user's input. Reaches every one of the user's devices, so the
				// sessions board lights up regardless of which tab owns the query.
				const attnSessionId = data.session_id as string | undefined;
				if (!attnSessionId) break;
				const entry = serverAttention(data);
				// The active session surfaces the prompt through its own modal, not a
				// background dot. But session_attention is the ONE signal that always
				// reaches us: the per-socket user_question/permission_request event is
				// lost whenever its origin socket died (reconnect mid-turn rebinds
				// broadcast_func nowhere), the turn is headless, or it originated on
				// another device/install. So rather than blindly ignore it, use it as a
				// resync trigger — ask the server to replay the pending queues for the
				// active session. The pending_permissions/pending_questions replies
				// REPLACE by request_id, so re-requesting never double-shows a modal.
				if (entry && attnSessionId === getState().sessionId) {
					const cs = getState();
					if (!cs.pendingPermissions || cs.pendingPermissions.length === 0) {
						wsSend({ type: 'get_pending_permissions' });
					}
					if (!cs.pendingQuestions || cs.pendingQuestions.length === 0) {
						wsSend({ type: 'get_pending_questions' });
					}
					break;
				}
				backgroundPermissions.update(map => withAttention(map, attnSessionId, entry));
				break;
			}

			default:
				break;
		}
	}

	return { handleMessage };
}
