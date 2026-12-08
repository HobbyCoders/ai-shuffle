/**
 * Active Session Store — Single-session model replacing the multi-tab architecture.
 *
 * One WebSocket connection, one active session at a time.
 * Session switching saves ephemeral state to sessionEphemeralCache and restores it.
 * The SSE-fed reducer (feed-controller) is the single writer of the transcript +
 * streaming state; WebSocket carries lifecycle, permissions, and questions.
 *
 * Uses manual subscribe() pattern for backward compatibility with
 * $storeName auto-subscription in .svelte files.
 *
 * Sub-modules (in ./session/):
 * - session-init.ts      — init/destroy lifecycle
 * - message-sender.ts    — sendMessage, worktree creation, message queue
 * - permission-handler.ts — permission/question responses
 * - draft-manager.ts     — draft, scroll, error, system messages, rewind, takeover
 */

import type { PermissionRequest as PermissionRequestType, UserQuestionRequest, Profile } from '$lib/api/client';
import { api, getErrorMessage, recheckAuthOn401 } from '$lib/api/client';
import { acceptUserEvent } from '$lib/services/user-event-dedupe';
import type { SessionAttention } from './session/ws-message-handlers';
import { dismissSettledSessionPrompts, snapshotSessionPrompts, type SettlePromptSnapshot } from './session/settle-prompts';
import type { SdkContextUsage } from '$lib/api/sessions';
import type { LiveCompaction } from './session/v2/reducer';

// Session infrastructure
import { createWsConnection, type WsConnection, type ManualReconnectState } from './session/ws-connection';
import { createMessageHandlers, type InternalMutableState } from './session/ws-message-handlers';
import {
	createSessionSwitcher,
	getPersistedProfile,
	getPersistedWorktreeIntent, setPersistedWorktreeIntent, projectRejectsWorktrees,
	getPersistedModel, getPersistedEffort, getPersistedPermissionMode, normalizePermissionMode, getPersistedFastMode, getPersistedUltrafastMode,
	getPersistedContextWindowChoice, setPersistedRunBinding,
	reconciledSessionMode, attachedSinceSaved, listedComposeMode, sessionModelBinding, type AttachRowFields, SPENT_CHECKOUT,
} from './session/session-switcher';

// Extracted sub-modules
import type { SendReservation } from './session/send-order';
import type { Creation } from './session/message-sender';
import { resolveSessionProject } from './session/session-project';
import { createSessionInit, setSkipRestore, bumpInitGeneration, getInitGeneration, tabWillRestoreChat, noteBootProjectPick, hasBootProjectPick, tabComposeHasProject } from './session/session-init';
import { holdsDispatchedOpening } from './session/worktree-opening';
// V2 Phase 1: SSE-fed reducer store for v2_stream sessions (single writer).
import { markChatUnavailable, clearUnavailableChat } from './unavailable-chat';
import { feedController } from './session/v2/feed-controller';
import { createMessageSender } from './session/message-sender';
import { queueHydration } from './session/queue-hydration';
import { markBindingHydrated, markBindingPicked, type ComposerBindingFlags } from './session/composer-binding';
import { createPermissionHandler } from './session/permission-handler';
import { createDraftManager } from './session/draft-manager';
import { hasComposerDraft } from './session/composer-suggestion';
import { markNewChatDraftNeedsPick, newChatDraftNeedsPick, readDraft } from './session/draft-persistence';
import { registerReloadBlocker } from '$lib/services/app-update';

// Caches and helpers
import { sessionEphemeralCache } from './session-cache';
import { sessionOwnerEpoch } from './session-owner';
import { notify } from './notifications';
import { getOrCreateDeviceId } from './device-id';
import { getPersistedDeviceIntent, setPersistedDeviceIntent } from './worker-selection';
import { appData } from './app-data.svelte';
import { composerPreferences, composerSpeed, resolveComposerProject, type ComposerSpeed } from './composer-preferences';
import { type SessionMode } from './sessionMode.svelte';
import { noProjectPermission } from '$lib/components/chat/session-scope';
import { git } from './git.svelte';
import { untrack } from 'svelte';
import { createStore, createSubscribers, shallowEqual } from './store-utils';
import { ensureModelRegistryHydrated } from '$lib/constants/models.svelte';
import { clampStandardCap, contextWindowForChoice, contextChoiceFromWindow, getModelContextControl, type ContextWindowChoice } from '$lib/constants/model-context';
import { standardContextCap } from './session/context-window';
import { clearSentQuestions } from './session/sent-questions';
import { getDefaultModel, isFastModeCapable, isUltrafastCapable } from '$lib/constants/models';
// Shared types
import type {
	ChatMessage, MessageType,
	QueuedMessage, PendingPeerMessage, ExecutionMode, DeviceIntent, Task
} from './types';

// ─── Module-Level Exports ────────────────────────────────────────────────────

// The cross-device streaming map lives in its own module, so the session list
// loader can seed it without importing this store (#1527).
export { streamingSessions, compactingSessions, type StreamingSessionInfo } from './streaming-sessions';
import { streamingSessions, compactingSessions } from './streaming-sessions';

// ─── backgroundPermissions ────────────────────────────────────────────────────

const _bpStore = createStore<Map<string, SessionAttention>>(new Map());

/** Track pending prompts (permissions + questions) for non-active sessions.
 *  The value carries the outstanding count AND which kind arrived last, so the
 *  sidebar can distinguish "Needs Permission" from "Has Question". */
export const backgroundPermissions = {
	get current() { return _bpStore.current; },
	subscribe: _bpStore.subscribe,
	set: _bpStore.set,
	update: _bpStore.update,
};

// ─── Interfaces ──────────────────────────────────────────────────────────────

