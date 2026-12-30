/**
 * Session Switcher — Session switching, caching, and persistence logic.
 *
 * Architecture (SSE-fed reducer):
 * - The transcript + streaming state load via the SSE feed (feed-controller),
 *   which replays the session event log from_seq=0 on switch-in.
 * - A one-shot `/live` snapshot fills the metadata the feed does not carry
 *   (remote controllability, usage totals,
 *   worktree/cloud fields).
 */

import { get } from 'svelte/store';
import { apiBase, withAuth } from '$lib/api/runtime';
import type { ActiveSessionState, PersistedSession } from '../active-session';
import type { InternalMutableState } from './ws-message-handlers';
import { attentionOf, withAttention, type AttentionMap } from './attention';
import type { SessionEphemeral } from '../session-cache';
import type { ExecutionMode, Task } from '../types';
import { api } from '$lib/api/client';
import { auth } from '../auth.svelte';
import { composerPreferences, composerSpeed, resolveComposerProject } from '../composer-preferences';
import { STREAM_DEBUG } from '$lib/utils/debug-log';
import { hasComposerDraft } from './composer-suggestion';
import { openHeaderDropdown } from '../header-dropdowns';
import { getPersistedDeviceIntent } from '../worker-selection';
import { getOrCreateDeviceId, TAB_ACTIVE_SESSION_KEY } from '../device-id';
import { appData } from '../app-data.svelte';
import { git } from '../git.svelte';
import {
	beginUserMessageRevisionSeed,
	finishUserMessageRevisionSeed,
	observeLastUserMessage,
	rememberLeavingProseQuestion
} from './prose-questions';
import { archivedChats } from '../archived-chats';
import { fixedAgentChats, subagentChats } from '../subagent-chats';
// V2 Phase 1: SSE-fed reducer store — the transcript authority for a session.
import { feedController } from './v2/feed-controller';
import { setSkipRestore } from './session-init';
import { checkoutFields, pickOf, spentCheckout } from './draft-checkout';
import { flushPendingDraft } from './draft-persistence';
import { pendingQueue, restoredDraftFields } from './pending-queue';
import { queueHydration } from './queue-hydration';
import { sessionRuntimeReset } from './session-reset';
import { sentQuestions } from './sent-questions';
import { beginJourney } from '$lib/services/journey-timing';
import { resolveSessionProject } from './session-project';
import { appMode, normalizeSessionMode, type SessionMode } from '../sessionMode.svelte';
import { noProjectPermission } from '$lib/components/chat/session-scope';
import { encodeProviderModel } from '$lib/constants/models.svelte';
import {
	cacheComposerBinding,
	COMPOSER_BINDING_FIELDS,
	isBindingUnhydrated,
	liveComposerBindingPatch,
	restoreComposerBinding,
	type LiveComposerBinding,
} from './composer-binding';
import {
	contextChoiceFromWindow,
	DEFAULT_CONTEXT_WINDOW_CHOICE,
	isContextWindowChoice,
	type ContextWindowChoice
} from '$lib/constants/model-context';

// ─── Constants ───────────────────────────────────────────────────────────────

const PERSIST_DEBOUNCE_MS = 500;
/** Wait before the one retry of a failed `/live` that a rowless binding depends on. */
const LIVE_BINDING_RETRY_MS = 1500;

// ─── Interfaces ──────────────────────────────────────────────────────────────

export interface SessionSwitcherDeps {
	// Store access
	update: (fn: (s: ActiveSessionState) => ActiveSessionState) => void;
	getState: () => ActiveSessionState;

	// WebSocket
	wsSend: (data: Record<string, unknown>) => boolean;

	/** Where a chat that is not open keeps its waiting prompts. Absent: nowhere. */
	backgroundPermissions?: {
		update: (fn: (m: AttentionMap) => AttentionMap) => void;
	};

	// Shared mutable state
	internal: InternalMutableState;

	// External dependencies
	sessionEphemeralCache: {
		save: (sessionId: string, ephemeral: SessionEphemeral) => void;
		restore: (sessionId: string) => SessionEphemeral | null;
	};

	// Callbacks
	onPersistTimerChanged: (timer: ReturnType<typeof setTimeout> | null) => void;

	/** Counts what the page learned about who runs the open chat, in order
	 *  (#1659). A `/live` answer requested before a newer count is stale about
	 *  the owner. Absent: no other source, every answer is current. */
	ownerObservation?: () => number;
}

/** Minimal shape of the one-shot `/live` metadata snapshot used on switch-in. */
interface LiveSnapshot {
	/** The running turn a Fast change is waiting out, only while it does. */
	fast_applies_turn?: string;
	usage?: {
		input_tokens?: number;
		output_tokens?: number;
		cache_creation_tokens?: number;
		cache_read_tokens?: number;
	};
	session_meta?: LiveComposerBinding & {
		mode?: string | null;
		project_id?: string | null;
		project_v2_id?: string | null;
		model?: string | null;
		provider_id?: string | null;
		effort?: string | null;
		context_window?: number | null;
		workspace_project_ids?: string[];
		title?: string;
		worktree_id?: string | null;
		worktree_branch?: string | null;
		worktree_deleted?: boolean;
		/** 'archived' opens the chat read-only (#1822). */
		status?: string | null;
		/** A subagent's chat: no Git or Vault UI. */
		is_worker?: boolean;
		/** Its agent and model are its own: neither can be picked here. */
		agent_fixed?: boolean;
		is_remote?: boolean;
		device_name?: string | null;
		/** Latest persisted user message, or null when none is stamped (#2249). */
		last_user_message_at?: string | null;
		/** Event-log position of that message (null when unknown or cleared). */
		last_user_message_seq?: number | null;
		/** Opaque log identity `last_user_message_seq` belongs to. */
		last_user_message_epoch?: string | null;
		/** Position of a trailing prose question (null: none; absent: older worker, #2263). */
		last_assistant_question_seq?: number | null;
		/** Opaque log identity `last_assistant_question_seq` belongs to. */
		last_assistant_question_epoch?: string | null;
	};
	/** Durable background-task view (task registry `get_visible`), already in
	 *  the `Task` wire shape. Used to SEED the chip strip on switch-in. */
	activeTasks?: Task[];
}

/** Worktree metadata from the session list, used to restore worktree state
 * when the ephemeral cache doesn't have an entry for the target session. */
export interface SessionWorktreeInfo {
	worktreeId: string | null;
	worktreeBranch: string;
	worktreeDeleted: boolean;
	worktreeIntent: 'local' | 'worktree';
}

interface SessionSwitcher {
	/** `leavingOpening`: the compose being left shows a dispatched opening's
	 *  recovery (holdsDispatchedOpening, read before navigation). */
	switchSession: (sessionId: string, projectId?: string | null, worktreeInfo?: SessionWorktreeInfo | null, title?: string | null, projectV2Id?: string | null, leavingOpening?: boolean) => Promise<void>;
	refreshSessionMetadata: (sessionId: string) => Promise<void>;
	/** Re-read the open chat's stored project from `/live` (#1725): the
	 *  chat has no sidebar row, so a handoff that changed it is seen only so.
	 *  Resolves to the saved agent the answer named, seen only so too. */
	revalidateStoredProject: (sessionId: string) => Promise<string | null | undefined>;
	/** Read again which access mode the open chat runs in for this viewer. */
	refreshPermissionMode: (sessionId: string) => Promise<void>;
	/** Re-read the task registry's running list and reconcile the running
	 *  strip with it (#320). For a reconnect, which resumes the feed at its
	 *  cursor without a fresh `/live` snapshot. */
	refreshRunningTasks: (sessionId: string) => Promise<void>;
	/** Take the session's output total from the server (a chat only partly here). */
	refreshOutputTotal: (sessionId: string) => Promise<void>;
	/** `restoredDraft`: a kept draft (typed text or a staged checkout) came
	 *  back, with the place it was composed for. */
	newChat: (options?: { initialLanding?: boolean; leavingOpening?: boolean }) => { restoredDraft: boolean };
	persistSession: () => void;
	loadPersistedSession: () => Promise<PersistedSession | null>;
	getPersistedProfile: () => string;
	getPersistedProject: () => string;
	getPersistedWorktreeIntent: typeof getPersistedWorktreeIntent;
	projectRejectsWorktrees: typeof projectRejectsWorktrees;
	loadSelectionFromBackend: () => Promise<{ selectedProfile: string; selectedProject: string } | null>;
	saveSelectionToBackend: (profile: string, project: string) => void;
	destroy: () => void;
}

// ─── Module-Level Selection Helpers ──────────────────────────────────────────