/** Full reactive state for the single active session. */
export interface ActiveSessionState {
	sessionId: string | null;
	/** Ownership from /live, including sessions absent from the sidebar. */
	isRemote?: boolean;
	ownerDeviceName?: string | null;
	/** The open chat's id once this visit's own /live answer said this worker
	 *  runs it. Unlike `isRemote` (seeded from a sidebar row, which can lag a
	 *  hand-off), only that answer sets it; every switch clears it. */
	confirmedLocalSession?: string | null;
	/** Whether this surface has a project ('code') or not ('chat'); 'voice'
	 *  only on historical call sessions. For an OPEN session it is the row's
	 *  own mode; on a new-session screen it follows the project pick (#371
	 *  step 4: no project by default, picking one makes it 'code'). */
	mode: SessionMode;
	title: string;
	messages: ChatMessage[];
	/** Locally admitted text-send intent, including sends with no transcript echo.
	 * Published atomically with error dismissal; automatic queue handoff and Stop
	 * never advance it. Session-scoped so a delayed send cannot reset another view. */
	/** `commandIds`: this page's sends in this session that may still run, oldest first
	 *  (session/send-run.ts). Retiring one does not bump `revision`: it is not a send. */
	localSendIntent?: { sessionId: string | null; revision: number; commandIds?: string[] };
	/** Whether a turn is live for this session.
	 *
	 *  SINGLE WRITER (finding S6): the SSE feed's reducer, folded through
	 *  feed-controller. The one sanctioned exception is `optimisticStreaming`
	 *  below, which the fold ORs in and clears. Nothing else may write this
	 *  field — competing writers produced the turn-start indicator stutter
	 *  (a WS `start` flipped it true, an SSE frame folded before `turn.started`
	 *  flipped it back, `turn.started` flipped it true again). */
	isStreaming: boolean;
	/** Optimistic streaming flip: the user hit send (or a WS `start` landed) and
	 *  the server has not yet reported `turn.started` on the event feed.
	 *
	 *  Set through `feedController.noteOptimisticSend()` / by the send paths in
	 *  message-sender; READ AND CLEARED by the feed fold, which publishes
	 *  `isStreaming = reducer.isStreaming || optimisticStreaming` and drops the
	 *  flag the moment the reducer confirms a live turn. Never write
	 *  `isStreaming` directly instead of this.
	 *
	 *  Optional in the type only so existing full-state literals (and other
	 *  modules' fixtures) keep compiling; `defaultState()` always sets it, and
	 *  every read treats `undefined` as false. */
	optimisticStreaming?: boolean;
	/** Id of the turn currently believed live (from the v2 feed's `turn.*`
	 *  events; null when no turn is live). Read at Stop-press time so the stop
	 *  targets that turn — a stop delivered after its turn settled then no-ops
	 *  server-side instead of interrupting the successor turn (GitHub #585). */
	liveTurnId: string | null;
	/** The turn this device pressed Stop on, or STOP_TURN_NOT_NAMED before the feed names it (see not-sent-hold). */
	stopRequestedTurnId?: string | null;
	/** The sends that waiting Stop was pressed on that may still run, oldest first. An
	 * unnamed Stop is named only by one of their receipts, and ends when none is left. */
	stopRequestedPressedOn?: string[] | null;
	/** This Stop attempt timed out: its turn id, or STOP_TURN_NOT_NAMED until the feed names it.
	 * Reset by another Stop, a successor, a refused command, or navigation. */
	stopTimedOutTurnId?: string | null;
	/** The send a timed-out Stop was pressed on; its receipt names STOP_TURN_NOT_NAMED's turn. */
	stopTimedOutCommandId?: string | null;
	/** The sends that Stop was pressed on that may still run, oldest first (the first is
	 * `stopTimedOutCommandId`). It only ever hands off within these (send-run.ts). */
	stopTimedOutPressedOn?: string[] | null;
	/** The feed's last seq when that Stop was pressed: history up to it is older than the Stop. */
	stopTimedOutAfterSeq?: number | null;
	/** The latest turn is parked on background work (v2 feed `turn.parked`,
	 *  cleared by the next `turn.*`). Keeps the transcript from folding a parked
	 *  turn in the moment between its last task finishing and the wake turn
	 *  starting. Optional: only the v2 feed writes it; undefined reads as false. */
	turnParked?: boolean;
	/** Model the SDK's MAIN lane is ACTUALLY running for the live/last turn,
	 *  surfaced by the v2 feed's `system.note`/`model_info` events (null when no
	 *  note has arrived). Compared against the effective model selection to flag
	 *  a mid-turn reroute in the composer. Transient — reset on every session
	 *  switch / new chat and re-derived from the feed replay. */
	liveModel: string | null;
	/** The model that was REQUESTED for the turn `liveModel` reports on (from
	 *  the same `model_info` note). Transient — reset on every session switch /
	 *  new chat and re-derived from the feed replay, same as `liveModel`. */
	liveRequestedModel: string | null;
	/** Resolved model provider for the turn `liveModel` reports on (from the same
	 *  `model_info` note). null = native Anthropic; non-null = a gateway provider
	 *  session, in which case the composer suppresses the reroute pill (a provider
	 *  model never matches a Claude family). Transient — same lifecycle as
	 *  `liveModel`. Ignored when the note says `rerouted` itself. */
	liveProvider: string | null;
	/** The backend's `model_info.rerouted` for the same turn: null when the
	 *  note did not carry it. Preferred over the family heuristic. Same
	 *  lifecycle as `liveModel`. */
	liveRerouted?: boolean | null;
	/** `model_info.reroute_reason` (`refusal_fallback` | `availability`), else null. */
	liveRerouteReason?: string | null;
	/** Compaction in progress (or just failed) on the live turn, from the v2
	 *  feed's `system.compaction_status`. Drives the "Compacting context…"
	 *  indicator and the sidebar's "Compacting" word. Transient — same
	 *  lifecycle as `liveModel`. */
	liveCompaction?: LiveCompaction | null;
	/** The model's latest live thinking estimate, for the working line (#1271).
	 *  Never in the transcript. Names its chat, so a switch cannot show it elsewhere. */
	liveThinking?: { sessionId: string; tokens: number; at: number } | null;
	wsConnected: boolean;
	wsReconnectRequired: boolean;
	/** The user's own Reconnect tap: `connecting` while that handshake runs (the
	 *  control shows busy and ignores further taps), `failed` once it was lost
	 *  before opening, `idle` otherwise. A successful connect resets it. */
	wsManualReconnect: ManualReconnectState;
	error: string | null;
	/** Session the server offered to fork locally: an `error` frame with
	 *  `offer_fork` means the worker that owns the session is unreachable.
	 *  Cleared together with `error`. */
	forkOfferSessionId?: string | null;
	/** The `error` text whose banner is held back because its failed turn's
	 *  own transcript error row shows the same words, or is about to (#1341).
	 *  While it equals `error`, the banner steps aside unless it offers an
	 *  action (Fork here). Set only by the feed controller. */
	errorBannerHeld?: string | null;
	profile: string;
	sessionProfileId: string | null;
	currentQueryProfileId: string | null;
	project: string;
	/** Origin-keyed `projects_v2` id. Set alongside `project` for a local
	 *  catalog row; set alone (with `project` empty) for remote-only compose. */
	projectV2Id: string | null;
	totalTokensIn: number;
	totalTokensOut: number;
	totalCacheCreationTokens: number;
	totalCacheReadTokens: number;
	contextUsed: number | null;
	contextMax: number;
	/**
	 * Context breakdown for the most recent model call, delivered on the
	 * `turn.usage` event stream rather than fetched. Lets the context bar
	 * refresh per model call while a turn runs; the turn-end fetch still
	 * overrides it with the persisted final. Null until a snapshot arrives.
	 */
	liveContextUsage: SdkContextUsage | null;
	modelOverride: string | null;
	permissionModeOverride: string | null;
	effortLevelOverride: string | null;
	/** Fast service tier for this session — faster output at a higher price, and
	 *  a cleared prompt cache whenever it flips. Only offered on models that
		 *  support it (`isFastModeCapable`); false everywhere else. */
		fastMode: boolean;
		/** Fast refined to OpenAI's Ultrafast tier. Meaningful only while
		 *  `fastMode` is on, and only on a model that offers it
		 *  (`isUltrafastCapable`); code that knows only `fastMode` runs Fast. */
		ultrafastMode?: boolean;
		/** The owner (`speedOwnerKey`) that answered an Ultrafast pick as plain
		 *  Fast because it predates speed tiers. While that owner still runs the
		 *  chat, the speed control offers Fast on/off (`ultrafastRefusedHere`). */
		ultrafastRefusedBy?: string | null;
/** Agent / access / Fast fields that still hold a placeholder until the
	 *  session's own binding arrives from `/live` (#418). Shown as loading and
	 *  never sent. See session/composer-binding.ts. */
	bindingUnhydrated?: ComposerBindingFlags;
	/** Agent / access / Fast fields changed locally and not sent yet. */
	bindingPicks?: ComposerBindingFlags;
	/** The running turn a Fast change is waiting out, as the worker named it
	 *  (the run-settings answer, or `/live` on a reload). See `fastChangeWaits`. */
	fastAppliesTurnId?: string | null;
	/** Additional projects for this chat only. The main project remains its cwd. */
	workspaceProjectIds?: string[];
	/** Semantic 1M vs model-family standard-window choice for eligible GPT/Claude models. */
	contextWindowChoice: ContextWindowChoice;
	/** The open chat's saved context-window pin as this client last saw it
	 *  acknowledged (null: none saved; undefined: not known yet). Sent beside a
	 *  send's window so the worker can tell an outdated window from a pick (#1895). */
	contextWindowPin?: number | null;
	/** The open chat's saved effort as this client last saw it acknowledged
	 *  (null: Auto; undefined: not known yet). Sent beside a send's effort so
	 *  the worker can tell an outdated level from a pick (#1609). */
	effortPin?: string | null;
	/** The open chat's stored legacy project id as `/live` reported it, with the
	 *  chat and shared id it came with (#1725). Read by `openChatStoredProjectId`
	 *  only while both still match, for a chat absent from the sidebar list. */
	liveStoredProject?: { sessionId: string; projectV2Id: string | null; projectId: string | null; unconfirmed?: boolean };
	pendingPermissions: PermissionRequestType[];
	/** Slice B (SDK 0.1.81): permission requests the user deferred — visible as a
	 *  "N deferred" pill below the chat. Re-broadcast on `requeue_deferred_permissions`. */
	deferredPermissions: PermissionRequestType[];
	pendingQuestions: UserQuestionRequest[];
	queuedMessages: QueuedMessage[];
	/**
	 * #524: the executing worker could not confirm `queuedMessages` (its queue
	 * read came back `unavailable`, or never came back). The bubbles are kept and
	 * read as unconfirmed until an available snapshot lands. See queue-hydration.
	 */
	queueStale?: boolean;
	pendingPeerMessages: PendingPeerMessage[];
	/** Authoritative queued-peer cancellations from the durable event feed. */
	cancelledPeerTurnIds?: string[];
	/**
	 * Currently-running background tasks (sub-agents + shell subprocesses) for
	 * the active session. Default `[]`. Written by the poller's onPollApplied
	 * callback from each /live response. Non-empty exactly while the session has
	 * background work in flight — including while a turn is PARKED (isStreaming
	 * may be false then). Drives the ActiveTasks strip + the "waiting for N
	 * background task(s)" parked indicator.
	 */
	activeTasks: Task[];
	draft: string;
	scrollTop: number;
	streamStartTime: number | null;
	/** Compose-time Local/Worktree toggle intent, chosen by the user before the
	 *  first message. No metadata source of its own (a new session has no
	 *  worktree yet) — this is pure UI state, never derived from the session's
	 *  worktree fields (contrast with the existing-session worktree-ness checks
	 *  elsewhere, which read worktreeId/worktreeBranch directly). */
	worktreeIntent: ExecutionMode;
	/** Compose-time device pick for a NEW session — `null` = this device.
	 *  Composes freely with worktreeIntent 'worktree' (ruling D7): the worktree
	 *  request travels to the picked install, which materializes the checkout on
	 *  its own disk via the durable git-ops queue. Cleared as soon as the query
	 *  is sent: the session row itself then carries the ownership. */
	deviceIntent: DeviceIntent | null;
	/** This view composed this conversation, rather than opening existing history.
	 *  Ephemeral: navigation/reload must check a mirror's opening checkpoint. */
	createdFromComposer?: boolean;
	worktreeBranch: string;
	worktreeBaseBranch: string;
	worktreeCreateNewBranch: boolean;
	/** The staged `worktreeBranch` exists but its checkout is only created by the first send. */
	worktreeCheckoutPending: boolean;
	worktreeId: string | null;
	worktreeMode: 'new' | 'existing';
	selectedWorktreeBranch: string | null;
	isCreatingWorktree: boolean;
	worktreeError: string | null;
	worktreeDeleted: boolean;
	sessionLocked: boolean;
	sessionLockedBy: string | undefined;
	/** User prompt text waiting to be restored into the composer so the user
	 *  can edit or resend it. Set when a stopped turn's orphan message is
	 *  discarded (`user_message_discarded`) and when a rewind removes the
	 *  target user message. ChatInput refills an EMPTY editor and clears this,
	 *  so it fires exactly once and never clobbers typed text. */
	pendingRestorePrompt: string | null;
	pendingRestoreUploadPaths?: string[];
	pendingRestoreUploadReferences?: import('$lib/api/rewind').UploadReference[];
	/** True from the moment init() adopts a persisted sessionId until that
	 *  session's SSE history reaches its first caught_up boundary.
	 *  During this window the UI looks like "New Chat" (messages=[]) while
	 *  sessionId silently points at the restored session — sends would land in
	 *  the old session invisibly. ChatView suppresses the empty-state hero and
	 *  sendMessage waits for this to clear. Cleared by the feed's caught_up fold,
	 *  switchSession/newChat navigation, or reconnect exhaustion. */
	isRestoringSession: boolean;
	/** True while an explicit openChat() navigation's history fetch is in flight
	 *  (the sibling of isRestoringSession for user-driven session switches rather
	 *  than the boot-restore path). During this window sessionId already points at
	 *  the target session while messages is still [] — the transient empty state
	 *  that must NOT be mistaken for a cleared/new conversation. ChatView treats
	 *  it like the restore window (renders the message column, suppresses the
	 *  empty hero) so the cleared-session hint can't flash before history loads.
	 *  Unlike isRestoringSession, sendMessage does NOT wait on this flag —
	 *  openChat resets it independently and sends are gated elsewhere. Cleared by
	 *  the matching feed's caught_up fold and by newChat navigation. */
	isLoadingSession: boolean;
	/** Degraded hydration state (finding S1): the session's SSE feed has been
	 *  open for longer than the pre-first-frame budget without delivering a
	 *  single event. `isLoadingSession` stays TRUE throughout — this only says
	 *  the wait is abnormal, so the surface can show "still loading" rather than
	 *  either a bare spinner or, worse, an empty transcript read as "cleared".
	 *  Written only by feed-controller; cleared when hydration completes.
	 *  Optional for the same reason as `optimisticStreaming` above. */
	isHydrationSlow?: boolean;
	/** The feed released hydration (its ceiling, or a failed history request
	 *  past the first-frame budget) without the server confirming any history
	 *  (#913). Loading has ended, so sends no longer wait, but the chat is NOT
	 *  known to be empty: 'timeout' when nothing came back in time, 'error' when
	 *  the request failed. While the chat shows none of its own rows the surface
	 *  stays `loading` and offers Retry, never the cleared chat. Written only by
	 *  feed-controller; cleared by any hydration that confirms history, a
	 *  restart and a session switch. */
	historyStall?: 'timeout' | 'error' | null;
}

/** Minimal shape persisted to the backend.
 *
 *  `mode` is a SNAPSHOT, not the authority. The row still decides a session's
 *  lane (switchSession reads it, and `reconcileSessionMode` re-reads it once
 *  the session list lands). It is carried here anyway because the boot restore
 *  adopts a sessionId long before any row is available, and the only other
 *  value on hand at that moment is `appMode` — which lives in device-wide
 *  localStorage and may have been moved by a different tab, repainting a
 *  restored code session as chat (and vice versa). Restoring the snapshot
 *  makes that first frame right; the reconcile makes it authoritative. */
export interface PersistedSession {
	sessionId: string | null;
	mode?: SessionMode;
	title: string;
	profile: string;
	project: string;
	projectV2Id?: string | null;
	modelOverride: string | null;
	permissionModeOverride: string | null;
	effortLevelOverride: string | null;
	/** The saved effort `effortLevelOverride` was shown against (#1609). */
	effortPin?: string | null;
	fastMode?: boolean;
	ultrafastMode?: boolean;
	/** Which of profile / access / Fast this snapshot holds as real values.
	 *  Absent on snapshots written before #418, which are not trusted for them. */
	bindingHydrated?: ComposerBindingFlags;
	bindingPicks?: ComposerBindingFlags;
	workspaceProjectIds?: string[];
	contextWindowChoice?: ContextWindowChoice;
	worktreeIntent?: ExecutionMode;
	worktreeId?: string | null;
	worktreeBranch?: string;
	/** `worktreeBranch` has no checkout yet (see ActiveSessionState). Without
	 *  them a reload mid-opening treats the branch as an existing checkout. */
	worktreeCreateNewBranch?: boolean;
	worktreeCheckoutPending?: boolean;
	worktreeBaseBranch?: string;
	selectedWorktreeBranch?: string | null;
	worktreeMode?: 'new' | 'existing';
	worktreeDeleted?: boolean;
}

// ─── Module-Level Helpers ────────────────────────────────────────────────────

function getAuthToken(): string | null {
	const cookies = document.cookie.split(';');
	for (const cookie of cookies) {
		const [name, value] = cookie.trim().split('=');
		if (name === 'session') return value;
	}
	return null;
}

// ─── Default state ───────────────────────────────────────────────────────────

function defaultState(): ActiveSessionState {
	return {
		sessionId: null,
		// A fresh surface starts without a project (owner decision 2026-11-13);
		// picking one makes it a project session. switchSession overwrites this
		// from the row, and a restored compose from its snapshot.
		mode: 'chat',
		title: 'New Chat',
		messages: [],
		isStreaming: false,
		optimisticStreaming: false,
		liveTurnId: null,
		stopRequestedTurnId: null,
		stopTimedOutTurnId: null,
		turnParked: false,
		liveModel: null,
		liveRequestedModel: null,
		liveProvider: null,
		liveRerouted: null,
		liveRerouteReason: null,
		liveCompaction: null,
		wsConnected: false,
		wsReconnectRequired: false,
		wsManualReconnect: 'idle',
		error: null,
		forkOfferSessionId: null,
		errorBannerHeld: null,
		profile: getPersistedProfile(),
		sessionProfileId: null,
		currentQueryProfileId: null,
		project: '',
		projectV2Id: null,
		totalTokensIn: 0,
		totalTokensOut: 0,
		totalCacheCreationTokens: 0,
		totalCacheReadTokens: 0,
		contextUsed: null,
		contextMax: 200_000,
		liveContextUsage: null,
		// A new chat opens on the last binding the user picked (agents no
		// longer supply one); an existing session overwrites these from its
		// own row when it loads.
		modelOverride: getPersistedModel(),
		permissionModeOverride: getPersistedPermissionMode(),
		effortLevelOverride: getPersistedEffort(),
		fastMode: getPersistedFastMode(),
		ultrafastMode: getPersistedUltrafastMode(),
		ultrafastRefusedBy: null,
		bindingUnhydrated: {},
		bindingPicks: {},
		workspaceProjectIds: [],
		contextWindowChoice: getPersistedContextWindowChoice(),
		pendingPermissions: [],
		deferredPermissions: [],
		pendingQuestions: [],
		queuedMessages: [],
		queueStale: false,
		pendingPeerMessages: [],
		activeTasks: [],
		draft: '',
		scrollTop: 0,
		streamStartTime: null,
		worktreeIntent: 'local',
		deviceIntent: getPersistedDeviceIntent(),
		worktreeBranch: '',
		worktreeBaseBranch: '',
		worktreeCreateNewBranch: false,
		worktreeCheckoutPending: false,
		worktreeId: null,
		worktreeMode: 'new',
		selectedWorktreeBranch: null,
		isCreatingWorktree: false,
		worktreeError: null,
		worktreeDeleted: false,
		sessionLocked: false,
		sessionLockedBy: undefined,
		pendingRestorePrompt: null,
		isRestoringSession: false,
		isLoadingSession: false,
		historyStall: null,
		isHydrationSlow: false,
	};
}

// ─── State ───────────────────────────────────────────────────────────────────

// The page's first state opens the restore window when this load will reopen a
// chat (a reload or a link), so the first frame shows that chat loading instead
// of the new-chat screen. Only here: destroy()'s reset must not reopen it.
let _state: ActiveSessionState = { ...defaultState(), isRestoringSession: tabWillRestoreChat() };

// ─── Subscribe shim (centralized via store-utils) ───────────────────────────

const { subscribe: _subscribe, notifySubscribers: _notifySubscribers, createDerived } =
	createSubscribers<ActiveSessionState>(
		() => _state,
		(v) => { _state = v; }
	);

/**
 * What the page has learned about who runs the open chat, counted in order
 * (#1659): every row that names the owner, every change of owner or chat. A
 * `/live` answer asked for before a newer count must not overwrite it.
 */
let ownerObservations = 0;

/**
 * The accepted rule, held for every writer (#1659): a chat another worker runs
 * holds its shared project alone. Its legacy id names a folder on that worker;
 * here it can name an unrelated project. A bound remote chat created from this
 * composer (the "Runs on" pick keeps the local project it was created from)
 * and any other path that leaves a local id beside the shared one end here.
 * A legacy chat with no shared id keeps its id (nothing else names it).
 */
function holdSharedProjectForRemote(s: ActiveSessionState): ActiveSessionState {
	return s.sessionId && s.isRemote === true && s.mode !== 'chat' && s.project && s.projectV2Id
		? { ...s, project: '' }
		: s;
}

function _update(fn: (s: ActiveSessionState) => ActiveSessionState) {
	const prev = untrack(() => _state);
	let next = fn(prev);
	if (next !== _state) {
		next = holdSharedProjectForRemote(next);
		if (next.sessionId !== prev.sessionId || next.isRemote !== prev.isRemote) ownerObservations++;
	}
	if (next === _state) {
		// Diagnostic: detect skipped streaming→ended transitions
		if (prev.isStreaming && !next.isStreaming) {
			console.error(`[_update] IDENTITY SKIP on streaming→false transition! This should not happen.`);
		}
		return; // Identity check — skip notification when nothing changed
	}
	// Diagnostic: log streaming transitions
	if (prev.isStreaming !== next.isStreaming) {
		console.warn(`[_update] isStreaming ${prev.isStreaming} → ${next.isStreaming}, msgs: ${prev.messages.length} → ${next.messages.length}, msgsChanged: ${prev.messages !== next.messages}`);
	}
	_state = next;
	_notifySubscribers();
}

// ─── Module-level scalars (replace per-tab Maps) ─────────────────────────────

let stopTimeout: ReturnType<typeof setTimeout> | null = null;
let persistTimer: ReturnType<typeof setTimeout> | null = null;

// ─── Feed reconcile watchdog ─────────────────────────────────────────────────
// Self-heal for a stalled transcript. The feed-controller's SSE feed is normally
// (re)started from onConnected, the session-switcher, and the WS start /
// session_created handlers. If none of those fire while a session stays open
// (e.g. the feed got stopped and nothing re-armed it while the WS stayed up),
// the transcript goes permanently stale until the user sends a message. This
// interval notices "a session is open but its feed is not feeding" and restarts
// the feed — the same from_seq=0 replay + `caught_up` batch fold a WS `start`
// event uses, which repaints the full snapshot correctly.
const FEED_RECONCILE_INTERVAL_MS = 10_000;
let feedReconcileTimer: ReturnType<typeof setInterval> | null = null;

/**
 * Feed-reconcile decision (pure, exported for unit tests): the feed must be
 * (re)started only when a session is open AND its feed is not currently feeding.
 * Returns false for a null/empty sessionId (New Chat / cleared — never start a
 * feed here) and for a session already being fed (healthy — nothing to do).
 */
export function shouldStartFeedReconcile(
	sessionId: string | null,
	isFeeding: (id: string) => boolean
): boolean {
	if (!sessionId) return false;
	return !isFeeding(sessionId);
}

function reconcileFeed(): void {
	const sessionId = _state.sessionId;
	if (!shouldStartFeedReconcile(sessionId, (id) => feedController.isFeeding(id))) return;
	console.warn(
		`[ActiveSession] feed-reconcile: session ${sessionId} is open but its feed ` +
		`is not feeding — restarting the SSE feed`
	);
	feedController.start(sessionId as string);
}

function startFeedReconcile(): void {
	if (feedReconcileTimer !== null) return; // idempotent — never two intervals
	if (typeof setInterval === 'undefined') return;
	feedReconcileTimer = setInterval(reconcileFeed, FEED_RECONCILE_INTERVAL_MS);
}

function stopFeedReconcile(): void {
	if (feedReconcileTimer !== null) {
		clearInterval(feedReconcileTimer);
		feedReconcileTimer = null;
	}
}

// Shared mutable state — passed by reference to ws-message-handlers and session-switcher.
const internal: InternalMutableState = {
	pendingTools: new Set(),
	awaitingNewSession: false,
	pendingRequestId: null,
	stopRequestedBeforeSession: false,
	worktreeCreationGeneration: 0,
	worktreeCreateAbort: null,
};

// ─── WebSocket Connection (extracted module) ─────────────────────────────────

const wsConn: WsConnection = createWsConnection({
	getAuthToken,
	getDeviceId: getOrCreateDeviceId,
	onMessage: (data) => {
		if (acceptUserEvent(data, 'chat')) handleMessage(data);
	},
	onConnected: () => {
		_update(s => ({ ...s, wsConnected: true, wsReconnectRequired: false, wsManualReconnect: 'idle', error: null }));

		// A WS (re)connect means the backend is reachable again — heal a boot-time
		// model-registry hydration failure (page booted during a restart window).
		void ensureModelRegistryHydrated();

		// Keep the feed-reconcile watchdog alive whenever we're connected. Idempotent:
		// re-arms after a destroy()/init() cycle (disconnect() clears it) without ever
		// creating a second interval.
		startFeedReconcile();

		if (_state.sessionId) {
			const sessionId = _state.sessionId;
			// The reconnect's queue snapshot is owed like a switch-in's (#524).
			if (wsConn.send({ type: 'watch_session', session_id: sessionId })) queueHydration.watching(sessionId);

			// Re-sync pending permission / AskUserQuestion modals for the ACTIVE
			// session on every (re)connect. While the WS was down, the running
			// session may have emitted a permission_request or user_question that
			// we never received — pendingPermissions/pendingQuestions are written
			// ONLY by WS handlers, so the modal would stay hidden until the user
			// switched sessions and back (switchSession re-requests them). Asking
			// the server to replay the pending queues here makes the modal pop up
			// immediately on reconnect, no session switch required.
			//
			// These are idempotent: the pending_permissions/pending_questions
			// handlers REPLACE (not append to) the active queues, keyed by
			// request_id, so re-requesting never double-shows an already-visible
			// modal. We request unconditionally (not just when streaming) because
			// a session paused awaiting a permission/question reports
			// isStreaming=false.
			wsConn.send({ type: 'get_pending_permissions' });
			// An answer sent on the old socket may be lost: show what is still open (#891).
			clearSentQuestions();
			wsConn.send({ type: 'get_pending_questions' });

			// The feed controller owns the transcript + streaming state (fed from
			// the SSE event log). Start it here ONLY when nothing is feeding this
			// session yet — the boot-restore path (first connect after a reload)
			// adopts the persisted sessionId without starting the feed, so this is
			// where it comes alive. Permissions and questions still flow over the
			// legacy WS above.
			//
			// Do NOT restart unconditionally on WS re-connect: the SSE feed owns its
			// own reconnect/backoff and replays from from_seq=lastSeq (see
			// sse-feed.ts), so a WS drop does not mean the feed lost events. An
			// unconditional restart tore down a healthy feed (stop + reducer reset +
			// full re-backfill), causing a visible transcript repaint ~1s after every
			// session open (#637). Mirror the isFeeding guard used at the session_created
			// / start call sites in ws-message-handlers.ts.
			if (!feedController.isFeeding(sessionId)) {
				feedController.start(sessionId);
			} else {
				// Already feeding — but a WS reconnect means the network just
				// hiccuped, and the SSE stream may have died the same death WITHOUT
				// erroring: a half-open socket parks reader.read() forever, and
				// isFeeding() only says a feed OBJECT exists, not that its stream is
				// alive. Left alone, the transcript freezes while work continues
				// server-side. revive() aborts the reader and resumes at
				// from_seq=lastSeq — no reducer reset, no repaint (unlike the
				// unconditional restart removed in #640), gap- and duplicate-free.
				feedController.revive(sessionId);
				// The task registry may have moved on while the socket was down;
				// the strip follows its running list (#320).
				void switcher.refreshRunningTasks(sessionId);
			}
			// The feed clears isRestoringSession only when its first caught_up
			// atomically publishes the complete transcript. A connected socket alone
			// does not mean session history is loaded.
		}
	},
	onDisconnected: (code, _reason, wasClean) => {
		// An intentional disconnect ends any manual attempt with it.
		_update(s => ({ ...s, wsConnected: false, ...(wasClean ? { wsManualReconnect: 'idle' as const } : {}) }));

		// The feed controller owns reconnect (SSE backoff + visibility/online
		// revive), so a WS drop needs no polling revival here.

		if (stopTimeout) { clearTimeout(stopTimeout); stopTimeout = null; }

		if (code === 4001) {
			// This close code stops automatic retries. Keep the current session and
			// draft available for the existing manual Reconnect action if worker
			// authentication is still valid (or cannot currently be checked).
			_update(s => ({ ...s, wsReconnectRequired: true, isRestoringSession: false }));
			void recheckAuthOn401();
		}
	},
	isStreaming: () => {
		return _state.isStreaming;
	},
	hasPendingTools: () => internal.pendingTools.size > 0,
	onManualReconnectFailed: () => {
		_update(s => ({ ...s, wsManualReconnect: 'failed' }));
	},
	onMaxReconnectAttempts: () => {
		// No connection means the restore fetch will never happen — release any
		// pending sendMessage waiters so they fail fast instead of timing out.
		// Automatic retries have stopped: say so instead of "still retrying".
		_update(s => ({ ...s, error: 'Connection lost. Please refresh the page.', wsReconnectRequired: true, isRestoringSession: false }));
	},
	// The SSE feed self-revives on visibilitychange/online (see sse-feed.ts), so
	// no visibility-driven polling is wired here.
});

// ─── Session Switcher (extracted module) ─────────────────────────────────────

const switcher = createSessionSwitcher({
	update: _update,
	getState: () => _state,
	ownerObservation: () => ownerObservations,
	wsSend: (data) => wsConn.send(data),
	internal,
	sessionEphemeralCache,
	onPersistTimerChanged: (timer) => { persistTimer = timer; },
});

const persistSession = switcher.persistSession;

queueHydration.attach({
	update: _update,
	getState: () => _state,
	wsSend: (data) => wsConn.send(data),
	wsIsConnected: () => wsConn.isConnected(),
});

// ─── WebSocket helpers (delegated to wsConn) ─────────────────────────────────

function disconnect() {
	feedController.stop();
	queueHydration.cancel();
	// Torn down here (the destroy path) so no interval outlives the store. It is
	// re-armed by onConnected on the next init()/connect.
	stopFeedReconcile();

	internal.pendingTools.clear();
	internal.awaitingNewSession = false;

	if (stopTimeout) { clearTimeout(stopTimeout); stopTimeout = null; }

	wsConn.disconnect();
	_update(s => ({ ...s, wsConnected: false, wsManualReconnect: 'idle' }));
}

// ─── WebSocket Message Handler (extracted to session/ws-message-handlers.ts) ─

export function handleGlobalUserEvent(data: Record<string, unknown>) {
 if (acceptUserEvent(data, 'global')) handleMessage(data);
}

const { handleMessage } = createMessageHandlers({
	update: _update,
	getState: () => _state,
	wsSend: (data) => wsConn.send(data),
	streamingSessions,
	compactingSessions,
	backgroundPermissions,
	gitRefreshStatus: () => git.refreshStatus(),
	gitRefreshDiffStats: () => git.refreshDiffStats(),
	gitRefreshPrState: () => { git.refreshPrState(true).catch(() => {}); },
	gitGetProjectId: () => git.current.projectId,
	gitGetLoading: () => git.current.loading,
	appLoadSessions: () => appData.loadSessions(),
	appLoadApiUserSessions: () => appData.loadApiUserSessions(),
	mergeSessionPatch: (sessionId, patch) => appData.mergeSessionPatch(sessionId, patch),
	internal,
	onNewChat: () => activeSession.newChat(),
	onPersistSession: () => persistSession(),
	onNotifySessionComplete: () => {},
	onNotifyWaitingForResponse: () => {},
	wsIsConnected: () => wsConn.isConnected(),
	clearStopTimeout: () => { if (stopTimeout) { clearTimeout(stopTimeout); stopTimeout = null; } },
});