export function getPersistedProfile(): string {
	return typeof window !== 'undefined' ? localStorage.getItem('aihub_selectedProfile') || '' : '';
}

export function getPersistedProject(): string {
	if (!composerPreferences.current.project.projectV2Id) return typeof window !== 'undefined' ? localStorage.getItem('aihub_selectedProject') || '' : '';
	return resolveComposerProject(composerPreferences.current.project, appData.current.projects, appData.current.clusterProjects).project;
}

/**
 * The lane a compose's OWN project still allows. Every new session starts
 * without a project (owner decision 2026-11-13, reversing the 2026-10-31
 * "opens in the last project picked"); the owner's last pick is still recorded
 * (per-project worktree picks, other devices) but never applied to a fresh
 * compose. This only keeps or drops the project a compose already holds: before
 * the catalog answers it counts (the composer holds a send until it resolves,
 * #1636); after, one this worker no longer lists does not (#434). A cluster
 * catalog that left out a slow owner is no proof a shared-only project is gone;
 * a local one this worker's own `/projects` no longer lists is gone (a compose
 * aimed at another worker passes only its shared ID then).
 */
export function listedComposeMode(pick: { projectId: string; projectV2Id: string | null }): SessionMode {
	if (!pick.projectId && !pick.projectV2Id) return 'chat';
	if (!appData.projectCatalogLoaded || appData.projectCatalogFailed) return 'code';
	const { projects, clusterProjects } = appData.current;
	const { project, projectV2Id } = resolveComposerProject(pick, projects, clusterProjects);
	return project || (projectV2Id && ((!pick.projectId && appData.clusterCatalogIncomplete)
		|| clusterProjects.some(p => p.project_v2_id === projectV2Id))) ? 'code' : 'chat';
}

/**
 * A brand-new tab falls back to the device's last snapshot. When that is an
 * unbound compose, its project was another tab's pick, and its typed text
 * (kept per tab) did not come along: this tab boots a new session, which
 * starts without a project. A staged checkout is a compose in progress and
 * keeps its place, like a kept draft does on New session.
 */
export function withoutBorrowedComposeProject(value: PersistedSession): PersistedSession {
	if (value.sessionId || value.mode === 'voice' || value.worktreeBranch || value.worktreeId) return value;
	if (!value.project && !value.projectV2Id) return value;
	return { ...value, mode: 'chat', project: '', projectV2Id: null, workspaceProjectIds: [], ...checkoutFields({ kind: 'off' }) };
}

/** Reuse the already-loaded Git status; never borrow another project's status. */
export function projectSupportsWorktrees(projectId: string, projectV2Id: string | null = null): boolean {
	const status = git.current;
	if (status.projectId && (status.projectId === projectId || status.projectId === projectV2Id)) {
		return status.hydrated && !status.worktreeId && !status.sessionId
			&& status.status?.is_git_repo === true && !status.status.enclosing_repository_root;
	}
	if (projectId) return false;
	// Remote-only catalog entries describe a Git origin, not an arbitrary folder.
	return !!projectV2Id && (appData.current.clusterProjects ?? []).some(p =>
		p.project_v2_id === projectV2Id && p.remote_only && !!p.origin);
}

/** Unknown is not non-Git: keep explicit On picks while capability is loading. */
export function projectRejectsWorktrees(projectId: string, projectV2Id: string | null = null): boolean {
	if (!projectId && !projectV2Id) return true;
	const status = git.current;
	return !!status.projectId && (status.projectId === projectId || status.projectId === projectV2Id)
		&& status.hydrated && !status.worktreeId && !status.sessionId
		&& (status.status?.is_git_repo === false || !!status.status?.enclosing_repository_root);
}

/** New-chat defaults only. Existing sessions restore their own checkout binding. */
export function getPersistedWorktreeIntent(projectId: string, projectV2Id: string | null = null): ExecutionMode {
	return projectSupportsWorktrees(projectId, projectV2Id)
		? composerPreferences.worktreeForProject({projectId, projectV2Id}).intent : 'local';
}

export function setPersistedWorktreeIntent(mode: ExecutionMode, projectId: string, projectV2Id: string | null = null): void {
	if (mode === 'worktree' && projectRejectsWorktrees(projectId, projectV2Id)) return;
	composerPreferences.rememberWorktreeIntent({projectId, projectV2Id}, mode);
}

/**
 * The lane an OPEN session belongs to, re-derived from the session list.
 *
 * The boot restore adopts a sessionId from a per-tab snapshot, at a point in
 * init() where no row exists yet — so the snapshot's lane is the best it can
 * do. This closes that loop once the list has loaded: the row is the authority
 * for a session's lane (same ruling switchSession follows), and a snapshot can
 * be stale, since the fallback slot is the DEVICE key and any tab may have
 * written it.
 *
 * `null` means "nothing to defer to" — no session is open, or its row is not in
 * the list (a foreign/filtered/deleted session) — and the caller keeps the mode
 * it already has rather than guessing 'code'.
 */
export function reconciledSessionMode(
	sessionId: string | null,
	sessions: { id: string; mode?: string | null }[],
): SessionMode | null {
	if (!sessionId) return null;
	const row = sessions.find(s => s.id === sessionId);
	if (!row) return null;
	return normalizeSessionMode(row.mode);
}

/** The row fields that say whether a session has (been given) a project. */
export interface AttachRowFields {
	mode?: string | null;
	project_id?: string | null;
	project_v2_id?: string | null;
	permission_mode?: string | null;
	/** Another worker runs the session: its legacy id means nothing here. */
	is_remote?: boolean;
	device_name?: string | null;
}

/**
 * Whether a saved copy of a session (this tab's localStorage snapshot or its
 * in-memory cache) predates a project being attached to it (#371). The attach
 * also put the session back on Ask, so a saved Auto or Bypass pick is stale:
 * restored, it would ride the next send, and a send stores its pick as the
 * session's binding. Callers take the row's access instead.
 */
export function attachedSinceSaved(
	saved: { mode?: string | null; project?: string | null; projectV2Id?: string | null } | null | undefined,
	row: AttachRowFields | null | undefined,
): boolean {
	if (!saved || !row) return false;
	if (saved.project || saved.projectV2Id) return false;
	if (saved.mode != null && normalizeSessionMode(saved.mode) !== 'chat') return false;
	return !!(row.project_id || row.project_v2_id) && normalizeSessionMode(row.mode) !== 'chat';
}

/**
 * Last-used run binding — the model, effort and permission mode the user last
 * picked in the composer.
 *
 * Agents no longer pin any of these: a session's binding is chosen when the
 * session is created and then lives on its row. A brand-new chat has no row
 * yet, so it opens on whatever the user picked last, and falls back to the
 * registry default only on a first-ever run. Like the worktree intent above,
 * this is a UI *preference*: an existing session always restores its OWN
 * binding and never consults these.
 */
export function getPersistedModel(): string | null {
	if (typeof window === 'undefined') return null;
	return localStorage.getItem('aihub_lastModel') || null;
}

/** A worker stores a bare model id alongside its provider; the picker uses both. */
export function sessionModelBinding(row: { model?: string | null; provider_id?: string | null } | undefined): string | null {
	const model = row?.model;
	if (!model) return null;
	return row?.provider_id && !model.startsWith('prov:')
		? encodeProviderModel(row.provider_id, model)
		: model;
}

export function getPersistedEffort(): string | null {
	return composerPreferences.effortForModel(getPersistedModel()) ?? composerPreferences.current.effort;
}

export function normalizePermissionMode(mode: string | null | undefined): string | null {
	return mode === 'plan' ? 'default' : mode ?? null;
}

/** Only NEW sessions inherit this explicit choice; existing sessions keep their binding. */
export function rememberablePermissionMode(mode: string | null | undefined): string | null {
	return normalizePermissionMode(mode);
}

export function getPersistedPermissionMode(): string | null {
	if (typeof window === 'undefined') return null;
	return rememberablePermissionMode(localStorage.getItem('aihub_lastPermissionMode'));
}

/**
 * Fast-tier pick for a new chat: the owner's last pick for its model, else the
 * last pick on any model (stored as `'1'` / absent, so anything else is off).
 */
export function getPersistedFastMode(): boolean {
	if (typeof window === 'undefined') return false;
	return composerPreferences.fastForModel(getPersistedModel()) ?? localStorage.getItem('aihub_lastFastMode') === '1';
}

/**
 * Whether a new chat's Fast runs as Ultrafast: only the owner's own pick for
 * that model, never carried over from another one (the tier costs far more).
 * The composer drops it again if the model turns out to lack the tier.
 */