// ─── Sub-module instances ────────────────────────────────────────────────────

const sessionInitModule = createSessionInit({
	update: _update,
	getState: () => _state,
	notifySubscribers: _notifySubscribers,
	defaultState,
	setState: (s) => { _state = s; },
	internal,
	wsConn,
	switcher,
	appData,
	disconnect,
	persistSession,
	persistTimer: {
		get: () => persistTimer,
		clear: () => { if (persistTimer) { clearTimeout(persistTimer); persistTimer = null; } },
	},
});

const permissionHandler = createPermissionHandler({
	wsSend: (data) => wsConn.send(data),
});

const draftManager = createDraftManager({
	update: _update,
	getState: () => _state,
	wsSend: (data) => wsConn.send(data),
	wsIsConnected: () => wsConn.isConnected(),
	feedRestart: (id) => feedController.restart(id),
	feedRevive: (id) => {
		feedController.revive(id);
		// Resuming at the cursor brings no snapshot; re-read the registry's
		// running list for the strip, as a reconnect does (#320).
		void switcher.refreshRunningTasks(id);
	},
});

// Message sender needs a reference to activeSession for recursive calls
// (sendMessage → createWorktree → sendMessage). We use a lazy getter.
const messageSender = createMessageSender({
	update: _update,
	getState: () => _state,
	internal,
	wsConn: {
		isConnected: () => wsConn.isConnected(),
		connect: () => wsConn.connect(),
		send: (data) => wsConn.send(data),
		resetReconnectAttempts: () => wsConn.resetReconnectAttempts(),
	},
	sessionEphemeralCache,
	appData,
	persistSession,
	stopTimeout: {
		get: () => stopTimeout,
		set: (t) => { stopTimeout = t; },
	},
	getActiveSession: () => activeSession,
});

// V2 Phase 1: inject the private writer into the feed-controller singleton so it
// can fold SSE-fed reducer state into activeSession as the single writer for
// v2_stream sessions.
feedController.attach({
	update: _update,
	getState: () => _state,
	onSessionActivity: handleMessage,
	// Durable interaction.requested events are recovery hints. Let the existing
	// authoritative WS relay decide whether the row is still pending; this avoids
	// resurrecting answered/expired requests while recovering a live card.
	requestPendingQuestions: () => { wsConn.send({ type: 'get_pending_questions' }); },
	requestPendingPermissions: () => { wsConn.send({ type: 'get_pending_permissions' }); },
	// #606 item 4: let the SSE feed clear a permission/question card by request_id
	// when it tails a durable interaction.answered / interaction.expired event
	// (routed through the same injection the feed already uses for update/getState,
	// avoiding a circular import). Lazy ref: activeSession is defined just below and
	// this only runs at feed-event time.
	resolveInteractionByRequestId: (requestId: string) => activeSession.resolveInteractionByRequestId(requestId),
	// #1908: a remembered or opened session the server no longer serves (404/403)
	// leaves to the empty state instead of retrying forever; newChat also forgets
	// it as the session to restore on the next load.
	onSessionUnavailable: (sessionId: string, status: number) => {
		if (_state.sessionId !== sessionId) return;
		activeSession.newChat();
		// Say why the chat did not open, instead of a silent New Chat.
		markChatUnavailable(sessionId, status);
	},
});

// ─── Exported Store ──────────────────────────────────────────────────────────

/** Remember the staged branch until a session is created on it (one-time, #1528). */
function rememberBranchIntent() {
	composerPreferences.rememberCheckout({projectId:_state.project, projectV2Id:_state.projectV2Id}, _state.worktreeBranch ? {
		kind:'branch', projectId:_state.project, projectV2Id:_state.projectV2Id,
		branch:_state.worktreeBranch, baseBranch:_state.worktreeBaseBranch,
		createNew:_state.worktreeCreateNewBranch,
		...(_state.worktreeCheckoutPending ? {checkoutPending:true} : {}),
	} : null);
}

/** The owner's fast-mode pick for `model`; a never-picked model keeps `current`. Off where unsupported. */
function fastModeForModel(model: string | null, current: boolean): boolean {
	if (!isFastModeCapable(model || getDefaultModel())) return false;
	return composerPreferences.fastForModel(model) ?? current;
}

/** Whether Fast on `model` runs as Ultrafast: the owner's pick for the model,
 *  else `current`. Off when Fast is off or the model has no Ultrafast, so a
 *  switch to such a model falls back to Fast (or Standard where Fast is off). */
function ultrafastForModel(model: string | null, fast: boolean, current: boolean | undefined): boolean {
	if (!fast || !isUltrafastCapable(model || getDefaultModel())) return false;
	const picked = composerPreferences.speedForModel(model);
	return picked != null ? picked === 'ultrafast' : !!current;
}

/** The chat's speed tier from its Fast switch and Ultrafast refinement. */
export { composerSpeed };

let permissionSelectionGeneration = 0;
const runSettingGenerations = { effort: 0, fast: 0, context_window: 0 };
const runSettingQueues = new Map<string, Promise<unknown>>();

type RunSettingField = 'effort' | 'fast' | 'speed' | 'context_window';
/** Which worker runs the open chat, as far as speed answers go: this one, or
 *  a remote by name. A handoff changes it. */
export function speedOwnerKey(state: Pick<ActiveSessionState, 'isRemote' | 'ownerDeviceName'>): string {
	return state.isRemote ? `remote:${state.ownerDeviceName ?? ''}` : 'local';
}

/** The worker running the chat now is the one that ran an Ultrafast pick as Fast. */
export function ultrafastRefusedHere(state: Pick<ActiveSessionState, 'isRemote' | 'ownerDeviceName' | 'ultrafastRefusedBy'>): boolean {
	return state.ultrafastRefusedBy != null && state.ultrafastRefusedBy === speedOwnerKey(state);
}

type RunSettingsAnswer = { effort: string | null; fast: boolean; speed?: ComposerSpeed; context_window: number; fast_applies_turn?: string | null };

async function setLiveRunSetting(field: RunSettingField, value: string | null | boolean | number, remember = true) {
	// Fast and Speed are one setting: the newest pick of either wins.
	const generationKey = field === 'speed' ? 'fast' : field;
	const speedField = field === 'fast' || field === 'speed';
	const generation = ++runSettingGenerations[generationKey];
	const ownerEpoch = sessionOwnerEpoch();
	const sessionId = _state.sessionId;
	const selectedModel = _state.modelOverride || getDefaultModel();
	// A speed picked with an unsent model switch is checked against that model
	// and travels with its send, as the model does; the running binding may not
	// offer it.
	const row = speedField && sessionId && _state.modelOverride ? appData.current.sessions.find(s => s.id === sessionId) : undefined;
	const staged = !!row && sessionModelBinding(row) !== _state.modelOverride;
	const stateKey = field === 'effort' ? 'effortLevelOverride' : speedField ? 'fastMode' : 'contextWindowChoice';
	let selected = field === 'speed' ? value !== 'standard' : value;
	// The answered Ultrafast refinement; undefined keeps the chat's own (a
	// Fast toggle keeps the tier, as the worker does).
	let ultrafast: boolean | undefined = field === 'speed' ? value === 'ultrafast' : undefined;
	let savedWindow: number | null = null;
	let fastAppliesTurn: string | null = null;
	let ultrafastRefusedBy: string | null = null;
	// The worker the pick was sent to, should the chat move while it is answered.
	const speedOwner = speedOwnerKey(_state);
	if (sessionId && !staged) {
		// Serialize picks for the same owner/session so a slow earlier request
		// cannot overwrite a newer pick at the running worker.
		const queueKey = `${ownerEpoch}:${sessionId}`;
		const previous = runSettingQueues.get(queueKey);
		const apply = () => {
			if (sessionOwnerEpoch() !== ownerEpoch) return null;
			return api.put<RunSettingsAnswer>(
				`/sessions/${sessionId}/run-settings`, { [field]: value }
			);
		};
		const pending = previous ? previous.catch(() => {}).then(apply) : Promise.resolve(apply());
		runSettingQueues.set(queueKey, pending);
		try {
			const saved = await pending;
			if (!saved || sessionOwnerEpoch() !== ownerEpoch) return;
			selected = field === 'context_window' ? contextChoiceFromWindow(saved.context_window, selectedModel)
				: speedField ? saved.fast : saved[field as 'effort'];
			if (speedField && saved.speed) ultrafast = saved.speed === 'ultrafast';
			else if (field === 'speed') {
				ultrafast = false; // an older owner runs it as Fast
				if (value === 'ultrafast') ultrafastRefusedBy = speedOwner;
			}
			fastAppliesTurn = saved.fast_applies_turn ?? null;
			if (field === 'context_window' && selected) {
				savedWindow = saved.context_window;
				// Navigation reads the sidebar row before its /live refresh. Keep
				// an acknowledged pick there too, including across in-flight loads.
				appData.mergeSessionPatch(sessionId, { context_window: saved.context_window });
			}
			// The effort now saved, even if a newer pick or a model switch keeps
			// it off screen: the base the next send states (#1609).
			const effortPin = field === 'effort' ? (saved.effort ?? null) : undefined;
			if (effortPin !== undefined && _state.sessionId === sessionId) _update(s => ({ ...s, effortPin }));
			const cached = sessionEphemeralCache.restore(sessionId);
			if (cached) sessionEphemeralCache.save(sessionId, {
				...cached, [stateKey]: selected,
				...(effortPin !== undefined ? { effortPin } : {}),
				...(speedField ? { bindingHydrated: { ...cached.bindingHydrated, fast: true },
					ultrafastMode: !!selected && (ultrafast ?? !!cached.ultrafastMode) } : {}),
			});
		} catch (error) {
			if (sessionOwnerEpoch() === ownerEpoch && generation === runSettingGenerations[generationKey]) {
				notify.error(`Could not change ${field === 'effort' ? 'effort' : field === 'fast' ? 'Fast mode' : field === 'speed' ? 'speed' : 'context window'}: ${getErrorMessage(error)}`,
					{ session_id: sessionId, persist: false });
			}
			return;
		} finally {
			if (runSettingQueues.get(queueKey) === pending) runSettingQueues.delete(queueKey);
		}
	}
	if (generation !== runSettingGenerations[generationKey] || sessionOwnerEpoch() !== ownerEpoch) return;
	const ultrafastNow = !!selected && (ultrafast ?? !!_state.ultrafastMode);
	if (field === 'context_window') {
		selected = sessionId ? selected : contextChoiceFromWindow(value as number, selectedModel);
		setPersistedRunBinding('contextWindowChoice', selected as ContextWindowChoice);
	} else {
		if (field === 'effort' && remember) composerPreferences.rememberEffort(selectedModel, selected as string | null);
		// Only a model that offers fast mode keeps a pick; switching to one that
		// does not turns it off without forgetting the owner's choice.
		if (speedField && remember && isFastModeCapable(selectedModel)) {
			if (isUltrafastCapable(selectedModel)) composerPreferences.rememberSpeed(selectedModel, composerSpeed({ fastMode: !!selected, ultrafastMode: ultrafastNow }));
			else composerPreferences.rememberFast(selectedModel, !!selected);
		}
		setPersistedRunBinding(field === 'effort' ? 'effort' : 'fastMode',
			field === 'effort' ? selected as string | null : selected ? '1' : '');
	}
	if (_state.sessionId !== sessionId || (field !== 'context_window' && (_state.modelOverride || getDefaultModel()) !== selectedModel)) return;
	_update(s => ({
		...s, [stateKey]: selected,
		// An acknowledged (or new-compose) Fast pick is a real value (#418).
		...(speedField ? { ...(staged ? markBindingPicked(s, 'fast') : markBindingHydrated(s, 'fast')), ultrafastMode: ultrafastNow } : {}),
		...(ultrafastRefusedBy != null ? { ultrafastRefusedBy } : {}),
		// A context-window answer says nothing about Fast.
		...(field !== 'context_window' ? { fastAppliesTurnId: fastAppliesTurn } : {}),
		...(field === 'context_window' && sessionId && savedWindow != null ? { contextWindowPin: savedWindow } : {})
	}));
	persistSession();
}

/** A send or restore owns the composer; defaults must not touch it. */
function composerBusy() {
	return _state.isStreaming || _state.optimisticStreaming || _state.isCreatingWorktree || _state.isRestoringSession || internal.awaitingNewSession;
}

/** A project identity the catalog proved replaced: `from` (null = none yet) became `to` (#1078). */
type IdentitySwap = {projectId:string; from:string | null; to:string};
/** Proven swaps a worktree create in flight kept from the compose, by the create generation that owns it. */
let _swapsAfterCreate: (IdentitySwap & {gen:number})[] = [];
function onSwappedIdentity(swap: IdentitySwap) {
	return _state.project === swap.projectId && (_state.projectV2Id || null) === swap.from;
}
/** Move an idle New Chat off a proven-retired identity. An open chat keeps the identity it was bound under. */
function followIdentitySwap(swap: IdentitySwap) {
	if (_state.sessionId || composerBusy() || !onSwappedIdentity(swap)) return;
	_update(s => ({...s, projectV2Id:swap.to}));
	persistSession();
}
/** The create of generation `gen` settled: a compose it left unbound follows the swaps held for it.
 *  Swaps held for a newer create wait for that one. */
function settleSwapsAfterCreate(gen: number) {
	const swaps = _swapsAfterCreate.filter(s => s.gen === gen);
	_swapsAfterCreate = _swapsAfterCreate.filter(s => s.gen !== gen);
	for (const swap of swaps) followIdentitySwap(swap);
}
/** Run a worktree create; once it settles, apply the swaps held for its compose. */
function withHeldSwaps<T>(create: () => Promise<T>): Promise<T> {
	const gen = internal.worktreeCreationGeneration;
	return create().finally(() => settleSwapsAfterCreate(gen));
}

type CheckoutSnapshot = Pick<ActiveSessionState, 'mode' | 'project' | 'projectV2Id' | 'worktreeIntent' | 'worktreeId' | 'selectedWorktreeBranch' | 'worktreeBranch' | 'worktreeMode'>;
/** The checkout the composer defaults set while the project catalog was still loading. */
let _checkoutBeforeCatalog: CheckoutSnapshot | null = null;
function checkoutSnapshot(): CheckoutSnapshot {
	const { mode, project, projectV2Id, worktreeIntent, worktreeId, selectedWorktreeBranch, worktreeBranch, worktreeMode } = _state;
	return { mode, project, projectV2Id, worktreeIntent, worktreeId, selectedWorktreeBranch, worktreeBranch, worktreeMode };
}
function sameCheckout(a: CheckoutSnapshot, b: CheckoutSnapshot) {
	return (Object.keys(a) as (keyof CheckoutSnapshot)[]).every(key => a[key] === b[key]);
}

/**
 * A kept New Chat draft came back in a project before this worker's answered
 * catalog judged it: 'unjudged' until the catalog or its first send runs the
 * reconciliation. Until then a local ID gone here would go out as is ("Project
 * not found") for up to a live-sync tick. Once that found the project gone the
 * draft itself needs a pick (newChatDraftNeedsPick), kept with it in the tab.
 * A place picked by hand clears both.
 */
let _keptPlace: 'unjudged' | null = null;
// A reload's typed draft saved in a project: its send and upload wait for init
// to put that place back, or they would go out with none (keptDraftRestore).
let _bootKeptRestore: { generation: number; restored: Promise<void> } | null = null;
function noteKeptPlace(kept: boolean) {
	_keptPlace = kept && !_state.sessionId && !!(_state.project || _state.projectV2Id) ? 'unjudged' : null;
	// No New Chat draft came back: a refusal left behind has nothing to hold.
	if (!kept && !hasComposerDraft(readDraft(null) ?? '')) markNewChatDraftNeedsPick(false);
}

/**
 * The catalog lists the draft's local ID under another shared ID, and not under
 * its own: the ID was freed and re-added for another project. A swap the
 * catalog proved has already moved the draft along (linkDiscoveredProjects).
 */
function localIdReused(): boolean {
	const { project, projectV2Id } = _state;
	if (!project || !projectV2Id) return false;
	const rows = appData.current.clusterProjects.filter(p => p.local_project_id === project);
	return rows.length > 0 && !rows.some(p => p.project_v2_id === projectV2Id);
}

/** The project and checkout fields a compose's own project and its remembered per-project picks resolve to. */
function composerCheckoutDefaults(code: boolean, selectedProject: {projectId:string; projectV2Id:string | null}, resolvedProject?: {project:string; projectV2Id:string | null}) {
	const picks = composerPreferences.worktreeForProject(selectedProject);
	const project = resolvedProject ?? resolveComposerProject(selectedProject, appData.current.projects, appData.current.clusterProjects);
	const intent = code ? getPersistedWorktreeIntent(project.project, project.projectV2Id) : 'local';
	// A branch choice spoken for by a create still in flight belongs to that
	// session, not to this new compose.
	const checkout = intent === 'worktree' && picks.checkout && !composerPreferences.checkoutClaimed
		&& (picks.checkout.projectV2Id ? picks.checkout.projectV2Id === project.projectV2Id : picks.checkout.projectId === project.project)
		? picks.checkout : null;
	// A legacy worktree ID belongs to its original checkout. Never transplant
	// it into a different runner's clone, even when both share a Git origin.
	const existing = checkout?.kind === 'existing' ? checkout : null;
	// Staging a branch protects this composer from later defaults. Wait for
	// its project to resolve first, or that guard also blocks a late catalog
	// from mapping a shared UUID to this worker's local clone.
	const projectResolved = !!project.project || (!!project.projectV2Id
		&& appData.current.clusterProjects.some(p => p.project_v2_id === project.projectV2Id
			&& p.local_project_id === null));
	const branch = checkout?.kind === 'branch' && projectResolved ? checkout : null;
	const localCheckout = existing && existing.projectId === project.project && !!project.project;
	return {
		...(code ? project : {project:'', projectV2Id:null}),
		worktreeIntent:intent,
		worktreeId:localCheckout ? existing!.worktreeId : null,
		selectedWorktreeBranch:existing?.branch ?? null,
		worktreeBranch:branch?.branch ?? '', worktreeBaseBranch:branch?.baseBranch ?? '',
		worktreeCreateNewBranch:branch?.createNew ?? false, worktreeCheckoutPending:branch?.checkoutPending ?? false, worktreeMode:existing ? 'existing' as const : 'new' as const,
		worktreeError:existing && !localCheckout ? 'The selected worktree belongs to another device. Select an available worktree to continue.' : null,
	};
}

/**
 * The Access pick for an unbound compose whose project was just added or
 * cleared. Clearing the project only normalizes retired values to Ask (#641:
 * Accept Edits is offered without a project too); adding one back restores
 * the remembered pick when the current value is only that normalization.
 */
function accessForCompose(mode: SessionMode, current: string | null): string | null {
	if (mode === 'chat') return noProjectPermission(current);
	const remembered = getPersistedPermissionMode();
	return remembered && current === noProjectPermission(remembered) ? remembered : current;
}

/**
 * A compose aimed at another worker whose local ID this worker's answered
 * catalog no longer lists keeps only its shared ID: the target may still have
 * the project, so the shared-only rule judges it. Aimed here, the local ID
 * stays and its absence clears the pick.
 */
function withoutStaleLocal(own: {project:string; projectV2Id:string | null}) {
	if (!own.project || !own.projectV2Id || !_state.deviceIntent?.id) return own;
	if (!appData.projectCatalogLoaded || appData.projectCatalogFailed) return own;
	return appData.current.projects.some(p => p.id === own.project) ? own : {project:'', projectV2Id:own.projectV2Id};
}

/**
 * The compose's own project as this worker resolves it. A compose holding only
 * a shared id gains its local copy once the catalog lists one; it is never
 * given a project it does not already hold.
 */
function composeProject(): {project:string; projectV2Id:string | null} {
	const own = withoutStaleLocal({project:_state.project, projectV2Id:_state.projectV2Id ?? null});
	if (own.project || !own.projectV2Id) return own;
	const resolved = resolveComposerProject({projectId:'', projectV2Id:own.projectV2Id}, appData.current.projects, appData.current.clusterProjects);
	return resolved.project ? resolved : own;
}