export function getPersistedUltrafastMode(): boolean {
	if (typeof window === 'undefined' || !getPersistedFastMode()) return false;
	return composerPreferences.speedForModel(getPersistedModel()) === 'ultrafast';
}

export function getPersistedContextWindowChoice(): ContextWindowChoice {
	if (typeof window === 'undefined') return DEFAULT_CONTEXT_WINDOW_CHOICE;
	const stored = localStorage.getItem('aihub_lastContextWindowChoice');
	return isContextWindowChoice(stored) ? stored : DEFAULT_CONTEXT_WINDOW_CHOICE;
}

/** Remember one leg of the run binding. `null` clears it. */
export function setPersistedRunBinding(
	key: 'model' | 'effort' | 'permissionMode' | 'contextWindowChoice' | 'fastMode',
	value: string | null
): void {
	if (key === 'permissionMode') value = rememberablePermissionMode(value);
	composerPreferences.set(key, value);
	if (typeof window === 'undefined') return;
	const storageKey = {
		model: 'aihub_lastModel',
		effort: 'aihub_lastEffort',
		permissionMode: 'aihub_lastPermissionMode',
		contextWindowChoice: 'aihub_lastContextWindowChoice',
		fastMode: 'aihub_lastFastMode'
	}[key];
	if (value) localStorage.setItem(storageKey, value);
	else localStorage.removeItem(storageKey);
}

async function loadSelectionFromBackend(): Promise<{ selectedProfile: string; selectedProject: string } | null> {
 await composerPreferences.hydrate();
 return {selectedProfile: getPersistedProfile(), selectedProject: getPersistedProject()};
}
/**
 * Which snapshot fields may still be applied (finding W7).
 *
 * The `/live` snapshot and the SSE feed race on switch-in and the apply used
 * to be last-write-wins, guarded only by switch generation + session id. A
 * slow snapshot landing after a fresher `turn.usage` overwrote `contextUsed`
 * and the token counters with older DB values — counters visibly jumping
 * backwards mid-turn.
 *
 * Rather than special-casing fields ad hoc, the rule is stated once: the feed
 * OWNS a field group as soon as it has published values for it, and a
 * snapshot may only fill groups the feed does not own yet.
 *
 *   - usage/context totals: owned the moment the feed folds any `turn.usage`.
 *   - title: the snapshot is newer than what the chat opened with (a reload
 *     restores this tab's saved copy, which a rename made elsewhere leaves
 *     behind), but older than a title set while it was on its way: an inline
 *     rename, a WS `session_updated`, a refreshed row.
 *   - worktree/cloud fields: the feed never carries them, so the snapshot is
 *     authoritative and they always apply.
 *   - activeTasks: the feed owns the strip as soon as it has painted anything
 *     on it. The snapshot is a FLOOR, not a correction — it exists so a
 *     background task that is genuinely running right now (task registry
 *     truth) still shows after a switch-in when the session's event log has no
 *     running `task.updated` row to replay, which is every task started before
 *     the durable start row existed. Once the strip is non-empty the feed's
 *     view is the fresher one and the snapshot must not touch it.
 *
 * Pure and exported so the precedence is unit-testable on its own.
 */
export function gateSnapshotPatch(
	patch: Partial<ActiveSessionState>,
	context: { feedOwnsUsage: boolean; feedIsWindowed?: boolean; titleSetSinceAsked: boolean; currentTaskCount?: number }
): Partial<ActiveSessionState> {
	const gated: Partial<ActiveSessionState> = { ...patch };
	if (context.feedOwnsUsage) {
		delete gated.totalTokensIn;
		// A feed that holds only the newest turns cannot sum the whole session.
		if (!context.feedIsWindowed) delete gated.totalTokensOut;
		delete gated.totalCacheCreationTokens;
		delete gated.totalCacheReadTokens;
		delete gated.contextUsed;
	}
	if (context.titleSetSinceAsked) {
		delete gated.title;
	}
	if ((context.currentTaskCount ?? 0) > 0) {
		delete gated.activeTasks;
	}
	return gated;
}

// ─── Factory ─────────────────────────────────────────────────────────────────