export const activeSession = {
	get current() { return _state; },

	subscribe: _subscribe,

	init: async (options?: { deepLinkSessionId?: string | null }) => {
		// Seen before the first await (the init call bumps the generation synchronously).
		const holdsKept = hasComposerDraft(readDraft(null) ?? '') && tabComposeHasProject();
		let restored = () => {};
		const loading = sessionInitModule.init(options);
		const hold = holdsKept ? { generation: getInitGeneration(), restored: new Promise<void>(resolve => { restored = resolve; }) } : null;
		_bootKeptRestore = hold;
		try {
			await loading;
			// A reload's typed draft keeps the place it was typed in (applyComposerDefaults);
			// a place picked by hand while boot loaded needs no check.
			noteKeptPlace(hasComposerDraft(readDraft(null) ?? '') && !hasBootProjectPick(getInitGeneration()));
			activeSession.applyComposerDefaults();
		} finally {
			if (_bootKeptRestore === hold) _bootKeptRestore = null;
			restored();
		}
	},
	destroy: sessionInitModule.destroy,
	resetForAccountChange() {
		bumpInitGeneration();
		setSkipRestore(false);
		sessionInitModule.destroy();
	},

	// ── Session Navigation (delegated to session-switcher) ─────────

	switchSession: (sessionId: string, projectId?: string | null, worktreeInfo?: import('./session/session-switcher').SessionWorktreeInfo | null, title?: string | null, projectV2Id?: string | null, options: { reopen?: boolean } = {}) => {
		clearUnavailableChat();
		setSkipRestore(false);
		// Explicit navigation wins over an async boot restore still reading the
		// persisted session. Its generation checks will now discard that stale load.
		// `reopen` opens the chat already on screen again (boot re-reading a
		// linked chat once its row has loaded): the user has not left it, so a
		// send still waiting on that chat must go out, not be called off (#1350).
		const leavingOpening = holdsDispatchedOpening(_state, getInitGeneration());
		if (!(options.reopen && _state.sessionId === sessionId)) bumpInitGeneration();
		_keptPlace = null;
		void switcher.switchSession(sessionId, projectId, worktreeInfo, title, projectV2Id, leavingOpening);
	},

	newChat: (options?: { initialLanding?: boolean }) => {
		clearUnavailableChat();
		setSkipRestore(true);
		// Before the bump below ends the opening's recovery (#1756).
		const leavingOpening = holdsDispatchedOpening(_state, getInitGeneration());
		bumpInitGeneration();
		const { restoredDraft } = switcher.newChat({ ...options, leavingOpening });
		// The run binding follows the account defaults; the compose starts
		// without a project. A kept draft keeps its place and binding as picked,
		// and its first send checks that place first (settleKeptDraftPlace).
		noteKeptPlace(restoredDraft);
		if (!restoredDraft) activeSession.applyComposerDefaults();
	},

	/** A kept draft's place still waits on the catalog's verdict, or on the user's pick after the project was gone. */
	get keptDraftPlace(): 'unjudged' | 'needsPick' | null {
		return _state.sessionId ? null : newChatDraftNeedsPick() ? 'needsPick' : _keptPlace;
	},

	/** Settles once boot has put a reload's draft back in its saved project (null when nothing waits). */
	get keptDraftRestore(): Promise<void> | null {
		const hold = _bootKeptRestore;
		return hold && hold.generation === getInitGeneration() && !_state.sessionId ? hold.restored : null;
	},

	/**
	 * Before the first send from a kept draft: reconcile its place against the
	 * answered catalog with the ordinary rules (dropMissingProject). 'send' when
	 * the place holds (a gone local copy of a project aimed at another worker
	 * leaves only its shared ID), 'removed' when the project is gone, and
	 * 'unchecked' when no usable catalog can judge it. Nothing but 'send' sends.
	 */
	settleKeptDraftPlace(): 'send' | 'removed' | 'unchecked' {
		const kept = activeSession.keptDraftPlace;
		if (!kept) return 'send';
		if (kept === 'needsPick') return 'removed';
		if (!appData.projectCatalogLoaded || appData.projectCatalogFailed) return 'unchecked';
		// A reused local ID is not the draft's project: judge its shared ID alone
		// when aimed at another worker; aimed here, the project is gone.
		if (localIdReused()) {
			if (_state.deviceIntent?.id) _update(s => ({ ...s, project: '' }));
			else activeSession.clearProject();
		}
		activeSession.dropMissingProject();
		_keptPlace = null;
		if (_state.project || _state.projectV2Id) return 'send';
		markNewChatDraftNeedsPick(true);
		return 'removed';
	},

	// ── Messaging (delegated to message-sender) ─────────────────────

	sendMessage: (prompt: string, options?: { skipWorktreeSetup?: boolean; skipMessageAppend?: boolean; pendingUploadPaths?: string[]; compactFirst?: boolean; stillAtDestination?: () => boolean; notesForm?: { pathPrompt: string; runsHere: () => Promise<boolean> }; onDispatched?: () => void; turn?: SendReservation }) =>
		messageSender.sendMessage(prompt, options),
	/** Take a send's place in line before awaiting, then pass it as
	 *  `options.turn` (#1444; see send-order.ts). */
	reserveSend: (): SendReservation => messageSender.reserveSend(),

	stopGeneration: () => messageSender.stopGeneration(),
	interruptForQueuedMessages: () => messageSender.interruptForQueuedMessages(),

	// ── Permission & Question Responses (delegated to permission-handler) ──

	sendPermissionResponse: permissionHandler.sendPermissionResponse,
	requeueDeferredPermissions: permissionHandler.requeueDeferredPermissions,
	sendUserQuestionResponse: permissionHandler.sendUserQuestionResponse,
	syncPendingPermissions: permissionHandler.syncPendingPermissions,
	syncPendingQuestions: permissionHandler.syncPendingQuestions,

	/**
	 * Cross-device settle (#606 item 4): drop any pending permission, deferred
	 * permission, or pending question whose `request_id` matches. The card was
	 * seeded here from the legacy WS `get_pending_permissions` /
	 * `get_pending_questions` relay on switch-in, but the user may ANSWER it on
	 * ANOTHER device — no legacy removal frame reaches this device. The durable
	 * `interaction.answered` / `interaction.expired` events tailed off the SSE feed
	 * are then the only signal to clear the stale card (the feed-controller calls
	 * this when it sees them). Cheap no-op — no store write / notification — when
	 * nothing matches, so it is safe to fire on backfilled events too.
	 */
	/** A confirmed settle (#2324): the server dismissed this session's waits,
	 *  so drop its sidebar attention entry and, when it is open, its prompt
	 *  cards. Never called on unsettle. */
	dismissSettledPrompts(sessionId: string, only?: SettlePromptSnapshot) {
		dismissSettledSessionPrompts(sessionId, { backgroundPermissions, getState: () => _state, update: _update }, only);
	},

	/** What a settle sent now may later dismiss (see SettlePromptSnapshot). */
	snapshotPrompts(sessionId: string): SettlePromptSnapshot {
		return snapshotSessionPrompts(sessionId, backgroundPermissions.current, _state);
	},

	resolveInteractionByRequestId(requestId: string) {
		if (!requestId) return;
		_update(s => {
			const matches =
				s.pendingPermissions.some(p => p.request_id === requestId) ||
				s.deferredPermissions.some(p => p.request_id === requestId) ||
				s.pendingQuestions.some(q => q.request_id === requestId);
			if (!matches) return s; // nothing to remove — identity return skips the write
			return {
				...s,
				pendingPermissions: s.pendingPermissions.filter(p => p.request_id !== requestId),
				deferredPermissions: s.deferredPermissions.filter(p => p.request_id !== requestId),
				pendingQuestions: s.pendingQuestions.filter(q => q.request_id !== requestId),
			};
		});
	},

	// ── Profile & Project ───────────────────────────────────────────

	setProfile(profileId: string) {
		_update(s => ({ ...s, profile: profileId, ...markBindingPicked(s, 'profile') }));
		composerPreferences.set('profile', profileId);
		persistSession();
	},

	/**
	 * A new chat's agent against the live agent list: with no agent chosen and
	 * exactly one to choose, choose it. A fresh install has one (setup's first
	 * run makes "Assistant"), and refusing the first message with "Select an
	 * agent first" left nothing to decide (product review 2026-12-02). A pick
	 * the list no longer holds (deleted here, in another tab or on another
	 * device) is cleared, and replaced only when one agent remains: with
	 * several, the user chooses. Every catalog reconciliation uses this rule:
	 * boot (AppPage), a deletion in this tab (appData.deleteProfile) and the
	 * composer's live refresh. Catalog reconciliation is local presentation: it
	 * writes no preference, so a second agent made later is not outvoted, and
	 * an existing chat keeps its own binding. Returns whether the pick changed.
	 */
	reconcileDraftAgent(profilesList: Profile[]): boolean {
		if (_state.sessionId) return false;
		const current = _state.profile;
		if (current && profilesList.some(p => p.id === current)) return false;
		const next = profilesList.length === 1 ? profilesList[0].id : '';
		if (next === current) return false;
		_update(s => (s.sessionId || s.profile !== current ? s : { ...s, profile: next }));
		return _state.profile === next;
	},

	/**
	 * Re-derive the open session's lane from its row once the session list has
	 * loaded, and report the lane the surface settled in.
	 *
	 * The boot restore adopts a sessionId from a persisted snapshot, not from a
	 * row — the row does not exist yet at that point in init(). The snapshot is
	 * usually right, but it can be stale (it may come from the device-wide
	 * server key written by a different tab), and the row is the stated
	 * authority for a session's lane. So the caller reconciles once, right
	 * after loadSessions() resolves, exactly like reconcileDraftAgent above.
	 *
	 * Returns the settled mode for an open session so the caller can align the
	 * sidepanel lane with it (a restored session the switcher is not showing is
	 * a session the user cannot find in the list). Returns null for an unbound
	 * compose or a sessionId that is not in the list — neither has a row to
	 * defer to, so `mode` keeps whatever it already holds.
	 */
	reconcileSessionMode(sessionsList: ({ id: string } & AttachRowFields)[]): SessionMode | null {
		activeSession.reconcileOwner(sessionsList);
		const sessionId = _state.sessionId;
		const mode = reconciledSessionMode(sessionId, sessionsList);
		if (!mode) return null;
		if (activeSession.adoptAttachedProject(sessionsList)) return mode;
		if (mode !== _state.mode) {
			_update(s => ({ ...s, mode }));
		}
		return mode;
	},

	/** The chat's sessions changed and the open one still has no row (#1725):
	 *  read its stored project again, which a handoff may have changed. */
	revalidateStoredProject(sessionsList: { id: string }[]): void {
		const sessionId = _state.sessionId;
		if (!sessionId || _state.liveStoredProject?.sessionId !== sessionId) return;
		if (sessionsList.some(s => s.id === sessionId)) return;
		void switcher.revalidateStoredProject(sessionId);
	},

	/**
	 * The open session was a no-project chat and its refreshed row now has a
	 * project (#371): attached from another tab, or by the worker that runs it
	 * after a relayed attach (the only way such a chat's page takes its
	 * project: the tab that asked waits for this row too). Take the row's
	 * project and access, and report
	 * whether it did. The attach reset access to Ask; a saved Bypass would
	 * otherwise ride the next send and re-bind the session. A chat holds no
	 * project of its own: anything in `project` there is a filled-in device
	 * default, so it must not hide the attach.
	 */
	adoptAttachedProject(sessionsList: ({ id: string } & AttachRowFields)[]): boolean {
		const sessionId = _state.sessionId;
		const row = sessionId ? sessionsList.find(s => s.id === sessionId) : undefined;
		const saved = _state.mode === 'chat'
			? { mode: _state.mode, project: '', projectV2Id: null }
			: { mode: _state.mode, project: _state.project, projectV2Id: _state.projectV2Id };
		if (!row || !attachedSinceSaved(saved, row)) return false;
		const mode = reconciledSessionMode(sessionId, sessionsList) ?? 'code';
		const projectV2Id = row.project_v2_id ?? null;
		// Legacy ids are per install: on a chat another worker runs, the row's
		// id can name an unrelated project here, so the page holds the shared
		// id alone (session upload, shared-id listing and Git all take it).
		const remote = row.is_remote ?? !!_state.isRemote;
		if (remote && !projectV2Id) return false;
		const project = remote ? '' : row.project_id ?? '';
		const permissionMode = normalizePermissionMode(row.permission_mode ?? 'default') ?? 'default';
		const cached = sessionEphemeralCache.restore(sessionId!);
		if (cached) sessionEphemeralCache.save(sessionId!, { ...cached, permissionModeOverride: permissionMode, bindingHydrated: { ...cached.bindingHydrated, permission: true } });
		_update(s => ({
			...s, mode, project, projectV2Id,
			worktreeIntent: 'local', worktreeId: null, worktreeBranch: '', worktreeCheckoutPending: false, selectedWorktreeBranch: null,
			permissionModeOverride: permissionMode,
			...markBindingHydrated(s, 'permission'),
		}));
		persistSession();
		return true;
	},

	/**
	 * Who runs the open chat, from a refreshed row (#1659). A hand-off while
	 * the page stays open changes it, and a row loaded after a reload or deep
	 * link can settle it before `/live` does. A legacy project id counts only
	 * on a chat this worker runs, so the project is re-resolved by the same
	 * rule as a switch, never by comparing ids. Returns whether it changed.
	 */
	reconcileOwner(sessionsList: ({ id: string } & AttachRowFields)[]): boolean {
		const sessionId = _state.sessionId;
		const row = sessionId ? sessionsList.find(s => s.id === sessionId) : undefined;
		if (!row || row.is_remote === undefined) return false;
		// A row naming the owner is news even when it repeats it: a `/live`
		// answer asked for before it is older (#1659).
		ownerObservations++;
		// Same owner: nothing to change, unless another worker runs it and a
		// local id is still held beside the shared one (a chat created here to
		// run elsewhere keeps the project it was created from).
		const remoteHoldsLocal = row.is_remote && _state.mode !== 'chat' && !!_state.project && !!row.project_v2_id;
		if (row.is_remote === _state.isRemote && !remoteHoldsLocal) return false;
		const patch: Partial<ActiveSessionState> = { isRemote: row.is_remote };
		if (row.device_name !== undefined) patch.ownerDeviceName = row.device_name;
		if (_state.mode !== 'chat' && (row.project_id !== undefined || row.project_v2_id !== undefined)) {
			Object.assign(patch, resolveSessionProject({
				projectId: row.project_id,
				projectV2Id: row.project_v2_id ?? undefined,
				ephemeralProject: _state.project,
				ephemeralProjectV2Id: _state.projectV2Id,
				isRemote: row.is_remote,
			}));
		}
		_update(s => ({ ...s, ...patch }));
		persistSession();
		return true;
	},

	/**
	 * Wait until the page knows who runs `sessionId` (a row or `/live` said):
	 * 'known', 'left' once the page leaves that chat, 'unknown' at `timeoutMs`.
	 * Uploads into a local project wait on this (#1659).
	 */
	waitForOwner(sessionId: string, timeoutMs: number): Promise<'known' | 'left' | 'unknown'> {
		return new Promise(resolve => {
			let done = false;
			let timer: ReturnType<typeof setTimeout> | undefined;
			let unsubscribe: (() => void) | null = null;
			const finish = (outcome: 'known' | 'left' | 'unknown') => {
				if (done) return;
				done = true;
				clearTimeout(timer);
				unsubscribe?.();
				resolve(outcome);
			};
			unsubscribe = _subscribe(s => {
				if (s.sessionId !== sessionId) finish('left');
				else if (s.isRemote !== undefined) finish('known');
			});
			if (done) { unsubscribe(); return; }
			timer = setTimeout(() => finish('unknown'), timeoutMs);
		});
	},

	/**
	 * After a relayed attach (another worker runs the chat): wait until this
	 * page has adopted the attached row from THIS worker's mirror, since the
	 * project upload, listing and Git gates read that row, not the relay's
	 * answer. Reloads sessions once now; the sessions sync (a mirrored row
	 * invalidates `sessions` here) drives the rest. 'adopted' once the open chat
	 * holds a project, 'left' when the page leaves that chat, 'pending' at
	 * `timeoutMs` (the row adopts whenever it arrives).
	 */
	waitForAttachedRow(sessionId: string, timeoutMs: number): Promise<'adopted' | 'left' | 'pending'> {
		return new Promise(resolve => {
			let done = false;
			let timer: ReturnType<typeof setTimeout> | undefined;
			let unsubscribe: (() => void) | null = null;
			const finish = (outcome: 'adopted' | 'left' | 'pending') => {
				if (done) return;
				done = true;
				clearTimeout(timer);
				unsubscribe?.();
				resolve(outcome);
			};
			const check = (s: ActiveSessionState) => {
				if (s.sessionId !== sessionId) finish('left');
				else if (s.mode !== 'chat' && (s.project || s.projectV2Id)) finish('adopted');
			};
			unsubscribe = _subscribe(check);
			if (done) { unsubscribe(); return; }
			timer = setTimeout(() => finish('pending'), timeoutMs);
			void appData.loadSessions()
				.then(() => { if (!done) activeSession.adoptAttachedProject(appData.current.sessions); })
				.catch(() => { /* the sessions sync or the bound ends the wait */ });
		});
	},

	/** `user`: the owner picked it in the UI (not a catalog or default fix-up). */
	setProject(projectId: string, projectV2Id?: string | null, { user = false }: { user?: boolean } = {}) {
		if (_state.worktreeIntent === 'local' && _state.messages.length > 0) {
			console.warn('[ActiveSession] Cannot change project after session has started');
			return;
		}
		const nextV2 = projectV2Id === undefined
			? appData.current.clusterProjects.find(p => p.local_project_id === projectId)?.project_v2_id ?? null
			: projectV2Id;
		// Record the owner's choice, "no project" included (per-project picks,
		// other devices); a new chat still starts without a project. A catalog
		// fix-up clearing a deleted project is not a choice.
		if (projectId || nextV2 || (user && !_state.sessionId)) composerPreferences.set('project', {projectId, projectV2Id:nextV2});
		// A place picked by hand ("No project" included) answers a kept draft's check.
		if (user && !_state.sessionId) { _keptPlace = null; _bootKeptRestore = null; markNewChatDraftNeedsPick(false); }
		// On a new session the project decides its kind (#371 step 4): picking
		// one makes it a project session, clearing it makes it one without.
		const nextMode: SessionMode = _state.sessionId ? _state.mode : (projectId || nextV2 ? 'code' : 'chat');
		if (_state.project === projectId && _state.projectV2Id === nextV2 && _state.mode === nextMode) {
			return;
		}
		// Boot's landing reconcile must keep this new chat's project (#930).
		if (user && !_state.sessionId) noteBootProjectPick();
		_update(s => ({
			...s,
			mode: nextMode,
			workspaceProjectIds: (s.workspaceProjectIds ?? []).filter(id => id !== projectId),
			// Without a project Accept Edits has nothing to approve; adding one
			// gives back a remembered Accept Edits the clamp had set aside.
			...(s.sessionId ? {} : { permissionModeOverride: accessForCompose(nextMode, s.permissionModeOverride) }),
			// Re-read this project's defaults without clearing the project we left.
			...(s.sessionId ? {project:projectId, projectV2Id:nextV2}
				: composerCheckoutDefaults(nextMode !== 'chat', {projectId, projectV2Id:nextV2}, {project:projectId, projectV2Id:nextV2})),
			// The worker pick rides on the project row's eligibility; a cleared
			// project keeps it (a no-project session can run on any worker).
			isCreatingWorktree: false,
			worktreeError: null,
		}));
		persistSession();
	},

	/** Leave a new session without a project (the strip's ✕). */
	clearProject({ user = false }: { user?: boolean } = {}) {
		if (_state.sessionId) return;
		activeSession.setProject('', null, { user });
	},

	/**
	 * A new session's project was deleted, here or on another tab or worker:
	 * leave the compose without it rather than send into a project no
	 * selector lists any more (#434). Only an answered catalog can say a
	 * project is gone. An open chat keeps its binding and still opens. A
	 * cluster catalog that left out a slow worker cannot prove a remote-only
	 * project gone either; the send's own preflight still checks it. A compose
	 * aimed at another worker sheds a local ID gone here and keeps its shared one.
	 */
	dropMissingProject() {
		if (_state.sessionId || composerBusy()) return;
		if (!appData.projectCatalogLoaded || appData.projectCatalogFailed) return;
		const { projects, clusterProjects } = appData.current;
		const live = (id: string) => projects.some(p => p.id === id);
		const folders = _state.workspaceProjectIds ?? [];
		if (folders.some(id => !live(id))) {
			_update(s => ({ ...s, workspaceProjectIds: (s.workspaceProjectIds ?? []).filter(live) }));
		}
		const { project, projectV2Id } = withoutStaleLocal({project:_state.project, projectV2Id:_state.projectV2Id ?? null});
		if (project ? live(project) : !projectV2Id || appData.clusterCatalogIncomplete
			|| clusterProjects.some(p => p.project_v2_id === projectV2Id)) {
			if (project !== _state.project) _update(s => ({ ...s, project }));
			return;
		}
		activeSession.clearProject();
	},

	/**
	 * A running no-project session was given a project (POST attach-project).
	 * The row is now an ordinary project session; mirror it so the composer,
	 * git button and project controls appear without a reload.
	 */
	applyAttachedProject(sessionId: string, projectId: string, projectV2Id: string | null, permissionMode = 'default') {
		// The attach put the session back on Ask (the backend's guarded write
		// resets Auto and Bypass). Show and send that, here and in the cached
		// copy a later switch-back restores. The owner's remembered pick for
		// NEW sessions is theirs and stays as it was.
		const cached = sessionEphemeralCache.restore(sessionId);
		if (cached) sessionEphemeralCache.save(sessionId, { ...cached, permissionModeOverride: permissionMode, bindingHydrated: { ...cached.bindingHydrated, permission: true } });
		if (_state.sessionId !== sessionId) return;
		_update(s => ({
			...s,
			mode: 'code',
			project: projectId,
			projectV2Id,
			worktreeIntent: 'local',
			worktreeId: null,
			worktreeBranch: '',
			selectedWorktreeBranch: null,
			permissionModeOverride: permissionMode,
			...markBindingHydrated(s, 'permission'),
		}));
		persistSession();
	},

	/**
	 * Sync the chat header title for a session renamed elsewhere (e.g. the
	 * sessions board's inline rename). No-op unless the renamed session is the one
	 * currently open, mirroring the `session_updated` title-sync guard in
	 * ws-message-handlers — the header must only ever reflect the open session.
	 */
	setTitle(sessionId: string, title: string) {
		if (_state.sessionId !== sessionId) return;
		_update(s => ({ ...s, title }));
		persistSession();
	},

	// ── Session Run Binding ─────────────────────────────────────────
	//
	// The model / effort / permission mode this session runs on. Picked when
	// the session is created and changeable mid-session; the backend stores it
	// on the session row from send overrides; effort, Fast mode and permissions
	// also update the running engine without interrupting its turn. Picks outlive
	// this tab and become defaults for the NEXT new chat, including Bypass.

	setModelOverride(model: string | null) {
		_update(s => {
			const fastMode = fastModeForModel(model, s.fastMode);
			const ultrafastMode = ultrafastForModel(model, fastMode, s.ultrafastMode);
			// A model with no tier, or one with the owner's own pick, decides Fast
			// for the (unsent) model switch. Otherwise the session's value stands,
			// placeholder included (#418).
			const implied = !isFastModeCapable(model || getDefaultModel()) || composerPreferences.fastForModel(model) != null;
			return {
				...s, modelOverride: model, effortLevelOverride: composerPreferences.effortForModel(model) ?? s.effortLevelOverride, fastMode, ultrafastMode,
				...(implied && (fastMode !== s.fastMode || ultrafastMode !== !!s.ultrafastMode || s.bindingUnhydrated?.fast) ? markBindingPicked(s, 'fast') : {}),
			};
		});
		setPersistedRunBinding('model', model); persistSession();
	},
	async setPermissionModeOverride(mode: string | null) {
		mode = normalizePermissionMode(mode);
		const generation = ++permissionSelectionGeneration;
		const ownerEpoch = sessionOwnerEpoch();
		const sessionId = _state.sessionId;
		if (sessionId) {
			const saved = await api.put<{ permission_mode: string }>(
				`/sessions/${sessionId}/permission-mode`, { permission_mode: mode ?? 'default' }
			);
			if (sessionOwnerEpoch() !== ownerEpoch) return;
			mode = saved.permission_mode;
			const cached = sessionEphemeralCache.restore(sessionId);
			if (cached) sessionEphemeralCache.save(sessionId, { ...cached, permissionModeOverride: mode, bindingHydrated: { ...cached.bindingHydrated, permission: true } });
		}
		// Remember acknowledged choices even after navigation, but never overwrite
		// a newer explicit pick or apply the reply to a different open session.
		if (generation !== permissionSelectionGeneration) return;
		setPersistedRunBinding('permissionMode', mode);
		if (_state.sessionId !== sessionId) return;
		_update(s => ({ ...s, permissionModeOverride: mode, ...markBindingHydrated(s, 'permission') }));
		persistSession();
	},
	setEffortLevelOverride(level: string | null, remember = true) { return setLiveRunSetting('effort', level, remember); },
	setFastMode(on: boolean, remember = true) { return setLiveRunSetting('fast', on, remember); },
	/** Pick Standard, Fast or Ultrafast (the 3-way control on Ultrafast models). */
	setSpeed(speed: ComposerSpeed, remember = true) { return setLiveRunSetting('speed', speed, remember); },
	async setWorkspaceProjectIds(ids: string[]) {
		const owner = { sessionId: _state.sessionId, project: _state.project, projectV2Id: _state.projectV2Id };
		let next = [...new Set(ids)].filter(id => id !== owner.project);
		if (owner.sessionId) {
			const saved = await api.put<{ workspace_project_ids: string[] }>(`/sessions/${owner.sessionId}/workspace-folders`, { workspace_project_ids: next });
			next = saved.workspace_project_ids;
			const cached = sessionEphemeralCache.restore(owner.sessionId);
			if (cached) sessionEphemeralCache.save(owner.sessionId, { ...cached, workspaceProjectIds: next });
		}
		if (_state.sessionId === owner.sessionId && _state.project === owner.project && _state.projectV2Id === owner.projectV2Id) {
			_update(s => ({ ...s, workspaceProjectIds: next }));
			persistSession();
		}
	},
	setContextWindowChoice(choice: ContextWindowChoice) {
		if (!_state.sessionId) {
			_update(s => ({ ...s, contextWindowChoice: choice }));
			setPersistedRunBinding('contextWindowChoice', choice);
			persistSession();
			return;
		}
		const window = contextWindowForChoice(_state.modelOverride || getDefaultModel(), choice, standardContextCap(_state));
		if (window != null) return setLiveRunSetting('context_window', window);
	},
	/**
	 * Raise (or lower) the Standard cap — the window a Standard chat compacts
	 * near — and select Standard. Clamped to the model's range: the family
	 * default up to just below its full (Extended) window. Remembered per model
	 * for new chats; an open chat also saves it as its own pin.
	 */
	setContextStandardCap(tokens: number) {
		const model = _state.modelOverride || getDefaultModel();
		const control = getModelContextControl(model);
		if (!control) return;
		const cap = clampStandardCap(control, tokens);
		composerPreferences.rememberContextCap(model, cap === control.standardTokens ? null : cap);
		if (!_state.sessionId) {
			_update(s => ({ ...s, contextWindowChoice: 'standard' }));
			setPersistedRunBinding('contextWindowChoice', 'standard');
			persistSession();
			return;
		}
		return setLiveRunSetting('context_window', cap);
	},

	// ── Ephemeral UI State (delegated to draft-manager) ─────────────

	/**
	 * Persist a draft straight into a specific session's ephemeral cache entry,
	 * bypassing the debounced store write. ChatInput calls this with the LEAVING
	 * session's id and its live editor content at the moment the active session
	 * changes, so the draft that survives a switch is always exactly what the
	 * user last saw — never a stale debounced value, and never the wrong
	 * session's text. `null` maps to the shared new-chat slot.
	 */
	saveDraftForSession(sessionId: string | null, draft: string) {
		sessionEphemeralCache.patchDraft(sessionId ?? '__new_chat__', draft);
	},

	setDraft: draftManager.setDraft,
	setPendingRestorePrompt: draftManager.setPendingRestorePrompt,
	clearPendingRestorePrompt: draftManager.clearPendingRestorePrompt,
	setScrollTop: draftManager.setScrollTop,
	clearError: draftManager.clearError,
	clearWorktreeError: draftManager.clearWorktreeError,
	catchUpTranscript: draftManager.catchUpTranscript,
	reloadSession: draftManager.reloadSession,
	addSystemMessage: draftManager.addSystemMessage,
	rewindToMessage: draftManager.rewindToMessage,
	takeOverSession: draftManager.takeOverSession,

	// ── Execution Mode & Worktree ───────────────────────────────────

	setWorktreeIntent(mode: ExecutionMode, { persist = true }: { persist?: boolean } = {}) {
		// Only explicit choices change this project's default for future chats.
		if (mode === 'worktree' && !_state.sessionId && projectRejectsWorktrees(_state.project, _state.projectV2Id)) {
			_update(s => ({...s, worktreeIntent:'local'}));
			return;
		}
		if (persist) setPersistedWorktreeIntent(mode, _state.project, _state.projectV2Id);
		_update(s => ({
			...s,
			worktreeIntent: mode,
		}));
	},
	/**
	 * Pick the device a NEW session runs on (`null` = this device).
	 *
	 * Remember explicit picks for future chats without changing existing owners.
	 */
	setDeviceIntent(intent: DeviceIntent | null) {
		setPersistedDeviceIntent(intent);
		// A checkout on the worker being left says nothing about the new one, so
		// whichever branch was staged is now a checkout the first send has to make.
		const branch = _state.sessionId || !intent ? null
			: _state.worktreeId ? _state.selectedWorktreeBranch || _state.worktreeBranch
			: _state.worktreeCreateNewBranch ? null : _state.worktreeBranch || null;
		_update(s => ({ ...s, deviceIntent: intent, ...(branch ? {
			worktreeId: null, selectedWorktreeBranch: null, worktreeBranch: branch,
			worktreeMode: 'new' as const, worktreeCreateNewBranch: false, worktreeCheckoutPending: true,
		} : {}) }));
		if (branch) rememberBranchIntent();
	},

	setWorktreeBranch(branch: string, options: { checkoutPending?: boolean } = {}) {
		_update(s => ({ ...s, worktreeBranch: branch, worktreeCheckoutPending: options.checkoutPending ?? false }));
		rememberBranchIntent();
	},
	setWorktreeBaseBranch(branch: string) { _update(s => ({ ...s, worktreeBaseBranch: branch })); if (_state.worktreeBranch) rememberBranchIntent(); },
	setWorktreeMode(mode: 'new' | 'existing') { _update(s => ({ ...s, worktreeMode: mode })); if (mode === 'new') rememberBranchIntent(); },
	setWorktreeCreateNewBranch(val: boolean) { _update(s => ({ ...s, worktreeCreateNewBranch: val })); if (_state.worktreeBranch) rememberBranchIntent(); },

	selectWorktreeBranch(branch: string, worktreeId: string) {
		composerPreferences.rememberCheckout({projectId:_state.project, projectV2Id:_state.projectV2Id}, {kind:'existing',projectId:_state.project, projectV2Id:_state.projectV2Id, worktreeId, branch});
		_update(s => ({ ...s, worktreeId, worktreeBranch:'', worktreeCheckoutPending: false, selectedWorktreeBranch: branch, worktreeMode: 'existing' as const }));
	},

	clearWorktreeSelection() {
		composerPreferences.rememberCheckout({projectId:_state.project, projectV2Id:_state.projectV2Id}, null);
		_update(s => ({ ...s, worktreeId: null, selectedWorktreeBranch: null, worktreeBranch: '', worktreeCheckoutPending: false, worktreeMode: 'new' as const }));
	},

	/**
	 * The compose's opening was admitted as a chat of its own: its branch and
	 * create flags are that chat's now, never the compose's. Saved at once, so
	 * a switch that runs a frame later, or a reload before it, parks it clean
	 * (#1756). The project's remembered checkout is left alone.
	 */
	dropSpentCheckout() {
		if (_state.sessionId) return;
		_update(s => ({ ...s, ...SPENT_CHECKOUT }));
		persistSession();
	},

	markWorktreeDeleted() {
		_update(s => ({ ...s, worktreeDeleted: true }));
	},

	/** Remote defaults may update an idle composer, never an existing session or typed draft. */
	applyComposerDefaults() {
		if (_state.sessionId || hasComposerDraft(_state.draft) || _state.worktreeBranch || composerBusy()) return;
		// After a reload the typed text is still only in this tab's draft slot
		// until the composer reads it back; it keeps the place it was typed in.
		if (hasComposerDraft(readDraft(null) ?? '')) return;
		const picks = composerPreferences.current;
		// The run binding follows the account defaults, the project does not: an
		// idle compose keeps its own project (none on a new session) and only
		// loses one this worker no longer lists. A voice compose keeps its lane.
		const own = composeProject();
		const mode = _state.mode === 'voice' ? _state.mode : listedComposeMode({projectId:own.project, projectV2Id:own.projectV2Id});
		const code = mode !== 'chat';
		_update(s => ({...s, mode,
			profile:picks.profile, modelOverride:picks.model, effortLevelOverride:composerPreferences.effortForModel(picks.model) ?? s.effortLevelOverride,
			permissionModeOverride:code ? normalizePermissionMode(picks.permissionMode) : noProjectPermission(normalizePermissionMode(picks.permissionMode)),	fastMode:fastModeForModel(picks.model, picks.fastMode === '1'),
				ultrafastMode:ultrafastForModel(picks.model, fastModeForModel(picks.model, picks.fastMode === '1'), false),
			contextWindowChoice:getPersistedContextWindowChoice(),
			...composerCheckoutDefaults(code, {projectId:own.project, projectV2Id:own.projectV2Id}, own),
		}));
		// A project restored before the catalog is in is a placeholder (#1636):
		// remember exactly what it set so the catalog can finish it.
		_checkoutBeforeCatalog = code && !!(own.project || own.projectV2Id) && !appData.projectCatalogLoaded ? checkoutSnapshot() : null;
	},

	/**
	 * True while a new chat's remembered project and branch are still waiting on
	 * the project catalog. A send now would go out without them (a cluster-linked
	 * project on an auto-named branch), so the composer holds it (#1636).
	 */
	get composerAwaitingProjectCatalog() {
		return !!_checkoutBeforeCatalog && !appData.projectCatalogLoaded && !_state.sessionId
			&& sameCheckout(_checkoutBeforeCatalog, checkoutSnapshot());
	},

	/**
	 * The project catalog has answered: finish resolving the remembered project
	 * and branch. When the composer still holds exactly the placeholder the
	 * early defaults set, that finishes even under a typed draft: the draft was
	 * typed for this same remembered checkout, and without this a send would
	 * leave on an auto-named branch. Anything the user changed since keeps the
	 * ordinary rules. Idempotent.
	 */
	linkDiscoveredProjects(projects: {local_project_id:string | null; project_v2_id:string}[]) {
		// Called with the incoming catalog before it replaces the previous one,
		// so the previous one can prove an identity was retired (#1078).
		const previous = appData.current.clusterProjects;
		for (const project of projects) {
			if (!project.local_project_id) continue;
			const pick = {projectId:project.local_project_id, projectV2Id:project.project_v2_id};
			// A local project gains its shared ID (null), or the catalog swaps the
			// ID this local project was listed under for a new one: proven only
			// when the old ID was this same local project's and is listed no more.
			const retired = previous.filter(p => p.local_project_id === pick.projectId && p.project_v2_id !== pick.projectV2Id
				&& !projects.some(next => next.project_v2_id === p.project_v2_id)).map(p => p.project_v2_id);
			for (const from of [null, ...retired]) {
				composerPreferences.linkWorktreeProject(pick, {projectId:pick.projectId, projectV2Id:from});
				const selected = composerPreferences.current.project;
				if (selected.projectId === pick.projectId && (selected.projectV2Id || null) === from) composerPreferences.set('project', pick);
				// A New Chat compose parked while another chat is open follows too.
				sessionEphemeralCache.patchProjectIdentity('__new_chat__', pick.projectId, from, pick.projectV2Id);
				const swap = {projectId:pick.projectId, from, to:pick.projectV2Id};
				// A held swap whose target is retired in turn now ends at the new ID.
				for (const held of _swapsAfterCreate) if (from && held.projectId === swap.projectId && held.to === from) held.to = swap.to;
				// A create in flight owns the compose: follow once it settles unbound.
				if (_state.isCreatingWorktree && !_state.sessionId && onSwappedIdentity(swap))
					_swapsAfterCreate.push({...swap, gen:internal.worktreeCreationGeneration});
				else followIdentitySwap(swap);
			}
		}
	},
	resolveComposerDefaultsAfterCatalog() {
		activeSession.linkDiscoveredProjects(appData.current.clusterProjects);
		// A reload's typed draft skips the defaults below: judge its place now.
		if (activeSession.keptDraftPlace === 'unjudged' && !composerBusy()) activeSession.settleKeptDraftPlace();
		const before = _checkoutBeforeCatalog;
		if (!before || !appData.projectCatalogLoaded) { activeSession.applyComposerDefaults(); return; }
		_checkoutBeforeCatalog = null;
		if (_state.sessionId || composerBusy() || !sameCheckout(before, checkoutSnapshot())) {
			activeSession.applyComposerDefaults();
			return;
		}
		// A project this worker no longer lists leaves the compose without one;
		// the catalog never adds one. A voice compose keeps its lane.
		const own = composeProject();
		const mode = _state.mode === 'voice' ? _state.mode : listedComposeMode({projectId:own.project, projectV2Id:own.projectV2Id});
		_update(s => ({ ...s, mode, ...composerCheckoutDefaults(mode !== 'chat', {projectId:own.project, projectV2Id:own.projectV2Id}, own),
			...(mode === 'chat' ? { permissionModeOverride: noProjectPermission(s.permissionModeOverride) } : {}) }));
	},

	createWorktree: (prompt?: string, pendingUploadPaths?: string[], creation?: Creation) =>
		withHeldSwaps(() => messageSender.createWorktree(prompt, pendingUploadPaths, creation)),

	autoCreateWorktree: (prompt: string, pendingUploadPaths?: string[], creation?: Creation) =>
		withHeldSwaps(() => messageSender.autoCreateWorktree(prompt, pendingUploadPaths, creation)),

	/** Create the composed session with no first message (the call button). */
	startSessionWithoutPrompt: () => messageSender.startSessionWithoutPrompt(),

	// ── Pending Messages (delegated to message-sender) ─────────────

	removeQueuedMessage: (id: string) => messageSender.removeQueuedMessage(id),

	/** Unsend a pending message and put its text back in the composer to edit. */
	unsendQueuedMessage(id: string) {
		const text = messageSender.removeQueuedMessage(id);
		if (text?.trim()) draftManager.setPendingRestorePrompt(text);
	},

	// ── System Messages & Error Handling (delegated to draft-manager) ──

	// (already delegated above)

	// ── Rewind (delegated to draft-manager) ─────────────────────────

	// (already delegated above)

	// ── Session Takeover (delegated to draft-manager) ───────────────

	// (already delegated above)

	// ── Connection ──────────────────────────────────────────────────

	/**
	 * Replace a failed control socket immediately, even when the browser still
	 * reports OPEN/CONNECTING. The independent transcript feed keeps running.
	 */
	reconnect: () => {
		// One manual handshake at a time: a second tap would kill the attempt
		// still in flight, which a slow server never gets to finish. The
		// attempt always ends (open, close, or the connect timeout).
		if (_state.wsManualReconnect === 'connecting') return;
		_update(s => ({ ...s, wsManualReconnect: 'connecting' }));
		let started = false;
		try {
			started = wsConn.reconnect();
		} catch (e) {
			console.error('[ActiveSession] Manual reconnect failed to start:', e);
		}
		// Nothing started: report it rather than leave the control busy (unless
		// the socket layer already settled the attempt).
		if (!started) {
			_update(s => (s.wsManualReconnect === 'connecting' ? { ...s, wsManualReconnect: 'failed' } : s));
		}
	},

	// ── Getters for derived stores ──────────────────────────────────

	getDeviceId: () => typeof window !== 'undefined' ? getOrCreateDeviceId() : '',
};

// ─── Derived Convenience Stores (via store-utils createDerived) ─────────────
//
// FINE-GRAINED SUBSCRIPTIONS (finding R1/W10).
//
// `activeSession` is one large state object whose subscribers are ALL notified
// on every write — and the SSE fold writes it many times a second while a turn
// streams. Seventeen components subscribe to it today; most read one or two
// fields, so every streamed token re-invokes every one of them.
//
// These derived stores subscribe to the same notifications but re-invoke their
// own subscriber ONLY when the value they select actually changed (the equality
// short-circuit in store-utils' createDerived). A component that needs just the
// streaming flag, or just the header metadata, does zero work while text
// streams in.
//
// PURELY ADDITIVE: `activeSession` itself is unchanged, so consumers migrate one
// at a time. Migration guide — replace `$activeSession.messages` with
// `$activeSessionMessages`, `$activeSession.isStreaming` with
// `$activeSessionStreaming`, and a header/title/profile read with
// `$activeSessionMeta`.

// An update never reloads the page over what the user is typing (app-update.ts).
registerReloadBlocker(() => (hasComposerDraft(_state.draft) ? 'composer-draft' : null));

export const activeWsConnected = createDerived(() => _state.wsConnected);

/** The active session's id (null on a New Chat compose screen). */
export const activeSessionId = createDerived(() => _state.sessionId);