export function createSessionSwitcher(deps: SessionSwitcherDeps): SessionSwitcher {
	const { update, getState, wsSend, internal, sessionEphemeralCache, onPersistTimerChanged } = deps;

	let persistTimer: ReturnType<typeof setTimeout> | null = null;
	let _switchGeneration = 0;
	// `/live` reads that may set the stored project (#1725), in the order they
	// were asked: one answering after a later one was applied is older.
	let _storedProjectReads = 0;
	let _storedProjectApplied = 0;

	// ── Helpers ──────────────────────────────────────────────────────────

	function buildEphemeral(state: ActiveSessionState): SessionEphemeral {
		return {
			title: state.title,
			draft: state.draft,
			scrollTop: state.scrollTop,
			project: state.project,
			projectV2Id: state.projectV2Id,
			modelOverride: state.modelOverride,
			effortLevelOverride: state.effortLevelOverride,
			effortPin: state.effortPin,
			// Agent, access and Fast, with which of them are real values (#418).
			...cacheComposerBinding(state),
			permissionModeOverride: state.permissionModeOverride,
			workspaceProjectIds: state.workspaceProjectIds ?? [],
			contextWindowChoice: state.contextWindowChoice,
			worktreeIntent: state.worktreeIntent,
			deviceIntent: state.deviceIntent,
			worktreeId: state.worktreeId,
			worktreeBranch: state.worktreeBranch,
			worktreeBaseBranch: state.worktreeBaseBranch,
			selectedWorktreeBranch: state.selectedWorktreeBranch,
			worktreeMode: state.worktreeMode,
			worktreeCreateNewBranch: state.worktreeCreateNewBranch,
			worktreeDeleted: state.worktreeDeleted,
			newChatAway: !state.sessionId && state.newChatAway === true,
		};
	}

	/**
	 * Ephemeral snapshot for the view being LEFT. An unbound compose whose
	 * worktree session is still being created has already handed its checkout
	 * identity (staged/auto-named branch, create-new flag, picked worktree) to
	 * that in-flight creation. Saving it under '__new_chat__' made the NEXT
	 * compose restore the first task's branch, so a second back-to-back task was
	 * bound to the first task's branch and checkout (#1528). Keep everything
	 * else (e.g. text typed meanwhile), but never the spent checkout binding.
	 * After a reload `isCreatingWorktree` is false while the page still checks
	 * whether that opening was delivered: `leavingOpening` says so (#1756).
	 * A worktree picked by its row goes over the socket: spent while this page
	 * waits for that chat, and a refusal does not bring it back.
	 */
	function buildLeavingEphemeral(state: ActiveSessionState, leavingOpening = false): SessionEphemeral {
		const ephemeral = buildEphemeral(state);
		if (state.sessionId) return ephemeral;
		if (!(state.isCreatingWorktree || leavingOpening || internal.awaitingNewSession)) return ephemeral;
		return { ...ephemeral, ...spentCheckout(state) };
	}

	function saveSelectionToBackend(profile: string, project: string) {
		composerPreferences.set('profile', profile);
		const v2 = appData.current.clusterProjects.find(p => p.local_project_id === project)?.project_v2_id ?? getState().projectV2Id;
		composerPreferences.set('project', {projectId:project, projectV2Id:v2});
	}
	// ── Persistence ─────────────────────────────────────────────────────

	/** The active-session snapshot persisted to both the server (device key) and
	 * this tab's sessionStorage slot. */
	function buildPersistValue(): PersistedSession {
		const state = getState();
		return {
			sessionId: state.sessionId,
			// The lane this surface is in, so a reload paints the right one on the
			// first frame instead of whatever lane the sidepanel happens to be
			// showing on this device (see PersistedSession).
			mode: state.mode,
			title: state.title,
			project: state.project,
			projectV2Id: state.projectV2Id,
			modelOverride: state.modelOverride,
			effortLevelOverride: state.effortLevelOverride,
			effortPin: state.effortPin,
			...cacheComposerBinding(state),
			profile: state.profile,
			permissionModeOverride: state.permissionModeOverride,
			fastMode: state.fastMode,
			ultrafastMode: !!state.fastMode && !!state.ultrafastMode,
			workspaceProjectIds: state.workspaceProjectIds ?? [],
			contextWindowChoice: state.contextWindowChoice,
			worktreeIntent: state.worktreeIntent,
			worktreeId: state.worktreeId,
			worktreeBranch: state.worktreeBranch,
			worktreeCreateNewBranch: state.worktreeCreateNewBranch,
			worktreeBaseBranch: state.worktreeBaseBranch,
			selectedWorktreeBranch: state.selectedWorktreeBranch,
			worktreeMode: state.worktreeMode,
			worktreeDeleted: state.worktreeDeleted,
			newChatAway: !state.sessionId && state.newChatAway === true,
		} satisfies PersistedSession;
	}

	/** Server key stays device-scoped (unchanged): one row per device, updated in
	 * place on every persist — so a new tab / new device restores the device's
	 * most recent session. */
	function serverPrefKey(): string {
		return `active_session:${getOrCreateDeviceId()}`;
	}

	/** This tab's own slot: what a reload of this tab reopens. Local and cheap, so it is never debounced. */
	function writeTabSlot(): PersistedSession {
		const value = buildPersistValue();
		// "New chat" tells a reload of this tab to stay on the new-session screen
		// (setSkipRestore). Once the tab's chat is a real one (the first send
		// created it), a reload must bring that chat back: before, the flag
		// outlived the send and a reload dropped the user on an empty new chat
		// mid-reply (found by the reload-midstream journey).
		if (value.sessionId) setSkipRestore(false);
		// (a) Tab-local slot: sessionStorage is per-tab, so reloading THIS tab
		//     restores THIS tab's session even when another tab wrote the server
		//     device key afterwards. No server row, no tab id in the key.
		try {
			if (typeof sessionStorage !== 'undefined') {
				sessionStorage.setItem(TAB_ACTIVE_SESSION_KEY, JSON.stringify(value));
			}
		} catch {
			// sessionStorage unavailable / full — server key still covers restore.
		}
		return value;
	}

	async function doPersist() {
		const value = writeTabSlot();
		// The server refuses preference writes from an agent preview (HTTP 403);
		// the tab slot above still restores this tab.
		if (auth.current.status?.preview_access === true) return;
		// (b) Server device key: unchanged behavior (debounce/keepalive intact).
		try {
			const prefKey = serverPrefKey();
			await fetch(`${apiBase()}/preferences/${encodeURIComponent(prefKey)}`, withAuth({
				method: 'PUT',
				headers: { 'Content-Type': 'application/json' },
				// Away belongs to this tab's draft, whose words are not in the device
				// copy either: a fresh tab must not start with it.
				body: JSON.stringify({ key: prefKey, value: { ...value, newChatAway: undefined } }),
			}));
		} catch (e) {
			console.error('[ActiveSession] Failed to persist session:', e);
		}
	}

	function persistSession() {
		// Only the server write waits: a reload just after switching chats must
		// reopen the chat on screen, not the one before it (a reload 620ms after
		// a switch used to land on the old chat).
		writeTabSlot();
		if (persistTimer) clearTimeout(persistTimer);
		persistTimer = setTimeout(doPersist, PERSIST_DEBOUNCE_MS);
		onPersistTimerChanged(persistTimer);
	}

	function persistSessionImmediate() {
		if (persistTimer) clearTimeout(persistTimer);
		persistTimer = null;
		onPersistTimerChanged(persistTimer);
		doPersist();
	}

	async function loadPersistedSession(): Promise<PersistedSession | null> {
		// Prefer THIS tab's own sessionStorage slot so two tabs no longer clobber
		// each other on reload. A brand-new tab (or new device) has no slot yet, so
		// fall back to the server device key — existing users keep restoring the
		// device's most recent session instead of landing on an empty one.
		try {
			if (typeof sessionStorage !== 'undefined') {
				const raw = sessionStorage.getItem(TAB_ACTIVE_SESSION_KEY);
				if (raw) {
					const value = JSON.parse(raw) as PersistedSession;
					if (value && typeof value === 'object') return value;
				}
			}
		} catch {
			// Absent or corrupt tab-local slot — fall through to the server key.
		}
		try {
			const prefKey = serverPrefKey();
			const response = await api.get<{ key: string; value: PersistedSession } | null>(`/preferences/${encodeURIComponent(prefKey)}`);
			if (response?.value) return withoutBorrowedComposeProject(response.value);
		} catch {
			// No persisted session — fresh start
		}
		return null;
	}

	// ── Session Navigation ──────────────────────────────────────────────

	/** Keep the leaving session's unanswered prompts counting: its cards were the
	 *  only copy, and the server sends its count again only when it changes. */
	function rememberLeavingPrompts(sessionId: string, state: ActiveSessionState) {
		const sent = get(sentQuestions);
		const questions = state.pendingQuestions.filter((q) => !sent.has(q.request_id)).length;
		const entry = attentionOf(state.pendingPermissions.length, questions);
		if (entry) deps.backgroundPermissions?.update((map) => withAttention(map, sessionId, entry));
	}

	/** Keep what the leaving session waits on the user for: prompts, then its
	 *  unanswered prose question (spec §5). */
	function rememberLeaving(state: ActiveSessionState) {
		if (!state.sessionId) return;
		rememberLeavingPrompts(state.sessionId, state);
		// An empty or partial transcript mid-hydration says nothing about the
		// question: keep whatever was remembered until history has loaded.
		// A stalled load (#913) is the same: its history was never confirmed.
		if (state.isLoadingSession || state.isRestoringSession || state.historyStall) return;
		// The row's user-message revision as of now: a later one in the
		// question's log clears the remembered question without reopening.
		const row = appData.current.sessions.find((s) => s.id === state.sessionId);
		rememberLeavingProseQuestion(state.sessionId, state.messages, row);
	}

	async function switchSession(sessionId: string, projectId?: string | null, worktreeInfo?: SessionWorktreeInfo | null, title?: string | null, projectV2Id?: string | null, leavingOpening = false) {
		beginJourney('chat.open', sessionId);
		const generation = ++_switchGeneration;
		const state = getState();
		// The header stays mounted across sessions; its popovers must not follow.
		if (state.sessionId !== sessionId) openHeaderDropdown.set(null);
		// eslint-disable-next-line no-console
		if (STREAM_DEBUG) console.log(`[AS] switchSession CALLED gen=${generation} from=${state.sessionId} to=${sessionId} visibility=${typeof document !== 'undefined' ? document.visibilityState : 'n/a'}`);

		// Tear down the active SSE feed for the session we're leaving so a late
		// event can't write into the target session's state.
		// A deep link opens its feed at page load and switches to the same chat a
		// moment later: that load carries on, and start() below keeps it.
		if (feedController.isFeeding() && !feedController.isOpening?.(sessionId)) {
			feedController.stop();
		}

		// Save ephemeral for session we're leaving, before the reset below forgets
		// a new chat it still waits for.
		const leavingKey = state.sessionId || '__new_chat__';
		sessionEphemeralCache.save(leavingKey, buildLeavingEphemeral(state, leavingOpening));

		// Reset cross-session internal state
		internal.pendingTools.clear();
		internal.awaitingNewSession = false;
		internal.worktreeCreationGeneration++;
		// NOTE: do NOT abort an in-flight autoCreateWorktree POST on nav —
		// the backend now creates the worktree + session AND kicks off the
		// first query in one request. Aborting would cancel the user's
		// intended work. The generation counter still prevents stale
		// responses from mutating the now-current session.
		internal.worktreeCreateAbort = null;

		if (state.sessionId !== sessionId) rememberLeaving(state);
		// #524: park the leaving session's not-yet-seen bubbles, then take the
		// target's back (the same session's, on a re-open). They render at once
		// and the watch_session snapshot below confirms or replaces them.
		pendingQueue.park(state.sessionId, state.queuedMessages);
		queueHydration.cancel();
		const parkedQueue = pendingQueue.unpark(sessionId, state.sessionId !== sessionId);

		const ephemeral = sessionEphemeralCache.restore(sessionId);
		const row = appData.current.sessions.find((s) => s.id === sessionId);
		// Who owns the chat. Without a loaded row (a deep link, a row outside the
		// loaded page) a re-open of the chat on screen keeps what /live already
		// said: unknown reads as mirrored, which hides the shown transcript behind
		// a first-sync check until /live answers again (#890).
		const keepOwner = !row && state.sessionId === sessionId;
		const isRemote = keepOwner ? state.isRemote : row?.is_remote;
		const ownerDeviceName = keepOwner ? state.ownerDeviceName : row?.device_name;
		// The owner also decides whether the row's legacy id names a project here
		// (#1659); an owner not known yet is settled by /live below.
		const { project: targetProject, projectV2Id: targetV2 } = resolveSessionProject({
			projectId: projectId !== undefined ? projectId : row?.project_id,
			projectV2Id: projectV2Id !== undefined ? projectV2Id : (row?.project_v2_id ?? undefined),
			ephemeralProject: ephemeral?.project,
			ephemeralProjectV2Id: ephemeral?.projectV2Id,
			isRemote,
		});

		// Single update: set sessionId, reset + restore ephemeral state.
		// This is one _update call instead of the previous two, preventing
		// Svelte 5 double-update issues.
		//
		// IMPORTANT: Worktree state fallback uses worktreeInfo (from session list)
		// then safe defaults — NEVER s.currentValue. Using s.currentValue caused
		// worktreeDeleted to bleed between sessions (the leaving session's state
		// would infect the target session when no ephemeral cache existed).
		// Resolve title (finding S10). Server-derived values win over the ephemeral
		// cache, which is written from whatever this tab last displayed and can
		// easily hold a stale placeholder — 'New Chat' saved before the backend
		// backfilled the real title, which then flashed until /live corrected it.
		// A cached 'New Chat' is therefore treated as ABSENT, not as a value.
		//   caller-provided (sessions list / deep link) > appData row > ephemeral
		//   (unless placeholder) > 'New Chat'
		const cachedTitle =
			ephemeral?.title && ephemeral.title !== 'New Chat' ? ephemeral.title : '';
		const resolvedTitle = title || row?.title || cachedTitle || 'New Chat';

		// S2: the exact transcript this tab already holds for the target session,
		// as of its cached cursor. Spread into THIS update (below) so the switch
		// never paints an empty list first — there is no window in which the
		// surface could read the reset as a cleared conversation, and the feed
		// resumes at from_seq=lastSeq instead of replaying the whole log.
		const cachedTranscript = feedController.cachedPatch(sessionId);

		// Agent, access and Fast (#418): a real cached value or unsent pick, else
		// the row, else a placeholder marked unhydrated that /live fills. Never
		// the leaving session's agent, and never a fabricated Ask or Fast off.
		// A cache saved before a project was attached elsewhere holds a pick
		// the attach reset to Ask; the row's access wins then (#371).
		const binding = restoreComposerBinding(ephemeral, row, {
			rowPermissionWins: attachedSinceSaved(ephemeral, row),
		});

		update(s => ({
			...s,
			// The target's feed re-derives its turn, model and usage, and the
			// pending_* requests below refill its approvals.
			...sessionRuntimeReset(),
			sessionId,
			createdFromComposer: false,
			isRemote,
			ownerDeviceName,
			confirmedLocalSession: null,
			title: resolvedTitle,
			project: targetProject,
			projectV2Id: targetV2,
			// Start empty; the authoritative messages load from the SSE feed
			// (full replay from_seq=0) started below. No cache-first render —
			// showing a stale snapshot first caused a visible flash before history.
			messages: [],
			error: null,
			errorBannerHeld: null,
			// Explicit navigation supersedes any pending boot restore — the user
			// chose this session; don't leave sendMessage waiting on the old one.
			isRestoringSession: false,
			// History fetch for this target is in flight below. messages=[] is
			// transient during this window, so ChatView must not read the empty
			// state as a cleared/new conversation and flash the cleared hint for a
			// session that turns out to have messages. Cleared once the feed starts
			// (below). Unlike isRestoringSession, sendMessage ignores this.
			isLoadingSession: true,
			fastAppliesTurnId: null,
			// Words and attachments of sends withdrawn while this chat was not open.
			pendingRestorePrompt: null, pendingRestoreUploadPaths: undefined, pendingRestoreUploadReferences: undefined,
			...restoredDraftFields({}, pendingQueue.takeWithdrawnRestore(sessionId)),
			isCreatingWorktree: false,
			worktreeError: null,
			// Per-session runtime state — MUST be reset on every switch so the
			// leaving session's values never bleed into the target. These mirror
			// the resets in newChat()/defaultState(); omitting them caused e.g. the
			// previous session's profile (sessionProfileId), next-query profile
			// (currentQueryProfileId — used by queued/auto-worktree sends) and
			// stream timer to carry over until a later update happened to
			// overwrite them.
			sessionProfileId: null,
			currentQueryProfileId: null,
			profile: binding.profile,
			bindingUnhydrated: binding.bindingUnhydrated,
			bindingPicks: binding.bindingPicks,
			streamStartTime: null,
			// Background tasks are per-session and written only by the SSE feed for
			// the CURRENT session. Without this reset the leaving session's running
			// tasks (e.g. another worktree's sub-agents) stay in the shared store and
			// flash in the ActiveTasks strip until the target session's feed replays.
			activeTasks: [],
			worktreeCreateNewBranch: false,
			// Merge ephemeral state in the same update
			draft: ephemeral?.draft || '',
			scrollTop: ephemeral?.scrollTop || 0,
			// The target session's run binding: this tab's unsent pick first (the
			// user may have changed the model without sending yet), then the
			// session's own row — the server-side binding, so a session opened on
			// a second device shows the model it actually runs on. NEVER fall
			// back to s.X (the leaving session's state): that is what used to
			// cascade one session's model/effort/permission into the next.
			// The session's own row decides its lane — never the leaving session's
			// mode, and never the sidepanel's current pick. Same reasoning as the
			// run binding just below: a session opened on a second device has to
			// land in the lane it was actually created in, whatever this tab is
			// currently showing. A pre-modes row has mode NULL, which normalizes
			// to 'code'.
			mode: normalizeSessionMode(row?.mode),
			modelOverride: ephemeral?.modelOverride ?? sessionModelBinding(row),
			permissionModeOverride: normalizePermissionMode(binding.permissionModeOverride),
			effortLevelOverride: ephemeral?.effortLevelOverride ?? row?.effort ?? null,
			// What that level was shown against: the cached copy's own, or the
			// row it came from (#1609). Unknown sends no base.
			effortPin: ephemeral?.effortLevelOverride != null ? ephemeral.effortPin
				: row ? (row.effort ?? null) : ephemeral?.effortPin,
			// Cross-device hydration: the row carries the session's own fast-tier
			// pick, so a chat opened elsewhere shows the tier it actually runs on.
			fastMode: binding.fastMode,
			ultrafastMode: binding.ultrafastMode,
			workspaceProjectIds: ephemeral?.workspaceProjectIds ?? row?.workspace_project_ids ?? [],
			// Existing-chat picks are acknowledged on the worker, not unsent
			// drafts. A cache from another tab/device cannot outrank that row.
			contextWindowChoice:
				contextChoiceFromWindow(row?.context_window) ??
				ephemeral?.contextWindowChoice ??
				DEFAULT_CONTEXT_WINDOW_CHOICE,
			// The pin as the row last reported it; /live and picks refresh it.
			contextWindowPin: row ? (row.context_window ?? null) : undefined,
			// Worktree fields: ephemeral > worktreeInfo from session list > safe defaults
			worktreeIntent: ephemeral?.worktreeIntent ?? worktreeInfo?.worktreeIntent ?? 'local',
			// Compose-time only: an existing session's device is already settled
			// on its row, so a cache miss means "no pick" rather than a default.
			deviceIntent: ephemeral?.deviceIntent ?? null,
			worktreeId: ephemeral?.worktreeId ?? worktreeInfo?.worktreeId ?? null,
			worktreeBranch: ephemeral?.worktreeBranch ?? worktreeInfo?.worktreeBranch ?? '',
			worktreeBaseBranch: ephemeral?.worktreeBaseBranch ?? '',
			selectedWorktreeBranch: ephemeral?.selectedWorktreeBranch ?? null,
			worktreeMode: ephemeral?.worktreeMode ?? 'new',
			worktreeDeleted: ephemeral?.worktreeDeleted ?? worktreeInfo?.worktreeDeleted ?? false,
			queuedMessages: parkedQueue,
			queueStale: false,
			pendingPeerMessages: [],  // Populated from backend via history/queue_updated
			// A send in flight belongs to the session being LEFT (S6).
			optimisticStreaming: false,
			isHydrationSlow: false,
			historyStall: null,
			olderHistory: null,
			historyStart: null,
			historyPartial: false,
			earlierLaunches: [],
			// LAST: on a cache hit this replaces messages / isStreaming / usage /
			// the loading flags above with the cached session's own exact values.
			// On a miss it is null and the reset stands unchanged.
			...(cachedTranscript ?? {}),
		}));

		// The SSE-fed reducer is the transcript authority (full replay from_seq=0 =
		// history load). Start the feed; permissions/questions flow over legacy WS.
		if (generation !== _switchGeneration) return;
		// Keep isLoadingSession true until this feed's caught_up sentinel folds the
		// complete transcript atomically. Merely starting the fetch is not loaded.
		// Register with SyncEngine so cross-device broadcast events reach this tab.
		if (wsSend({ type: 'watch_session', session_id: sessionId })) queueHydration.watching(sessionId);
		// Request pending permissions/questions UNCONDITIONALLY (not gated on
		// streaming): a session parked on a permission/question reports
		// isStreaming=false, so gating would hide the modal until a reconnect. The
		// pending_* replies REPLACE by request_id, so re-requesting is idempotent.
		wsSend({ type: 'get_pending_permissions' });
		wsSend({ type: 'get_pending_questions' });
		feedController.start(sessionId);
		persistSession();

		// One-shot metadata snapshot: the feed carries the transcript, streaming
		// flag, tasks and usage, but NOT the lifecycle metadata. Fetch it once from
		// /live so worktree/cloud fields are correct on switch-in.
		// The session's user-message revision also comes from that snapshot, for
		// a session opened without a loaded row (deep link, Spotlight, a row
		// outside the loaded or filtered page). The claim scopes it to this visit.
		applyMetadataSnapshot(sessionId, generation, claimUserMessageRevision(sessionId));
	}

	/**
	 * Start this visit's claim on the opened session's user-message revision
	 * (`last_user_message_seq`/`_epoch`), so a question left unanswered here
	 * clears once a later user message in its log is seen (#2249). A loaded row
	 * is observed at once; the `/live` snapshot resolves the claim.
	 */
	function claimUserMessageRevision(sessionId: string): number {
		const claim = beginUserMessageRevisionSeed(sessionId);
		const row = appData.current.sessions.find((s) => s.id === sessionId);
		if (row) observeLastUserMessage(sessionId, row);
		return claim;
	}

	/**
	 * Fetch the `/live` snapshot once and fold the metadata the SSE feed does not
	 * carry into activeSession — closing the v2 metadata gap
	 * (usage totals and server-authoritative
	 * worktree/cloud fields). Never touches
	 * messages / isStreaming (the feed owns those); `activeTasks` is SEEDED from
	 * it only while the strip is still empty (see gateSnapshotPatch). Guarded on the
	 * switch generation + active sessionId so a stale response can't write into a
	 * session the user already left.
	 */
	function storedProjectOf(sessionId: string, meta: { project_id?: string | null; project_v2_id?: string | null }) {
		return { sessionId, projectV2Id: meta.project_v2_id ?? null, projectId: meta.project_id ?? null };
	}

	/** The open row-less chat's name and stored project, read again after its sessions
	 *  changed (#1725): a move to another worker can keep the shared project
	 *  under another stored id. Unconfirmed (no answer, or none naming it),
	 *  the record stops counting (no agents beat another checkout's agents)
	 *  but stays, so the next sessions change checks it again. */
	async function revalidateStoredProject(sessionId: string): Promise<string | null | undefined> {
		if (getState().sessionId !== sessionId || getState().liveStoredProject?.sessionId !== sessionId) return;
		const generation = _switchGeneration;
		const read = ++_storedProjectReads;
		const initialTitle = getState().title;
		let meta: { project_id?: string | null; project_v2_id?: string | null; profile_id?: string | null; title?: string | null } | undefined;
		try {
			const snap = await api.get<LiveSnapshot>(
				`/sessions/${encodeURIComponent(sessionId)}/live?since_update_id=0&include_messages=false&owner_fields=true`
			);
			meta = snap?.session_meta;
		} catch (e) {
			console.warn('[ActiveSession] stored project read failed:', e);
		}
		if (generation !== _switchGeneration || getState().sessionId !== sessionId) return;
		if (read <= _storedProjectApplied) return;
		_storedProjectApplied = read;
		const liveStoredProject = meta?.project_id !== undefined ? storedProjectOf(sessionId, meta)
			: { sessionId, projectV2Id: null, projectId: null, unconfirmed: true };
		// Renamed on another worker: no row says so here. Not over a title set meanwhile.
		const title = getState().title === initialTitle ? meta?.title : null;
		update(s => s.sessionId === sessionId ? { ...s, liveStoredProject, ...(title ? { title } : {}) } : s);
		if (title && title !== initialTitle) persistSession();
		return meta?.profile_id;
	}

	/**
	 * The open chat's agent was changed elsewhere. A chat with no saved mode runs
	 * in its agent's, unless the change kept the mode this viewer had there: only
	 * the worker knows, so the mode is loading until it says. A saved mode stays.
	 */
	async function refreshPermissionMode(sessionId: string) {
		const { sessionId: open, profile, permissionModeOverride, fastMode, ultrafastMode } = getState();
		if (open !== sessionId || permissionModeOverride != null) return;
		const generation = _switchGeneration;
		update(s => ({ ...s, bindingUnhydrated: { ...(s.bindingUnhydrated ?? {}), permission: true } }));
		let snap: LiveSnapshot | null;
		try {
			snap = await api.get<LiveSnapshot>(
				`/sessions/${encodeURIComponent(sessionId)}/live?since_update_id=0&include_messages=false`
			);
		} catch (e) {
			console.warn('[ActiveSession] access mode read failed:', e);
			return;
		}
		if (generation !== _switchGeneration || getState().sessionId !== sessionId) return;
		update(s => ({ ...s, ...liveComposerBindingPatch({ permission_mode: snap?.session_meta?.permission_mode ?? null }, s,
			{ profile, permissionModeOverride, fastMode, ultrafastMode }, normalizePermissionMode) }));
		persistSession();
	}

	async function applyMetadataSnapshot(sessionId: string, generation: number, revisionClaim: number | null = null) {
		const initialTitle = getState().title;
		const initialProject = getState().project;
		const initialProjectV2Id = getState().projectV2Id;
		const initialFolders = getState().workspaceProjectIds;
		const initialModel = getState().modelOverride;
		const initialEffort = getState().effortLevelOverride;
		const initialEffortPin = getState().effortPin;
		const initialContextChoice = getState().contextWindowChoice;
		const initialContextPin = getState().contextWindowPin;
		const initialSpeed = composerSpeed(getState());
		const initialBinding = {
			profile: getState().profile,
			permissionModeOverride: getState().permissionModeOverride,
			fastMode: getState().fastMode,
			ultrafastMode: getState().ultrafastMode,
		};
		let snap: LiveSnapshot | null = null;
		// Who runs the chat, as of when the answer was asked for (#1659).
		let ownerAsked = deps.ownerObservation?.() ?? 0;
		let storedProjectRead = 0;
		for (let attempt = 0; ; attempt++) {
			try {
				ownerAsked = deps.ownerObservation?.() ?? 0;
				storedProjectRead = ++_storedProjectReads;
				// `include_messages=false`: the SSE feed is the transcript authority, so
				// the message list this endpoint would otherwise build (megabytes on a
				// long session) is discarded on arrival. Asking for metadata only keeps
				// the switch-in off the transcript read path entirely.
				snap = await api.get<LiveSnapshot>(
					`/sessions/${encodeURIComponent(sessionId)}/live?since_update_id=0&include_messages=false&owner_fields=true`
				);
				break;
			} catch (e) {
				console.warn('[ActiveSession] metadata snapshot failed:', e);
				// This is the only source of a rowless session's agent, access and
				// Fast (#418), which stay loading and unsendable until it answers.
				// Retry once, while that session is still open; never guess them.
				const stillOpen = generation === _switchGeneration && getState().sessionId === sessionId;
				const bindingWaits = COMPOSER_BINDING_FIELDS.some(f => isBindingUnhydrated(getState(), f));
				if (attempt === 0 && stillOpen && bindingWaits) {
					await new Promise(resolve => setTimeout(resolve, LIVE_BINDING_RETRY_MS));
					if (generation === _switchGeneration && getState().sessionId === sessionId) continue;
					// Left while waiting: the next visit fetches its own.
				}
				if (revisionClaim !== null) finishUserMessageRevisionSeed(sessionId, revisionClaim, undefined);
				return;
			}
		}
		// The revision is server truth whether or not the session is still open,
		// so it is observed before the generation guard. Its seq/epoch decide
		// whether it answers a question, so a late snapshot cannot clear early.
		const revisionMeta = snap?.session_meta;
		if (revisionClaim !== null) finishUserMessageRevisionSeed(sessionId, revisionClaim, revisionMeta);
		else observeLastUserMessage(sessionId, revisionMeta, { snapshot: true });
		if (!snap) return;
		if (generation !== _switchGeneration) return;
		if (getState().sessionId !== sessionId) return;

		const patch: Partial<ActiveSessionState> = {};

		// Usage totals + a best-effort context gauge (input + cache tokens), so the
		// context bar shows a value before the feed's first usage event lands.
		const usage = snap.usage;
		if (usage) {
			const inTok = usage.input_tokens ?? 0;
			const cacheCreate = usage.cache_creation_tokens ?? 0;
			const cacheRead = usage.cache_read_tokens ?? 0;
			patch.totalTokensIn = inTok;
			patch.totalTokensOut = usage.output_tokens ?? 0;
			patch.totalCacheCreationTokens = cacheCreate;
			patch.totalCacheReadTokens = cacheRead;
			patch.contextUsed = inTok + cacheCreate + cacheRead;
		}

		// Reconcile the chip strip with durable truth. The switch-in reset above
		// wipes `activeTasks` (the leaving session's tasks must not flash on the
		// target), and the feed repaints it from the target's `task.updated` rows
		// — but a task that started BEFORE those rows existed, or whose log got a
		// terminal frame for a run that went on (#320), would leave genuinely
		// running work with no surface at all. `/live` reports the task
		// registry's own view, including terminal retention rows, goes to the
		// feed: a newer completion repairs a missed terminal event as well as a
		// newer start restoring a resumed task. Without a feed, only running
		// rows seed the strip.
		const snapshotTasks = snap.activeTasks ?? [];
		if (!feedController.reconcileRunningTasks(sessionId, snapshotTasks)) {
			const running = snapshotTasks.filter((t) => t?.status === 'running');
			if (running.length > 0) patch.activeTasks = running;
		}

		// A Fast change still waiting out the running turn. Not over a pick made
		// during this fetch, whose own answer speaks for itself.
		if (composerSpeed(getState()) === initialSpeed) {
			patch.fastAppliesTurnId = snap.fast_applies_turn ?? null;
		}

		const meta = snap.session_meta;
		if (meta) {
			// The page may have learned who runs the chat after this was asked
			// (a sessions refresh reporting a hand-off): that newer word stands,
			// so a late answer neither restores the old owner nor its project.
			const ownerCurrent = (deps.ownerObservation?.() ?? 0) === ownerAsked;
			const metaOwner = ownerCurrent ? meta.is_remote : undefined;
			if (metaOwner !== undefined) {
				patch.isRemote = metaOwner;
				patch.confirmedLocalSession = metaOwner ? null : sessionId;
			} else if (meta.is_remote === false && getState().isRemote === false) {
				// The newer word agrees that this worker runs it (the sidebar list
				// landing while /live was out, as on every boot restore): the
				// answer still confirms it, or a hand-off while open would hide
				// the shown transcript for an opening catch-up.
				patch.confirmedLocalSession = sessionId;
			}
			if (ownerCurrent && meta.device_name !== undefined) patch.ownerDeviceName = meta.device_name;
			// Reloads and deep links have no row to tell an archived chat apart.
			if (meta.status !== undefined) archivedChats.mark(sessionId, meta.status === 'archived');
			if (meta.is_worker !== undefined) subagentChats.mark(sessionId, meta.is_worker);
			fixedAgentChats.mark(sessionId, meta.agent_fixed === true);
			// A deep link or reload need not have a sidebar row. The persisted
			// lane is authoritative; missing fields from older workers are not.
			if (meta.mode !== undefined) {
				patch.mode = normalizeSessionMode(meta.mode);
				appMode.set(patch.mode, false);
			}
			// Deep links can open before the sidebar row arrives. Restore the
			// durable project alongside its branch, including remote-only/null IDs.
			// Do not replace a project selection made while the request was in flight.
			// An owner that changes with this answer re-resolves even then: the
			// legacy id must not outlive the owner it was valid for (#1659).
			const ownerChanges = metaOwner !== undefined && getState().isRemote !== undefined
				&& metaOwner !== getState().isRemote;
			if ((meta.project_id !== undefined || meta.project_v2_id !== undefined)
				&& (ownerChanges || (getState().project === initialProject
					&& getState().projectV2Id === initialProjectV2Id))) {
				Object.assign(patch, resolveSessionProject({
					projectId: meta.project_id,
					projectV2Id: meta.project_v2_id,
					ephemeralProject: initialProject,
					ephemeralProjectV2Id: initialProjectV2Id,
					// A reload restores the project from a saved snapshot and a
					// deep link has no row: this answer is where the owner is known.
					isRemote: metaOwner ?? getState().isRemote,
				}));
			}
			// The stored id the composer's project-agent check reads when the
			// chat has no sidebar row (#1725). Kept beside the shared id it came
			// with: a later project change makes it stop counting, not linger.
			// An answer older than one already applied describes it no longer.
			if (meta.project_id !== undefined && storedProjectRead > _storedProjectApplied) {
				_storedProjectApplied = storedProjectRead;
				patch.liveStoredProject = storedProjectOf(sessionId, meta);
			}
			// No sidebar row (hidden child/deep link), or a reload whose saved
			// binding predates hydration. Fill holes without replacing an unsent
			// selection or an edit made while this request was in flight.
			if (initialModel == null && getState().modelOverride === initialModel && meta.model !== undefined) {
				patch.modelOverride = sessionModelBinding(meta);
			}
			// Effort: fill a hole, or replace an acknowledged level another
			// device or worker has changed since (#1609). An unsent pick (shown
			// against an older saved level) stays; its base makes the worker
			// drop it if outdated. Never an edit made during this fetch. No pin
			// yet (a snapshot saved before pins existed, a deep link) is not an
			// edit: nothing says the shown level was picked, so the saved one wins.
			if (meta.effort !== undefined && getState().effortLevelOverride === initialEffort
				&& getState().effortPin === initialEffortPin
				&& (initialEffort == null || initialEffortPin === undefined || initialEffort === initialEffortPin)) {
				patch.effortLevelOverride = meta.effort;
				patch.effortPin = meta.effort ?? null;
			}
			// Reloads restore a browser snapshot before /live arrives. Replace
			// its old acknowledged window, but not a pick made during this fetch.
			const savedContextChoice = contextChoiceFromWindow(meta.context_window);
			if (savedContextChoice && getState().contextWindowChoice === initialContextChoice) {
				patch.contextWindowChoice = savedContextChoice;
			}
			// Never replace a pin a pick or an announcement set during this fetch.
			if (meta.context_window !== undefined && getState().contextWindowPin === initialContextPin) {
				patch.contextWindowPin = meta.context_window ?? null;
			}
			// An older chat may not be in the paginated session list. Hydrate its
			// folders from /live, without overwriting an edit made during the fetch.
			if (meta.workspace_project_ids && getState().workspaceProjectIds === initialFolders) {
				patch.workspaceProjectIds = meta.workspace_project_ids;
			}
			// The session's own agent, access and Fast (#418). A hidden worker or
			// deep link has no row, so this is where they become real. Server
			// truth also replaces a stale cached copy, but never an unsent pick or
			// an edit made while this request was in flight.
			Object.assign(patch, liveComposerBindingPatch(meta, getState(), initialBinding, normalizePermissionMode));
			if (meta.title) patch.title = meta.title;
			if (meta.worktree_deleted !== undefined) patch.worktreeDeleted = meta.worktree_deleted;
			if (meta.worktree_id !== undefined) patch.worktreeId = meta.worktree_id;
			if (meta.worktree_branch !== undefined && meta.worktree_branch !== null) {
				patch.worktreeBranch = meta.worktree_branch;
			}
		}

		update(s => {
			if (s.sessionId !== sessionId) return s;
			const gated = gateSnapshotPatch(patch, {
				feedOwnsUsage: feedController.hasAppliedUsage(sessionId),
				feedIsWindowed: feedController.isWindowed?.(sessionId),
				titleSetSinceAsked: s.title !== initialTitle,
				currentTaskCount: (s.activeTasks ?? []).length,
			});
			return Object.keys(gated).length > 0 ? { ...s, ...gated } : s;
		});
		// Persist any server-authoritative worktree/cloud correction.
		persistSession();
	}

	async function refreshRunningTasks(sessionId: string) {
		if (!feedController.isFeeding(sessionId)) return;
		const generation = _switchGeneration;
		let snap: LiveSnapshot | null;
		try {
			snap = await api.get<LiveSnapshot>(
				`/sessions/${encodeURIComponent(sessionId)}/live?since_update_id=0&include_messages=false`
			);
		} catch (e) {
			console.warn('[ActiveSession] running-tasks refresh failed:', e);
			return;
		}
		if (!snap || generation !== _switchGeneration || getState().sessionId !== sessionId) return;
		feedController.reconcileRunningTasks(sessionId, snap.activeTasks ?? []);
	}

	let outputTotalReads = 0;
	async function refreshOutputTotal(sessionId: string) {
		const read = ++outputTotalReads;
		let snap: LiveSnapshot | null;
		try {
			snap = await api.get<LiveSnapshot>(
				`/sessions/${encodeURIComponent(sessionId)}/live?since_update_id=0&include_messages=false`
			);
		} catch (e) {
			console.warn('[ActiveSession] output total refresh failed:', e);
			return;
		}
		const total = snap?.usage?.output_tokens;
		// Only the newest read counts, and only while part of the chat is missing:
		// a whole transcript carries its own total.
		if (read !== outputTotalReads || typeof total !== 'number' || !feedController.isWindowed?.(sessionId)) return;
		update(s => (s.sessionId === sessionId ? { ...s, totalTokensOut: total } : s));
	}

	function newChat(options?: { initialLanding?: boolean; leavingOpening?: boolean }) {
		// Words typed just before (still in the composer's save debounce) are a
		// draft too: a compose with them keeps its project below.
		flushPendingDraft();
		const state = getState();
		// Bootstrap may reconcile the new-chat surface the user is already on.
		// Only that landing preserves a popover; actual navigation still closes it.
		if (!options?.initialLanding || state.sessionId !== null) openHeaderDropdown.set(null);
		++_switchGeneration;
		const leavingSessionId = state.sessionId;
		// newChat: leaving sessionId=${leavingSessionId}

		// Tear down the active SSE feed for the session we're leaving.
		if (feedController.isFeeding()) {
			feedController.stop();
		}

		// Save ephemeral for the session we're leaving
		const leavingKey = leavingSessionId || '__new_chat__';
		sessionEphemeralCache.save(leavingKey, buildLeavingEphemeral(state, options?.leavingOpening));
		rememberLeaving(state);
		// #524: the leaving session's bubbles come back when it is re-opened.
		pendingQueue.park(leavingSessionId, state.queuedMessages);
		queueHydration.cancel();

		// Tell backend to release session lock
		if (leavingSessionId) {
			wsSend({ type: 'close_session' });
		}

		// Reset all internal state
		internal.pendingTools.clear();
		internal.awaitingNewSession = false;
		internal.worktreeCreationGeneration++;
		// NOTE: do NOT abort an in-flight autoCreateWorktree POST on nav —
		// the backend now creates the worktree + session AND kicks off the
		// first query in one request. Aborting would cancel the user's
		// intended work. The generation counter still prevents stale
		// responses from mutating the now-current session.
		internal.worktreeCreateAbort = null;

		// Restore new chat draft if one was saved earlier
		const newChatEphemeral = sessionEphemeralCache.restore('__new_chat__');
		// The editor serializes a blank composer as a nonempty Tiptap JSON string.
		// Only real content or a staged checkout pins the old execution binding.
		// So do words kept for New chat: they come back to the compose they left.
		const savedDraft = newChatEphemeral && (pendingQueue.hasKeptWords() || hasComposerDraft(newChatEphemeral.draft) || newChatEphemeral.worktreeBranch || newChatEphemeral.worktreeId)
			? newChatEphemeral : null;

		// A new session starts without a project (owner decision 2026-11-13). A
		// kept draft (typed text or a staged checkout) reopens in the project,
		// branch and worktree it was composed for: that is the compose in
		// progress, not a default. An untyped compose left to open another chat
		// starts over without one; only its worker carries over.
		const keptPlace = savedDraft && (savedDraft.project || savedDraft.projectV2Id) ? savedDraft : null;
		const mode: SessionMode = keptPlace ? 'code' : 'chat';

		// Single update: reset everything (including draft from ephemeral cache)
		update(s => ({
			...s,
			...sessionRuntimeReset(),
			sessionId: null,
			createdFromComposer: false,
			isRemote: undefined,
			ownerDeviceName: undefined,
			confirmedLocalSession: null,
			mode,
			// A fresh chat has no session to restore — cancel any pending boot
			// restore (and any in-flight openChat load) so neither window can
			// outlive the navigation into the New Chat compose screen.
			isRestoringSession: false,
			isLoadingSession: false,
			sessionProfileId: null,
			currentQueryProfileId: null,
			profile: getPersistedProfile() || s.profile,
			messages: [],
			// A send in flight belonged to the session being left (S6), and a
			// fresh compose has no hydration to be slow about (S1).
			optimisticStreaming: false,
			isHydrationSlow: false,
			historyStall: null,
			olderHistory: null,
			historyStart: null,
			historyPartial: false,
			earlierLaunches: [],
			fastAppliesTurnId: null,
			pendingRestorePrompt: null, pendingRestoreUploadPaths: undefined, pendingRestoreUploadReferences: undefined,
			error: null,
			errorBannerHeld: null,
			title: 'New Chat',
			// A fresh compose restores the complete last-used run binding. Existing
			// sessions still restore their own row/cache values in switchSession().
			modelOverride: getPersistedModel(),
			// Without a project the composer offers Ask, Auto and Bypass, so the
			// last pick carries over except Accept Edits (nothing to edit).
			permissionModeOverride: mode !== 'chat' ? getPersistedPermissionMode() : noProjectPermission(getPersistedPermissionMode()),
			effortLevelOverride: getPersistedEffort(),
			fastMode: getPersistedFastMode(),
			ultrafastMode: getPersistedUltrafastMode(),
			// A compose has no server binding to wait for.
			bindingUnhydrated: {},
			bindingPicks: {},
			workspaceProjectIds: keptPlace?.workspaceProjectIds ?? [],
			contextWindowChoice: getPersistedContextWindowChoice(),
			contextWindowPin: undefined,
			effortPin: undefined,
			queuedMessages: [],
			queueStale: false,
			pendingPeerMessages: [],
			// Clear another session's running tasks so they don't flash in the
			// ActiveTasks strip on the fresh compose screen (mirrors defaultState).
			activeTasks: [],
			draft: newChatEphemeral?.draft || '',
			scrollTop: 0,
			streamStartTime: null,
			// No project, so no checkout either: the composer offers no way to see or
			// undo one. A kept draft restores its own below.
			project: '', projectV2Id: null,
			...checkoutFields({ kind: 'off' }),
			// A restored compose keeps its explicit pick (including Local/null).
			// Otherwise use the last worker chosen, not the session being left.
			deviceIntent: newChatEphemeral ? newChatEphemeral.deviceIntent : getPersistedDeviceIntent(),
			isCreatingWorktree: false,
			worktreeError: null,
			newChatAway: savedDraft?.newChatAway === true,
		}));

		// Where the kept compose runs: project, worktree and branch. New
		// account-wide defaults must not reroute it into a different checkout.
		if (keptPlace) update(s => ({...s,
			project:keptPlace.project, projectV2Id:keptPlace.projectV2Id,
			// Git status still describes the chat being left: an unknown project
			// keeps its explicit worktree pick; only a known non-repo drops it.
			...checkoutFields(projectRejectsWorktrees(keptPlace.project, keptPlace.projectV2Id) ? { kind: 'off' } : pickOf(keptPlace), s.deviceIntent),
		}));
		// Typed text and its run binding are one draft with that place.
		if (savedDraft) update(s => ({...s,
			profile:savedDraft.profile ?? s.profile,
			modelOverride:savedDraft.modelOverride, effortLevelOverride:savedDraft.effortLevelOverride,
			permissionModeOverride:mode === 'chat' ? noProjectPermission(normalizePermissionMode(savedDraft.permissionModeOverride)) : normalizePermissionMode(savedDraft.permissionModeOverride),
			fastMode:savedDraft.fastMode ?? false,
			ultrafastMode:!!savedDraft.fastMode && savedDraft.ultrafastMode === true,
			contextWindowChoice:savedDraft.contextWindowChoice ?? DEFAULT_CONTEXT_WINDOW_CHOICE,
		}));
		// newChat complete

		// Persist immediately (not debounced)
		persistSessionImmediate();
		return { restoredDraft: savedDraft !== null };
	}

	function destroy() {
		_switchGeneration++;
		internal.worktreeCreationGeneration++;
		internal.awaitingNewSession = false;
		if (persistTimer) {
			clearTimeout(persistTimer);
			persistTimer = null;
		}
	}

	return {
		switchSession,
		refreshSessionMetadata: (sessionId: string) => applyMetadataSnapshot(sessionId, _switchGeneration),
		revalidateStoredProject,
		refreshPermissionMode,
		refreshRunningTasks,
		refreshOutputTotal,
		newChat,
		persistSession,
		loadPersistedSession,
		getPersistedProfile,
		getPersistedProject,
		getPersistedWorktreeIntent,
		projectRejectsWorktrees,
		loadSelectionFromBackend,
		saveSelectionToBackend,
		destroy,
	};
}