/** The transcript. Reference-stable between folds that did not change it, so
 *  the identity check alone is the right equality here. */
export const activeSessionMessages = createDerived(() => _state.messages);

/** Whether a turn is live — the reducer's value, already unioned with the
 *  optimistic flip by the fold (see ActiveSessionState.isStreaming). */
export const activeSessionStreaming = createDerived(() => _state.isStreaming);

/** Header/identity metadata: everything a title bar or a tab needs, and nothing
 *  that changes while a turn streams. */
export const activeSessionMeta = createDerived(
	() => ({
		sessionId: _state.sessionId,
		title: _state.title,
		profile: _state.profile,
		sessionProfileId: _state.sessionProfileId,
		project: _state.project,
		projectV2Id: _state.projectV2Id,
	}),
	shallowEqual
);

/** Hydration state of the session surface: whether history is still loading and
 *  whether that load has gone abnormally slow (S1). */
export const activeSessionLoading = createDerived(
	() => ({
		isLoadingSession: _state.isLoadingSession,
		isRestoringSession: _state.isRestoringSession,
		isHydrationSlow: _state.isHydrationSlow,
		historyStall: _state.historyStall,
	}),
	shallowEqual
);

/** Token / context gauge inputs, for the context bar only. */
export const activeSessionUsage = createDerived(
	() => ({
		totalTokensIn: _state.totalTokensIn,
		totalTokensOut: _state.totalTokensOut,
		totalCacheCreationTokens: _state.totalCacheCreationTokens,
		totalCacheReadTokens: _state.totalCacheReadTokens,
		contextUsed: _state.contextUsed,
		contextMax: _state.contextMax,
		liveContextUsage: _state.liveContextUsage,
	}),
	shallowEqual
);

composerPreferences.onRemote(() => activeSession.applyComposerDefaults());
// Git loads independently of the catalog. Resolve a saved On once this project's
// existing status proves it is a repo; never change an existing session.
git.subscribe(state => {
	if (_state.sessionId || composerBusy() || (state.projectId !== _state.project && state.projectId !== _state.projectV2Id) || !state.hydrated || state.worktreeId || state.sessionId || !state.status) return;
	const intent = getPersistedWorktreeIntent(_state.project, _state.projectV2Id);
	if (intent === _state.worktreeIntent) return;
	_update(s => ({...s, ...composerCheckoutDefaults(s.mode !== 'chat', {projectId:s.project, projectV2Id:s.projectV2Id}, {project:s.project, projectV2Id:s.projectV2Id})}));
});
