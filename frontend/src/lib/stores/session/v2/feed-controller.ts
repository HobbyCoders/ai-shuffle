/**
 * Feed controller — owns the SSE-fed reducer lifecycle for the active v2 session
 * and is the SINGLE writer of `activeSession` for v2_stream sessions.
 *
 * V2 Phase 1:
 *   - `start(sessionId)` opens the SSE feed at from_seq=0 (history load; a long
 *     chat opens on its newest turns, see "Newest turns first") and folds reducer state into `activeSession` via ONE `update()` per
 *     SSE batch, coalesced on requestAnimationFrame.
 *   - `stop()` aborts the feed and resets.
 *   - It sets messages / isStreaming / activeTasks / usage on `activeSession`.
 *     `parked` is surfaced through the existing UI convention (isStreaming=false
 *     with a non-empty activeTasks strip), so no new activeSession field is added.
 *
 * Wiring: this is a module singleton. `attach()` injects
 * the private `update`/`getState` from active-session.ts once at boot; the gating
 * modules (session-switcher, ws-message-handlers) import the singleton directly.
 */

import { clearCompactRetry } from '../compact-first-retry';
import { retireSends, sendRunIn } from '../send-run';
import {
	reduce,
	reduceAll,
	parseWireEvent,
	initialState,
	reconcileRunningTasks,
	releaseMessages,
	sealState,
	type V2SessionState,
	type WireEvent,
	withLogEpoch,
} from './reducer';
import { createSseFeed, type SseFeed } from './sse-feed';
import { OLDER_SILENCE_MS, readOlderPage, type OlderPage } from './older-page';
import type { ActiveSessionState } from '../../active-session';
import type { SdkContextUsage } from '$lib/api/sessions';
import type { ChatMessage, QueuedMessage, Task } from '../../types';
import { browserPanel } from '../../browser-panel.svelte';
import { pendingQueue, reconcilePendingPeerMessages, restoredDraftFields } from '../pending-queue';
import {
	bannerRepeatsRow,
	followTurnError,
	raiseTurnError,
	unplaceTurnError,
	type TurnErrorAnchor,
} from '../turn-error-banner';
import { nameStoppedTurn, nameStopRecovery, STOP_TURN_NOT_NAMED } from '$lib/utils/not-sent-hold';
import { swarms } from '../../swarms';

/** MCP browser-tool prefix — a live `tool.use` for one auto-opens the panel. */
const BROWSER_TOOL_PREFIX = 'mcp__browser__';

// ─── Injected writer deps ─────────────────────────────────────────────────────

export interface FeedControllerDeps {
	update: (fn: (s: ActiveSessionState) => ActiveSessionState) => void;
	getState: () => ActiveSessionState;
	/** Re-read the authoritative pending question rows after a durable request
	 * event. The feed must not create cards from replayed lifecycle events: an
	 * old requested event may already be answered or expired. */
	requestPendingQuestions: () => void;
	/** Same for permission rows. A permission raised on another worker (a chat
	 * that runs there, or a subagent's relayed prompt) reaches this device only
	 * as this durable event: the live `permission_request` frame stays on the
	 * worker that raised it (#1802). */
	requestPendingPermissions: () => void;
	/** #606 item 4: drop a pending/deferred permission or pending question by
	 *  `request_id` when a durable `interaction.answered` / `interaction.expired`
	 *  event says it was resolved (possibly on another device). Wired to
	 *  activeSession.resolveInteractionByRequestId; a cheap no-op when absent. */
	resolveInteractionByRequestId: (requestId: string) => void;
	/** #1908: the server answered this session's feed with 404/403 — it no
	 *  longer exists or this viewer may not read it. Called once, after the
	 *  feed has stopped for good; the store leaves the session. */
	onSessionUnavailable?: (sessionId: string, status: number) => void;
	/** Read the session's stored output total again: turns ended, and only part
	 *  of the chat is held here. */
	refreshOutputTotal?: (sessionId: string) => void;
	/** Live activity must invalidate hints before a batched reducer fold can
	 * coalesce a continued turn's streaming transition away. Never replay history. */
	onSessionActivity?: (event: Record<string, unknown>) => void;
}

// ─── Module state ─────────────────────────────────────────────────────────────

let deps: FeedControllerDeps | null = null;
let feed: SseFeed | null = null;
let reducerState: V2SessionState = initialState();
let currentSessionId: string | null = null;
let rafHandle: number | null = null;
let timerHandle: ReturnType<typeof setTimeout> | null = null;
let pendingResyncHandle: ReturnType<typeof setTimeout> | null = null;
type InteractionKind = 'permission' | 'question';

/**
 * Delivered user messages are reported to `pendingQueue`, which owns the whole
 * question of which pending bubble survives (see that module's header).
 *
 * Two facts travel from here:
 *
 * - the `turn_id` (#588): a queued turn's `message.user` carries the same id the
 *   queue entry has (app/api/chat_ws_handler.py::_v2_queue_view: queue id ← turn
 *   id), which self-heals the drain path — it runs a queued turn WITHOUT
 *   broadcasting a clearing `queue_updated`.
 * - the content, but only for LIVE events: a message STEERED into a running turn
 *   is recorded on that turn's id, not the queued row's, so the id match cannot
 *   see it and text is the only remaining handle. Backfilled history is not an
 *   answer to anything pending now, so it is reported as non-live.
 */

// History/live boundary. While `false`, backfilled events are reduced WITHOUT
// scheduling a fold, so the whole persisted transcript paints in ONE batch on
// the `caught_up` sentinel instead of repainting per backfilled frame (which
// made the list grow one message at a time on open). Re-armed per SSE connect.
let caughtUp = false;
// Seq of the newest `turn.started` the reducer applied (-1: none this feed). A
// turn's own user message is appended with its start, so a feed already past a
// start has shown whose send began that turn (see nameRecoveryFrom).
let turnStartedSeq = -1;
// Whether catch-up has EVER completed for the current feed (across reconnects).
// `onOpen` only re-arms the batch flag on the FIRST connection. Once catch-up
// has happened, reconnect backfills (cursor = lastSeq, near-empty) keep live
// cadence; the reconnect's duplicate sentinel is harmless.
let everCaughtUp = false;
// Between `catching_up` and its `caught_up`: many rows of a caught-up chat came
// at once (its worker was away, or this one). They are batched like a backfill,
// so the open chat moves to its current state in one step, but they are news.
let bulkArrival = false;
// True when `caughtUp` was flipped by the hydration floor below rather than by a
// real `caught_up` sentinel — the server still owes us one. A frame arriving in
// this state means the backfill is flowing after all, so we RE-ENTER batch mode
// (see onEvent) instead of repainting the rest of history frame by frame.
let sentinelPending = false;
// The current session's turn-error banner, tied to its failed turn and stepped
// through every reduced event (turn-error-banner.ts). Null when no banner of
// the current session came from the socket's `error` frame.
let bannerAnchor: TurnErrorAnchor | null = null;
// A turn-named banner whose failure is not logged yet is held back for this
// long, so its transcript row can arrive and say it once (#1341). Past it the
// banner shows anyway: a stalled feed never hides a failure.
export const TURN_ERROR_ROW_GRACE_MS = 1500;
let bannerGraceTimer: ReturnType<typeof setTimeout> | null = null;
function clearBannerGrace(): void {
	if (bannerGraceTimer !== null) clearTimeout(bannerGraceTimer);
	bannerGraceTimer = null;
}
// A requested event during hydration is only a hint. Hold one dirty bit until
// the authoritative history boundary (or hydration fallback) so a long replay
// cannot issue one WS snapshot request per SSE chunk. Tracked per kind so a
// permission request never costs a question read, and the other way round.
const pendingResyncDirty = new Set<InteractionKind>();
// Events actually reduced on this feed since start(). The hydration floor keys
// off this: publishing "hydration complete" with ZERO reduced events renders an
// empty transcript, which the chat surface classifies as `cleared` — the
// "Conversation cleared" hero for a session that has messages (finding S1).
let eventsReduced = 0;
// Wall-clock start of the current hydration, for the absolute ceiling below.
let hydrationStartedAt = 0;
// Whether this hydration has already published a usable transcript (a cache hit
// publishes one synchronously in start()). When true nothing is waiting on the
// spinner, so the floor below has nothing to rescue.
let transcriptPublished = false;
// Whether the degraded "slow hydration" state has been surfaced (once per feed).
let hydrationSlow = false;
// Every start/stop advances this token. Fetch abort is asynchronous, so a
// stopped reader can still deliver an already-buffered frame; callbacks from
// that obsolete reader must never fold or complete the replacement hydration.
let feedGeneration = 0;
/** How long `isOpening` holds; after it, opening the chat again starts over. */
const OPENING_MS = 2_000;
// Set around a restart whose reader had the whole history, so the reload brings
// all of it.
let wholeHistory = false;
// The `from_seq` this feed's first connect asked for (0 = full replay, >0 = a
// cache resume). The server filter is exclusive (`seq > from_seq`), so an event
// at or below it means the log is not the one the cache was built from.
let resumeFromSeq = 0;
// Whether the feed has published `turn.usage`-derived numbers for this session.
// The `/live` REST snapshot consults this so a slow snapshot cannot overwrite
// fresher feed usage with older DB values (finding W7).
let usageApplied = false;
// Optimistic streaming latch (finding S6). The reducer is the SINGLE source of
// truth for `isStreaming`; this is the ONE sanctioned exception, covering the
// window between "user hit send / a WS `start` landed" and the feed's own
// `turn.started`. The fold ORs it in and CLEARS it the moment the reducer
// confirms a live turn, so a fold that lands between the two can no longer flip
// the indicator back to false (the turn-start stutter).
let optimisticStreaming = false;
// The worker announced a turn start (WS `start`) the feed has not shown yet: a
// genuine live turn, so retiring sends never withdraws the flip (settleRetiredSends).
let turnStartAnnounced = false;

// The task registry's running list from a `/live` snapshot that landed while
// the feed was still backfilling (#320). Applied at `caught_up`, after the
// history it must be compared against; see `reconcileRunningTasks`.
let pendingRegistryTasks: readonly Task[] | null = null;
// The newest such list this feed was given, for a history loaded later.
let lastRegistryTasks: readonly Task[] | null = null;

// ─── Newest turns first ───────────────────────────────────────────────────────
//
// A long chat opens on its newest turns: the server names the turn the load
// starts at (`window_start`) and sends the ordinary feed from there. THE RULE:
// what is on screen is always ONE fold, from a turn start to the end of the
// log. Older rows are never folded on their own and joined on, because a later
// event can change an earlier row (a rewind, a late tool result, a background
// agent ending). So the feed keeps the events of the turns it holds, and a
// page of older ones is folded together with them, from the page's first turn
// to the end, next to what is shown; the result then takes its place
// (`loadOlderPage`). Only the page itself is read from the server, so going
// back costs the same however long the chat is.

/** First seq of the turns this feed holds; null when it opened no window. */
let windowStart: number | null = null;
/** The server left out a compacted prefix and put one marker row in its place. */
let elidedPrefix = false;
/** First seq held when a prefix is missing. */
let heldFrom: number | null = null;
/** The events reduced from `heldFrom` on, while something in front is missing. */
let heldEvents: WireEvent[] = [];
/** How many of them a cached transcript stands on, so they may not change. */
let sealedEvents = 0;
/** The chats and agents started before the window, for the lists of running
 *  work that must be complete whatever the transcript shows. */
let earlierLaunches: ChatMessage[] = [];
/** When the last read of older turns failed; the reader may ask again. */
let olderFailedAt: number | null = null;
/** Scrolling asks again by itself, but not at once. */
export const OLDER_AUTO_RETRY_MS = 10_000;
/** Turns per page for a reader who needs the whole chat (the server's most). */
const WHOLE_PAGE_TURNS = 120;
/** Folding goes on in pieces of this length, so that scrolling stays smooth. */
const FOLD_SLICE_MS = 6;

interface OlderLoad {
	turns: number | undefined;
	/** Whether its request is under way, and what stops it. */
	reading: boolean;
	abort: AbortController;
	/** The page's events, once read. */
	page: OlderPage | null;
	rows: WireEvent[];
	/** The fold of `rows` and then `heldEvents`, and how many are in it. */
	state: V2SessionState;
	folded: number;
	folding: boolean;
	promise: Promise<boolean>;
	settle: (loaded: boolean) => void;
	/** Seconds the live feed has been silent while the load waits for it. */
	silent: number;
	watch: ReturnType<typeof setInterval>;
}
let older: OlderLoad | null = null;

/** Whether rows are missing in front of the ones held, so that counting from
 *  the first row is not counting from the start of the chat. */
function isPartial(): boolean {
	return windowStart !== null || elidedPrefix;
}

function olderHistory(): ActiveSessionState['olderHistory'] {
	if (older) return 'loading';
	return windowStart === null ? null : olderFailedAt !== null ? 'failed' : 'available';
}

/** Keep a reduced event for the next page's fold. A long answer arrives in
 *  thousands of pieces: joined, they fold the same. Thinking is left as it
 *  came, because the reducer breaks it where the subtype or a heading does. */
function holdEvent(ev: WireEvent): void {
	const last = heldEvents[heldEvents.length - 1];
	if (last && !older && heldEvents.length > sealedEvents && last.type === ev.type && ev.type === 'assistant.text_delta'
		&& last.turn_id === ev.turn_id && last.run_id === ev.run_id
		&& typeof last.text === 'string' && typeof ev.text === 'string') {
		heldEvents[heldEvents.length - 1] = { ...last, text: last.text + ev.text, seq: ev.seq };
	} else {
		heldEvents.push(ev);
	}
}

/** What the transcript leaves out, as `activeSession` fields. */
function coverage(): Pick<ActiveSessionState, 'olderHistory' | 'historyStart' | 'historyPartial' | 'earlierLaunches'> {
	return { olderHistory: olderHistory(), historyStart: windowStart, historyPartial: isPartial(), earlierLaunches };
}

function foldLaunches(launches: unknown): ChatMessage[] {
	if (!Array.isArray(launches)) return [];
	const events = launches.map(e => parseWireEvent(e)).filter((e): e is WireEvent => e !== null);
	return reduceAll(events).messages;
}

/** The row the server sends in place of a compacted prefix (`_boundary_frame`).
 *  Asked of the frame as it came: the marker is not a stored event, and its
 *  missing timestamp makes `parseWireEvent` drop it. */
function isElidedMarker(frame: Record<string, unknown>): boolean {
	return frame.type === 'system.compaction_boundary' && String(frame.id ?? '').startsWith('elided-');
}

/** The output total of a chat that is only partly here is the server's: a sum
 *  over the turns held misses the rest, and adding to a stored total can count
 *  an answer it already holds. */
function askOutputTotal(): void {
	if (currentSessionId && isPartial()) deps?.refreshOutputTotal?.(currentSessionId);
}

function endOlderLoad(loaded: boolean): void {
	const load = older;
	older = null;
	clearInterval(load?.watch);
	load?.abort.abort();
	load?.settle(loaded);
}

/** A load whose feed was torn down, until the end of the current task: opening
 *  the same chat again (start-up does, once its data is in) goes on with it. */
let heldLoad: { sessionId: string | null; load: OlderLoad } | null = null;

function dropHeldLoad(): void {
	const held = heldLoad;
	heldLoad = null;
	held?.load.settle(false);
}

function holdOlderLoad(): void {
	const load = older;
	if (!load) return;
	older = null;
	clearInterval(load.watch);
	load.abort.abort();
	dropHeldLoad();
	const held = (heldLoad = { sessionId: currentSessionId, load });
	setTimeout(() => { if (heldLoad === held) dropHeldLoad(); }, 0);
}

/** Ask again for what the reader asked of the feed before this one. */
function resumeHeldLoad(sessionId: string): void {
	const held = heldLoad;
	if (held?.sessionId !== sessionId) return dropHeldLoad();
	heldLoad = null;
	beginOlderLoad(held.load.turns, held.load.promise, held.load.settle);
}

/** `caught_up` starts the read, if there is more to read. */
function beginOlderLoad(turns: number | undefined, promise: Promise<boolean>, settle: (loaded: boolean) => void): OlderLoad {
	older = { turns, reading: false, abort: new AbortController(), page: null, rows: [], state: initialState(), folded: 0, folding: false, promise, settle,
		silent: 0, watch: setInterval(watchOlder, 1_000) };
	olderFailedAt = null;
	return older;
}

/** A load waits for the live feed to catch up, before its request and before
 *  the swap. Give it up when that feed says nothing for as long as a request
 *  may. Counted in ticks, so the time a phone sleeps does not count. */
function watchOlder(): void {
	if (!older) return;
	if ((caughtUp && !sentinelPending) || document.hidden) older.silent = 0;
	else if (++older.silent * 1_000 >= OLDER_SILENCE_MS) giveUpOlderLoad();
}

/** The page cannot be read: what is on screen stays, and says so. */
function giveUpOlderLoad(): void {
	olderFailedAt = Date.now();
	endOlderLoad(false);
	deps?.update((s) => (s.sessionId === currentSessionId ? { ...s, ...coverage() } : s));
}

/** Read the page in front of the turns held. */
async function readOlder(load: OlderLoad): Promise<void> {
	if (!currentSessionId || heldFrom === null || load.reading) return;
	load.reading = true;
	const page = await readOlderPage(currentSessionId, heldFrom, load.turns, load.abort.signal);
	if (older !== load) return;
	if (!page) return giveUpOlderLoad();
	load.rows = page.events.map(e => parseWireEvent(e)).filter((e): e is WireEvent => e !== null);
	load.page = page;
	void foldOlder(load);
}

/**
 * Fold `ev` into the longer history. A prompt sent from this page kept its local
 * row id when the live feed confirmed it; give the reducer that row here too,
 * so the swap does not remount it (an open rewind dialog lives in the row).
 */
function reduceOlder(state: V2SessionState, ev: WireEvent): V2SessionState {
	if (ev.type === 'message.user' && typeof ev.command_id === 'string' && ev.command_id) {
		const shown = reducerState.messages.find(m => m.role === 'user' && m.commandId === ev.command_id
			&& m.id !== ev.id && reducerState.messageOriginSeq.get(m.id) === ev.seq);
		if (shown) state = { ...state, messages: [...state.messages, { ...shown }] };
	}
	return reduce(state, ev);
}

/**
 * Fold the page and then every event the live feed has reduced since the turn
 * after it, in pieces. The last piece ends in the same task as the swap, so the
 * two folds hold exactly the same events however the live feed cut them.
 */
async function foldOlder(load: OlderLoad): Promise<void> {
	if (load.folding || !load.page) return;
	load.folding = true;
	let until = performance.now() + FOLD_SLICE_MS;
	while (load.folded < load.rows.length + heldEvents.length) {
		const at = load.folded++;
		load.state = reduceOlder(load.state, at < load.rows.length ? load.rows[at] : heldEvents[at - load.rows.length]);
		if (at % 16 || performance.now() < until) continue;
		await new Promise((resolve) => setTimeout(resolve, 0));
		if (older !== load) return;
		until = performance.now() + FOLD_SLICE_MS;
	}
	load.folding = false;
	// Still taking in a backlog: its `caught_up` goes on from here.
	if (caughtUp && !sentinelPending) adoptOlderLoad(load, load.page);
}

/** Show the longer history in place of the shorter one. */
function adoptOlderLoad(load: OlderLoad, page: OlderPage): void {
	const epoch = feed?.epoch ?? null;
	if (page.epoch !== epoch) {
		// The log was replaced under the live feed too.
		if (currentSessionId) feedController.restart(currentSessionId);
		return;
	}
	seedOptimistic();
	let state = load.state;
	const unconfirmed = reducerState.messages.filter(m => m.role === 'user' && !reducerState.messageOriginSeq.has(m.id));
	if (unconfirmed.length) state = { ...state, messages: [...state.messages, ...unconfirmed] };
	// The live feed's tasks were already held against the registry; carry that
	// over. Both calls only let the newer word on a task win.
	if (lastRegistryTasks) state = reconcileRunningTasks(state, lastRegistryTasks);
	state = reconcileRunningTasks(state, reducerState.activeTaskSummaries);
	reducerState = withLogEpoch(state, epoch);
	windowStart = heldFrom = page.start;
	elidedPrefix = false;
	heldEvents = page.start === null ? [] : load.rows.concat(heldEvents);
	earlierLaunches = foldLaunches(page.launches);
	clearInterval(load.watch);
	older = null;
	olderFailedAt = null;
	clearScheduledFlush();
	fold();
	captureTranscript();
	load.settle(true);
}

// ─── No progressive paint ─────────────────────────────────────────────────────
//
// Hydration is atomic: nothing paints until `caught_up` (or the floor below).
// An earlier interim paint published the messages reduced so far during a long
// backfill; the reader then watched the chat rebuild itself turn by turn, with
// groups folding and unfolding as history streamed past. The loading state is
// the honest view of a load in progress, so a long log keeps it until the
// sentinel and is then revealed in one step.

// ─── Hydration floor ──────────────────────────────────────────────────────────
//
// Atomic hydration (batch until `caught_up`) needs a floor: a backend that never
// emits the sentinel, or a backfill that stalls part-way, would otherwise leave
// the session on its spinner forever with sends blocked behind
// `isRestoringSession`.
//
// The floor is IDLE-based, not a deadline from connect: a long backfill is a
// steady stream of frames, each re-arming the timer. Two budgets, because the
// two silences mean different things:
//
//   - BEFORE the first frame, silence is "slow", not "stalled". `onOpen` fires
//     as soon as the response headers land, but the backend then runs its
//     backfill queries (`ensure_backfilled`, compaction lookup, paged reads)
//     before byte one. On a long session or a loaded server that gap routinely
//     exceeds a second — and folding there published an EMPTY reducer, cleared
//     `isLoadingSession`, and showed the "Conversation cleared" hero for a
//     session full of messages (S1). So a pre-first-frame timeout NEVER
//     completes hydration; it only marks the session as slow (a degraded state
//     the UI can render as "still loading") and keeps waiting.
//   - AFTER frames have arrived, silence means the stream stalled mid-backfill.
//     Publishing what was reduced is strictly better than a blank view, so the
//     old one-second idle budget still applies there.
//
// Beyond both sits an absolute ceiling: a feed that has produced nothing at all
// for that long is dead rather than slow, and holding `isRestoringSession`
// forever would block sends. Hydration is released then, but `sentinelPending`
// stays set so a late backfill re-enters batch mode instead of repainting.
//
// Releasing is NOT evidence that the chat is empty (#913). Only a completed
// response (`caught_up`) or a clear says that. A release without a single
// event therefore publishes `historyStall` ('timeout', or 'error' once the
// history request has failed), which the surface shows as a stalled load with
// Retry, never as a cleared chat. Any later hydration with data clears it.
let hydrationTimer: ReturnType<typeof setTimeout> | null = null;
/** Idle budget once frames are flowing (a stalled mid-backfill stream). */
export const CATCHUP_FALLBACK_MS = 1_000;
/** Budget before the FIRST frame of a hydration — "slow" is not "stalled". */
export const FIRST_FRAME_BUDGET_MS = 8_000;
/** Absolute ceiling on a hydration that never produced a single event. */
export const HYDRATION_CEILING_MS = 30_000;

/** Why a hydration was released without the server confirming any history. */
export type HistoryStall = 'timeout' | 'error';
// The outcome the next hydration-complete fold publishes (null: confirmed).
let historyStall: HistoryStall | null = null;

/**
 * The ceiling in effect for one hydration. UI journeys shorten it (never
 * lengthen it) with `window.__SHUFFLE_HYDRATION_CEILING_MS__` from an init
 * script, so the past-ceiling path runs in seconds instead of half a minute.
 */
function hydrationCeilingMs(): number {
	const override = typeof window === 'undefined'
		? undefined
		: (window as { __SHUFFLE_HYDRATION_CEILING_MS__?: unknown }).__SHUFFLE_HYDRATION_CEILING_MS__;
	return typeof override === 'number' && Number.isFinite(override)
		? Math.min(HYDRATION_CEILING_MS, Math.max(1_000, override))
		: HYDRATION_CEILING_MS;
}
let hydrationCeiling = HYDRATION_CEILING_MS;

function clearCatchupFallback(): void {
	if (hydrationTimer !== null) {
		clearTimeout(hydrationTimer);
		hydrationTimer = null;
	}
}

function armCatchupFallback(generation: number): void {
	clearCatchupFallback();
	// A cached resume already shows its exact transcript, settled: silence
	// before its first frame has no spinner to mark slow and no load to
	// release, so there is nothing to wait for (and a deadline that already
	// passed must never re-arm itself at 0 ms). Its rows stay; a frame that
	// arrives later arms the mid-backfill idle budget below as usual.
	if (eventsReduced === 0 && transcriptPublished) return;
	// Before the first frame, never sleep past the ceiling: checking only every
	// FIRST_FRAME_BUDGET_MS reached a 30 s ceiling at 32 s.
	const budget = eventsReduced === 0
		? Math.min(FIRST_FRAME_BUDGET_MS, Math.max(0, hydrationStartedAt + hydrationCeiling - Date.now()))
		: CATCHUP_FALLBACK_MS;
	hydrationTimer = setTimeout(() => {
		hydrationTimer = null;
		// A stop() or a replacement start() since arming owns the view now.
		if (generation !== feedGeneration) return;
		if (caughtUp) return;

		if (eventsReduced === 0) {
			// Nothing has been reduced: there is no transcript to publish, only an
			// empty one to mis-render. Stay in the loading state and say "slow".
			markHydrationSlow();
			if (!transcriptPublished && Date.now() - hydrationStartedAt >= hydrationCeiling) {
				// Dead, not slow. Release so sends stop waiting, saying the history
				// is unconfirmed; a frame arriving later re-enters batch mode via
				// `sentinelPending`.
				completeHydration(true, 'timeout');
				return;
			}
			armCatchupFallback(generation);
			return;
		}

		// Frames arrived and then the stream went quiet without a sentinel: fold
		// what we have so the view can never be stuck blank. `true` because this
		// stands in for the `caught_up` fold — the sentinel is the only other
		// thing that clears isLoadingSession / isRestoringSession, so a fallback
		// that folded messages but left those flags set would still hold the
		// spinner up and keep sendMessage waiting.
		completeHydration(true);
	}, budget);
}

/** Fold a held registry running list into the reducer (see `reconcileRunningTasks`). */
function applyPendingRegistryTasks(keep: boolean): void {
	if (!pendingRegistryTasks) return;
	reducerState = reconcileRunningTasks(reducerState, pendingRegistryTasks);
	if (!keep) pendingRegistryTasks = null;
}

/**
 * Surface the degraded "still hydrating, taking a while" state exactly once per
 * feed. Distinct from `isLoadingSession`, which stays TRUE throughout: this only
 * tells the UI that the wait is abnormal, never that it is over.
 */
function markHydrationSlow(): void {
	if (hydrationSlow || transcriptPublished || !deps) return;
	hydrationSlow = true;
	deps.update((s) =>
		s.sessionId === currentSessionId && !s.isHydrationSlow
			? { ...s, isHydrationSlow: true }
			: s
	);
}

/**
 * Declare hydration finished and publish. `premature` marks a floor-driven
 * completion (no `caught_up` seen): the sentinel is still owed, so any further
 * frame re-enters batch mode rather than repainting history one frame at a time.
 * `stall` says the release came with no event at all (see HistoryStall).
 */
function completeHydration(premature: boolean, stall: HistoryStall | null = null): void {
	historyStall = stall;
	caughtUp = true;
	everCaughtUp = true;
	sentinelPending = premature;
	clearCatchupFallback();
	// Still owed a sentinel: keep the list so `caught_up` applies it again
	// after whatever history is left.
	applyPendingRegistryTasks(premature);
	fold(true);
	// A floor-driven completion intentionally leaves sentinelPending=true, but
	// the durable rows are still authoritative now; force this one recovery read.
	schedulePendingResync(currentSessionId, feedGeneration, true);
	if (!premature) captureTranscript();
}

// ─── Transcript cache (finding S2) ────────────────────────────────────────────
//
// Switching A → B → A used to re-download and re-replay B's and A's ENTIRE event
// logs from seq 0 each way. This caches the reducer state — not the raw event
// log — per session, so a switch back folds the exact transcript synchronously
// and the feed resumes at `from_seq=lastSeq` instead of replaying from zero.
//
// WHY THIS IS EXACT, not a "stale snapshot" (the hazard that motivated removing
// cache-first rendering in session-switcher.ts):
//
//   1. `session_events` is APPEND-ONLY with a dense, monotonic per-session
//      `seq`. Even a transcript rewind is an appended `transcript.rewound`
//      event (app/core/turn_recorder.py), never a row deletion — so a resume
//      REPLAYS the rewind and the reducer truncates exactly as a full replay
//      would.
//   2. The server's backfill filter is `seq > from_seq` (app/api/events.py),
//      gap-free and duplicate-free. This is the same contract `revive()`
//      already depends on.
//   3. Therefore `reduce*(events where seq > lastSeq, cachedState)` is
//      identical to a full replay, and the cached state is exact AS OF
//      `lastSeq` — not an approximation of it.
//
// INVALIDATION RULES (all implemented below):
//
//   R1. Only a hydration completed by a REAL `caught_up` sentinel is cached. A
//       floor-driven (premature/partial) publish is never stored, so a degraded
//       load can never become the base of a future resume.
//   R2. `restart(sessionId)` drops the entry. That is the explicit "hydrate
//       from zero again" path used by reload-session (Retry) and a server reset.
//   R3. `invalidate(sessionId)` drops it on demand — for session delete, fork,
//       or any out-of-band signal that the log was rewritten. The
//       `user_session_cleared` / `user_session_deleted` WS broadcasts
//       (ws-message-handlers.ts) are the cross-device drivers: an in-place
//       clear or a delete elsewhere rewrites/removes the log WITHOUT appending
//       anything a resume cursor could see, so only this signal invalidates.
//   R4. Cursor sanity: because the server filter is exclusive, the first event
//       of a resumed connection MUST carry `seq > from_seq`. If one arrives at
//       or below the cursor, the log is not the one this entry was built from
//       (restored backup, seq reset, a fork that reused the id) — the entry is
//       dropped and the session re-hydrates from seq 0.
//   R5. Age bound: an entry older than TRANSCRIPT_CACHE_TTL_MS is ignored and
//       dropped. Belt-and-braces against anything the four rules above do not
//       model; the cost of being wrong is a full replay, i.e. today's behavior.
//   R6. Bounded memory: LRU-capped at TRANSCRIPT_CACHE_MAX sessions, storing
//       reducer state (which shares the already-rendered message objects), never
//       raw event logs.
//
// NOT invalidation cases, deliberately:
//   - COMPACTION. A fresh (`from_seq=0`) load may start after a compacted
//     prefix and synthesise a `system.compaction_boundary` marker; a resume
//     (`from_seq>0`) never elides. So a session compacted while the user was
//     away keeps the FULL transcript this tab already had, which is strictly
//     more history than a fresh load would show — not stale content.
//   - FORK. A fork mints a NEW session id and leaves the source log untouched,
//     so it lands on a different cache key.

interface CachedTranscript {
	/** Sealed reducer state, exact as of `lastSeq`. */
	state: V2SessionState;
	/** Highest event seq folded into `state` — the resume cursor. */
	lastSeq: number;
	/** Whether the feed had already published usage numbers (finding W7). */
	usageApplied: boolean;
	/** Server log epoch `lastSeq` belongs to, sent on resume so a rewritten log
	 *  answers with `reset`. Null when the server reports none (older servers):
	 *  such an entry cannot be verified on resume. */
	epoch: string | null;
	/** What `state` leaves out (see "Newest turns first"). */
	windowStart: number | null;
	elidedPrefix: boolean;
	heldFrom: number | null;
	/** The events behind `state` while something is missing in front of it: the
	 *  first `heldCount` of a list the feed may still have added to. */
	heldEvents: WireEvent[];
	heldCount: number;
	earlierLaunches: ChatMessage[];
	cachedAt: number;
}

export const TRANSCRIPT_CACHE_MAX = 8;
export const TRANSCRIPT_CACHE_TTL_MS = 30 * 60_000;

/** Insertion-ordered = LRU order (re-inserted on every read/write). */
const transcriptCache = new Map<string, CachedTranscript>();

function readCachedTranscript(sessionId: string): CachedTranscript | null {
	const entry = transcriptCache.get(sessionId);
	if (!entry) return null;
	if (Date.now() - entry.cachedAt > TRANSCRIPT_CACHE_TTL_MS) {
		transcriptCache.delete(sessionId); // R5
		return null;
	}
	// Touch for LRU.
	transcriptCache.delete(sessionId);
	transcriptCache.set(sessionId, entry);
	return entry;
}

/**
 * Store the CURRENT reducer state for the session being fed. Only ever called
 * once hydration completed on a real sentinel (R1), so a partial transcript can
 * never be cached. The state is sealed: the reducer copies on its next write
 * instead of mutating what the cache (and the rendered view) hold.
 */
function captureTranscript(): void {
	if (!currentSessionId) return;
	if (!everCaughtUp || sentinelPending) return; // R1
	// No durable event yet but rows on screen: those are local optimistic sends
	// the log does not hold, never a base to resume from. An EMPTY log that a
	// real sentinel caught up (a cleared or not-yet-used chat) is exact as of
	// seq 0, though, and is cached: a re-open of that chat IN PLACE (the
	// deep-link boot re-opens the linked chat once its row is in) then keeps
	// the settled empty view instead of running the whole load again and
	// flashing cleared → loading → cleared. It is never presented as settled to
	// a view that is not already showing it (`presentsSettled`): an empty entry
	// says nothing about what reached the log since (another device or tab,
	// mirror replication, a background delivery).
	if (reducerState.lastSeq <= 0 && reducerState.messages.length > 0) return;
	sealedEvents = heldEvents.length;
	transcriptCache.delete(currentSessionId);
	transcriptCache.set(currentSessionId, {
		state: sealState(reducerState),
		lastSeq: reducerState.lastSeq,
		usageApplied,
		epoch: feed?.epoch ?? null,
		windowStart,
		elidedPrefix,
		heldFrom,
		heldEvents,
		heldCount: heldEvents.length,
		earlierLaunches,
		cachedAt: Date.now(),
	});
	while (transcriptCache.size > TRANSCRIPT_CACHE_MAX) {
		const oldest = transcriptCache.keys().next().value; // R6
		if (oldest === undefined) break;
		transcriptCache.delete(oldest);
	}
}

/**
 * Whether a cached entry may be published as the session's settled transcript
 * (hydration complete, no loading state) before the new feed's `caught_up`.
 *
 * A non-empty entry is exact as of its cursor and the resumed feed only adds
 * to it, so it always may. An EMPTY entry (lastSeq 0) only may when the view
 * is already showing this very session settled and empty, i.e. a re-open in
 * place, which then changes nothing on screen. Opened from anywhere else, an
 * empty entry would present "Conversation cleared" for a chat that may have
 * gained messages since it was cached, and then jump to them; there it is only
 * the resume cursor and the session stays `loading` until `caught_up`.
 */
function presentsSettled(entry: CachedTranscript, sessionId: string): boolean {
	if (entry.lastSeq > 0) return true;
	const app = deps?.getState();
	return (
		!!app &&
		app.sessionId === sessionId &&
		!app.isLoadingSession &&
		!app.isRestoringSession &&
		// A stalled view is not a settled empty one (#913).
		!app.historyStall &&
		app.messages.length === 0
	);
}

// ─── Optimistic-message seeding ───────────────────────────────────────────────

// Local sends replace the app's message array. Already-inspected arrays and our
// own publications cannot contain a new optimistic row, even when reduction has
// since copied its array. Keep only the latest reference, scoped to this feed.
let seededMessages: ActiveSessionState['messages'] | null = null;

/**
 * Pull any locally-appended optimistic user messages (stamped with a `commandId`
 * by message-sender, or a plain trailing user send) into the reducer BEFORE the
 * next event is reduced, so `message.user`'s reconcile can replace them in place
 * (keeping the id → no Svelte remount) instead of appending a duplicate.
 *
 * Idempotent: a message already present in the reducer (by id, or already
 * reconciled by command_id) is not re-seeded. During a fresh switch-in
 * (activeSession.messages == []) this is a no-op.
 */
function seedOptimistic(): void {
	if (!deps) return;
	const app = deps.getState();
	if (app.sessionId !== currentSessionId || app.messages === seededMessages) return;
	const previousMessages = seededMessages;
	seededMessages = app.messages;
	// Runs for a new local array, so it must not be O(user rows x
	// reducer rows): index the reducer's ids/command ids once per call (#1282).
	let knownIds: Set<string> | null = null;
	let knownCommandIds: Set<string> | null = null;
	for (let i = 0; i < app.messages.length; i++) {
		const m = app.messages[i];
		if (m.role !== 'user') continue;
		if (!knownIds || !knownCommandIds) {
			// A local append also carries the last published rows. They are not
			// new sends, even if a pending rewind removed them from the reducer.
			knownIds = new Set(previousMessages?.map(m => m.id));
			knownCommandIds = new Set();
			for (const r of reducerState.messages) {
				knownIds.add(r.id);
				if (r.commandId) knownCommandIds.add(r.commandId);
			}
		}
		const known = knownIds.has(m.id) || (!!m.commandId && knownCommandIds.has(m.commandId));
		if (!known) {
			knownIds.add(m.id);
			if (m.commandId) knownCommandIds.add(m.commandId);
			reducerState = {
				...reducerState,
				messages: [...reducerState.messages, { ...m }],
			};
			// Preserve the echo after a Stop timeout without reviving its withdrawn
			// latch. A still-pending send declares its streaming intent in the app;
			// the reducer remains authoritative once `turn.started` lands (S6).
			if (app.isStreaming || app.optimisticStreaming) optimisticStreaming = true;
		}
	}
}

/** The feed's durable record of this page's send `command`, if it has shown one. */
function receiptFor(command: string) {
	return reducerState.messages.find(m => m.commandId === command && reducerState.messageOriginSeq.has(m.id));
}

/** The turn of the first of a waiting Stop's sends the feed has receipted; undefined without sends. */
function turnOfPressedSends(pressedOn: string[] | null | undefined): string | null | undefined {
	if (!pressedOn?.length) return undefined;
	for (const command of pressedOn) {
		const turn = receiptFor(command)?.turnId;
		if (turn) return turn;
	}
	return null;
}

/**
 * THE RULE: a timed-out Stop's recovery covers exactly one turn, the turn of the
 * send Stop was pressed on. Any other turn ends it. (Which send is chosen in
 * stopGeneration; with no send of the page's own it is the turn the page was
 * already showing, so the next live turn names it.)
 *
 * An unnamed recovery waits for that send's receipt; only the send's own command
 * id counts, since a message with the same text can claim the optimistic row. A
 * turn's own user message is appended together with its start, so:
 * - a live turn the feed has shown past its start without that receipt was begun
 *   by someone else (another device, a wake): the recovery ends, and that turn's
 *   rows keep their normal hold (#1114). Until a caught-up fold, a live turn may
 *   still be replayed history, so nothing is decided then;
 * - a turn ending after the Stop without that receipt was not this send's either.
 *   History the feed showed before the Stop (`stopTimedOutAfterSeq`, pinned at the
 *   first caught-up fold when Stop was pressed mid-replay) names nothing.
 */
function nameRecoveryFrom(
	s: Pick<ActiveSessionState, 'stopTimedOutTurnId' | 'stopTimedOutCommandId' | 'stopTimedOutAfterSeq'>,
	turnId: string | null,
	ended = false
): string | null {
	const timedOut = s.stopTimedOutTurnId;
	if (timedOut !== STOP_TURN_NOT_NAMED) return nameStopRecovery(timedOut, turnId);
	const after = s.stopTimedOutAfterSeq;
	if (after != null && reducerState.lastSeq <= after) return timedOut;
	const command = s.stopTimedOutCommandId;
	if (!command) return nameStopRecovery(timedOut, turnId);
	const receipt = receiptFor(command);
	if (receipt) return receipt.turnId || turnId || timedOut;
	if (!turnId) return timedOut;
	if (ended) return after != null ? null : timedOut;
	return caughtUp && reducerState.lastSeq > turnStartedSeq ? null : timedOut;
}

/** Pins where an unnamed recovery's "after the Stop" begins once the feed has caught up. */
function pinRecoveryAfter(s: Pick<ActiveSessionState, 'stopTimedOutTurnId' | 'stopTimedOutAfterSeq'>): number | null | undefined {
	return s.stopTimedOutTurnId === STOP_TURN_NOT_NAMED && s.stopTimedOutAfterSeq == null && caughtUp
		? reducerState.lastSeq
		: s.stopTimedOutAfterSeq;
}

// ─── Fold reducer state → activeSession (rAF-coalesced) ───────────────────────

function deriveActiveTasks(summaries: Task[]): Task[] {
	// Only currently-running tasks drive the strip / parked indicator
	// (activeTasks contract: running work only).
	return summaries.filter((t) => t.status === 'running');
}

function deriveUsageFields(usage: Record<string, unknown> | null): Partial<ActiveSessionState> {
	if (!usage) return {};
	const num = (k: string): number | undefined =>
		typeof usage[k] === 'number' ? (usage[k] as number) : undefined;
	const inTok = num('input_tokens');
	const cacheCreate = num('cache_creation_input_tokens');
	const cacheRead = num('cache_read_input_tokens');
	// Best-effort context gauge: prefer an explicit field, else sum the input +
	// cache tokens. (The backend `turn.usage` payload shape is not finalized in
	// Phase 1 — see the design §3 note; this maps the conventional Anthropic
	// usage keys and degrades gracefully when absent.)
	const contextUsed =
		num('context_used') ??
		num('context_tokens') ??
		(inTok != null ? inTok + (cacheCreate ?? 0) + (cacheRead ?? 0) : undefined);
	const contextMax = num('context_window') ?? num('context_max');

	const patch: Partial<ActiveSessionState> = {};
	if (inTok != null) patch.totalTokensIn = inTok;
	if (cacheCreate != null) patch.totalCacheCreationTokens = cacheCreate;
	if (cacheRead != null) patch.totalCacheReadTokens = cacheRead;
	if (contextUsed != null) patch.contextUsed = contextUsed;
	if (contextMax != null) patch.contextMax = contextMax;
	return patch;
}

/**
 * Drop pending messages the transcript has since answered. Preserves the array
 * identity when nothing changed so the fold stays a no-op for the common case.
 */
function reconcileQueuedMessages(queued: QueuedMessage[]): QueuedMessage[] {
	if (queued.length === 0) return queued;
	return pendingQueue.reconcile(currentSessionId, queued);
}

/**
 * The patch a reducer state publishes into `activeSession`. Shared by the live
 * fold and by `cachedPatch()` (which primes a switch-in from the transcript
 * cache in the switcher's SINGLE update, so there is no empty flash between the
 * reset and the first fold).
 *
 * `isStreaming` is computed here and NOWHERE else: the reducer's value OR the
 * optimistic latch (S6). `optimisticStreaming` is cleared as soon as the reducer
 * confirms a live turn, which is what stops a fold landing between a WS `start`
 * and `turn.started` from flipping the indicator back to false.
 */
function transcriptPatch(
	rs: V2SessionState,
	opts: {
		hydrationComplete: boolean; appOptimistic: boolean; historyStall?: HistoryStall | null;
		coverage: ReturnType<typeof coverage>;
	}
): Partial<ActiveSessionState> {
	const optimistic = optimisticStreaming || opts.appOptimistic;
	const usagePatch = deriveUsageFields(rs.usage);
	// The Output row is a session total: sum completed turns, never the latest
	// per-call `turn.usage` output. Until a turn completes on this feed the
	// value from `/live` (the stored session total) stays in place. The sum over
	// a window is not the session's, so there `/live` keeps the field too.
	if (!opts.coverage.historyPartial && (rs.outputTokensTotal ?? 0) > 0) usagePatch.totalTokensOut = rs.outputTokensTotal;
	return {
		// Released: the array leaves the reducer here, so the next append copies
		// instead of mutating what the view now holds (reducer.ts ownership).
		messages: releaseMessages(rs),
		isStreaming: rs.isStreaming || optimistic,
		optimisticStreaming: rs.isStreaming ? false : optimistic,
		liveTurnId: rs.liveTurnId,
		liveThoughtId: rs.openThinkingId,
		turnParked: rs.parked,
		cancelledPeerTurnIds: rs.cancelledPeerTurnIds,
		liveModel: rs.liveModel,
		liveRequestedModel: rs.liveRequestedModel,
		liveProvider: rs.liveProvider,
		liveRerouted: rs.liveRerouted,
		liveRerouteReason: rs.liveRerouteReason,
		liveCompaction: rs.compaction ?? null,
		activeTasks: deriveActiveTasks(rs.activeTaskSummaries),
		// Passed through with the same "extra fields may be present" contract the
		// /context-usage fetch uses; the mapper is what validates it.
		liveContextUsage: (rs.contextUsage as SdkContextUsage | null) ?? null,
		...opts.coverage,
		...(opts.hydrationComplete
			? {
					isLoadingSession: false,
					isRestoringSession: false,
					isHydrationSlow: false,
					historyStall: opts.historyStall ?? null,
				}
			: {}),
		...usagePatch,
	};
}

function fold(hydrationComplete = false): void {
	if (!deps) return;
	// Guard against a session switch that landed mid-batch.
	if (deps.getState().sessionId !== currentSessionId) return;
	// A local send can land after the last event (or even after a flush was
	// scheduled). Every publication must adopt it, including an empty caught_up
	// or hydration fallback, not just folds preceded by event reduction.
	seedOptimistic();
	hiddenStreamDirty = false;
	const patch = transcriptPatch(reducerState, {
		hydrationComplete,
		appOptimistic: deps.getState().optimisticStreaming === true,
		historyStall,
		coverage: coverage(),
	});
	// The reducer confirmed a live turn — the optimistic flip has served its
	// purpose and must not survive into the next turn boundary.
	if (reducerState.isStreaming) { optimisticStreaming = false; turnStartAnnounced = false; }
	// W7: from the first fold that carries `turn.usage`-derived numbers, the feed
	// owns the usage fields and a late `/live` snapshot must not overwrite them.
	// Set HERE, not in transcriptPatch, so a mere cache peek for another session
	// can never claim ownership on the fed session's behalf.
	if (reducerState.usage !== null) usageApplied = true;
	if (hydrationComplete) transcriptPublished = true;
	// Every published row already belongs to the reducer; do not re-index it
	// before the next event. Only a subsequent local array needs seeding.
	seededMessages = patch.messages ?? null;
	const anchor = bannerAnchor;
	// The rows this update publishes may now retire their bubbles, in this same update.
	pendingQueue.published(currentSessionId);
	deps.update((s) => {
		if (s.sessionId !== currentSessionId) return s;
		// A failed turn's banner leaves once the log has moved past that
		// failure: rewound away, or followed by a turn that finished cleanly.
		const outlived = anchor?.outlived === true && s.error === anchor.message;
		// Once the failure is logged, the banner steps aside exactly when the
		// failed turn's own error row says the same words (#1341).
		const held = !outlived && anchor?.failure && s.error === anchor.message
			? (bannerRepeatsRow(anchor, reducerState) ? anchor.message : null)
			: undefined;
		return {
			...s,
			...patch,
			stopRequestedTurnId: nameStoppedTurn(s.stopRequestedTurnId, reducerState.liveTurnId, patch.isStreaming === true,
				turnOfPressedSends(s.stopRequestedPressedOn)),
			stopTimedOutTurnId: nameRecoveryFrom(s, reducerState.liveTurnId),
			stopTimedOutAfterSeq: pinRecoveryAfter(s),
			queuedMessages: reconcileQueuedMessages(s.queuedMessages),
			pendingPeerMessages: reconcilePendingPeerMessages(s.pendingPeerMessages ?? [], patch.messages ?? s.messages),
			...(outlived ? { error: null, forkOfferSessionId: null } : {}),
			...(held !== undefined && held !== (s.errorBannerHeld ?? null) ? { errorBannerHeld: held } : {}),
		};
	});
	// Done with, or the banner it was taken for is gone (sent, dismissed,
	// replaced): nothing is left to follow.
	if (anchor && bannerAnchor === anchor && (anchor.outlived || deps.getState().error !== anchor.message)) {
		bannerAnchor = null;
		clearBannerGrace();
		// A hold outlives its banner only to hide a later, unrelated identical error.
		deps.update(s => (s.sessionId === currentSessionId && s.errorBannerHeld ? { ...s, errorBannerHeld: null } : s));
	}
}

// ─── Flush scheduling ─────────────────────────────────────────────────────────
//
// Two cadences, because two kinds of event have different latency needs:
//
//   - STREAMING deltas are throttled to one fold per STREAM_FOLD_MS. Nobody can
//     read text repainting at 60fps, and a per-frame fold re-renders the whole
//     subscriber graph; halving that is most of the win on a weak machine.
//   - EVERYTHING ELSE keeps the original rAF + 250ms cadence, so a permission
//     prompt, a tool result or a turn ending still appears on the next frame.
//     A non-streaming event arriving while a throttled fold is pending UPGRADES
//     the pending schedule instead of waiting out the throttle.
//
// The 250ms timer exists because browsers pause rAF in hidden or fully-occluded
// tabs: lifecycle/permission updates must still reach non-rendering subscribers.
// Streaming-only publication is deferred while hidden, without pausing SSE intake
// or reduction, and catches up once on visibility. No event buffer is retained.
export const STREAM_FOLD_MS = 50;
const THROTTLED_EVENT_TYPES = new Set([
	'assistant.text_delta',
	'assistant.thinking_delta',
	'subagent.progress',
]);

type FlushMode = 'none' | 'throttled' | 'immediate';
let scheduledMode: FlushMode = 'none';
let lastFoldAt = 0;
let hiddenStreamDirty = false;

function isHidden(): boolean {
	return typeof document !== 'undefined' && document.hidden;
}

function onVisibilityChange(): void {
	if (isHidden()) {
		if (scheduledMode === 'throttled') {
			clearScheduledFlush();
			hiddenStreamDirty = true;
		}
	} else if (hiddenStreamDirty) {
		scheduleFlush('throttled');
	}
}

function clearScheduledFlush(): void {
	if (rafHandle !== null && typeof cancelAnimationFrame !== 'undefined') {
		cancelAnimationFrame(rafHandle);
	}
	if (timerHandle !== null) {
		clearTimeout(timerHandle);
	}
	rafHandle = null;
	timerHandle = null;
	scheduledMode = 'none';
}

function scheduleFlush(mode: Exclude<FlushMode, 'none'>): void {
	if (mode === 'throttled' && isHidden()) {
		hiddenStreamDirty = true;
		return;
	}
	// An immediate schedule already covers anything a throttled one would do.
	if (scheduledMode === 'immediate') return;
	if (scheduledMode === mode) return;
	// throttled → immediate: cancel the throttle and reschedule at once.
	if (scheduledMode === 'throttled') clearScheduledFlush();

	const run = () => {
		// Whichever timer fired first wins the race: cancel the loser (rAF or
		// timeout) and clear the coalescing latch so the next batch can schedule
		// a fresh flush. This makes `run` execute exactly once per schedule even
		// when both handles are pending.
		clearScheduledFlush();
		// Visibility can change before its event is dispatched (or while a
		// callback is already queued), so check at execution as well.
		if (mode === 'throttled' && isHidden()) {
			hiddenStreamDirty = true;
			return;
		}
		lastFoldAt = Date.now();
		fold();
	};

	scheduledMode = mode;
	if (mode === 'throttled') {
		// Clamped both ways: a clock that jumped backwards (or a fold clock left
		// over from another feed) must never stretch the throttle window.
		const elapsed = Date.now() - lastFoldAt;
		const wait = elapsed < 0 || elapsed >= STREAM_FOLD_MS ? 0 : STREAM_FOLD_MS - elapsed;
		timerHandle = setTimeout(run, wait);
		return;
	}
	if (typeof requestAnimationFrame !== 'undefined') {
		rafHandle = requestAnimationFrame(run);
	}
	timerHandle = setTimeout(run, 250);
}

// ─── Public API ───────────────────────────────────────────────────────────────

/**
 * The ONLY sanctioned way to flip `isStreaming` on from outside the fold
 * (finding S6). Spread into an `activeSession` update when the user has just
 * sent — or a WS `start` has landed — and the event feed has not yet reported
 * `turn.started`.
 *
 * `isStreaming` here is not a competing opinion: it is exactly what the next
 * fold computes for this state (`reducer.isStreaming || optimisticStreaming`),
 * written locally so the indicator does not wait for a fold that may not be
 * imminent (a brand-new chat has no feed yet). The fold then CLEARS
 * `optimisticStreaming` the moment the reducer confirms the turn — which is
 * what stops the flip-flop that made the indicator stutter at turn start.
 */
export const OPTIMISTIC_STREAMING_ON = {
	isStreaming: true,
	optimisticStreaming: true,
} as const;

export interface FeedController {
	/** Inject the active-session writer. Call once at boot. */
	attach: (d: FeedControllerDeps) => void;
	/**
	 * Begin feeding a v2 session. Idempotent for the session already feeding.
	 *
	 * Resumes from the transcript cache when one is held for this session: the
	 * cached (exact) state is folded synchronously — no spinner, no empty flash —
	 * and the SSE feed opens at `from_seq=lastSeq` instead of replaying the whole
	 * log. Falls back to a full `from_seq=0` replay on a cache miss.
	 */
	start: (sessionId: string) => void;
	/** Explicitly discard reducer state AND the cached transcript, and hydrate
	 *  this session again from seq 0 (reload-session path; a rewind needs none). */
	restart: (sessionId: string) => void;
	/**
	 * Nudge a possibly-half-open feed: abort the reader and reconnect at the
	 * cursor (from_seq=lastSeq). Unlike start(), this keeps the reducer state —
	 * no teardown, no full re-backfill, no transcript repaint (#637) — and the
	 * resume is gap/duplicate-free (server filter is `seq > from_seq`). Call it
	 * when an out-of-band signal says the network just changed (e.g. the chat WS
	 * reconnected) while isFeeding() is true. No-op unless feeding (optionally:
	 * this specific session).
	 */
	revive: (sessionId?: string) => void;
	/** Abort the feed and reset (caching the current transcript for resume). */
	stop: () => void;
	/**
	 * Bring in the page of turns before the ones a long chat holds, in one step.
	 * Resolves true once they are in the transcript (at once when nothing is
	 * missing), false when the chat was left first or the page could not be
	 * read. Calls while it runs share that load; it retries by itself.
	 * `automatic`: scrolling asked, which does not repeat a failure at once.
	 */
	loadOlderPage: (sessionId: string | null, options?: { automatic?: boolean; turns?: number }) => Promise<boolean>;
	/** The same, page after page, until every turn is in the transcript. */
	loadFullHistory: (sessionId: string | null) => Promise<boolean>;
	/** Whether this session's transcript holds only its newest turns, so sums
	 *  over it are not the session's. */
	isWindowed?: (sessionId: string) => boolean;
	/** This session's feed was opened moments ago and its history is still on its
	 *  way, so opening the chat again needs no second request. */
	isOpening?: (sessionId: string) => boolean;
	/** True when currently feeding (optionally: feeding this specific session). */
	isFeeding: (sessionId?: string) => boolean;
	/** This worker's prompt rows changed (a peer's question or approval was
	 *  applied, answered or removed): re-read both kinds for the chat being
	 *  fed. The `interaction.requested` event and its row sync separately, so
	 *  the read that event triggers can run before the row exists here; this
	 *  is the read that follows the row. No-op unless feeding. */
	resyncPending: () => void;
	/** The socket raised an `error` banner for this session: tie it to its
	 *  failed turn (`turnId` from the frame, or null) so the feed clears it once
	 *  the log moves past that failure (turn-error-banner.ts). 'outlived' when
	 *  the frame names a turn whose failure is already behind the log: show
	 *  nothing. 'shown' otherwise, including when this session is not fed. */
	raiseTurnError: (sessionId: string, message: string, turnId: string | null) => 'shown' | 'outlived';

	// ── Transcript cache (S2) ──────────────────────────────────────
	/**
	 * The `activeSession` patch that a cached transcript would publish for this
	 * session, or null when nothing is cached (or only an empty log is, and the
	 * view is not already showing this session settled: presentsSettled). Lets
	 * the session-switcher prime
	 * its SINGLE switch-in update with the real transcript, so the reset never
	 * paints an empty list first. Peek only — `start()` adopts the same entry.
	 */
	cachedPatch: (sessionId: string) => Partial<ActiveSessionState> | null;
	/** Whether a resumable transcript is held for this session. */
	hasCachedTranscript: (sessionId: string) => boolean;
	/** Drop one session's cached transcript (delete / fork / out-of-band
	 *  rewrite), or the whole cache when called with no argument. */
	invalidate: (sessionId?: string) => void;
	/** Drop only cached transcripts without a server log epoch. Entries with one
	 *  are checked by the server when they resume (a rewritten log answers with
	 *  `reset`), so a missed out-of-band signal cannot leave them stale. */
	invalidateUnverified: () => void;
	/** Whether the feed for this session knows its server log epoch, so a
	 *  `revive()` resume is checked against a rewritten log. False on servers
	 *  that report none, and before the first `caught_up` of a fresh load. */
	hasLogEpoch: (sessionId: string) => boolean;

	// ── Field ownership (W7) ───────────────────────────────────────
	/**
	 * Whether the feed has already published `turn.usage`-derived numbers for
	 * this session. The `/live` REST snapshot must not overwrite those with
	 * older DB values when it lands late.
	 */
	hasAppliedUsage: (sessionId: string) => boolean;

	/**
	 * Reconcile the running strip with the task registry's running list (the
	 * `/live` snapshot's `activeTasks`). Returns false when this session is not
	 * the one being fed, so the caller can fall back to seeding the strip.
	 * While the feed is still backfilling the list is held until `caught_up`,
	 * so older history cannot override it; see `reconcileRunningTasks` (#320).
	 */
	reconcileRunningTasks: (sessionId: string, tasks: readonly Task[]) => boolean;

	/** The reducer's own current `isStreaming` for a session (false when it is
	 *  not the session being fed). Lets a caller that must withdraw an optimistic
	 *  flip restore the authoritative value instead of guessing `false` and
	 *  killing the indicator for a turn that is genuinely live. */
	isReducerStreaming: (sessionId: string | null) => boolean;
	/** The last event seq the reducer has applied for this session, once it has
	 *  caught up (null while it replays history or feeds another session). */
	reducerSeq?: (sessionId: string | null) => number | null;
	/** Whether the feed for this session has shown the durable receipt of send `commandId`. */
	hasReceipt?: (sessionId: string | null, commandId: string) => boolean;

	// ── Optimistic streaming (S6) ──────────────────────────────────
	/**
	 * Declare that a send is in flight for this session before the server has
	 * confirmed a turn. The fold ORs this into `isStreaming` and clears it as
	 * soon as the reducer reports a live turn — the sanctioned alternative to
	 * writing `isStreaming` directly from anywhere but the reducer.
	 */
	noteOptimisticSend: (sessionId: string | null) => void;
	/** Retract a refused local command from the reducer/cache and both optimistic latches. */
	retractOptimisticSend: (sessionId: string | null, commandId: string) => string | null;
	/** Withdraw the optimistic flip (send failed, stop confirmed, turn settled). */
	clearOptimisticSend: (sessionId: string | null) => void;
	/** After sends left the run: withdraws the optimistic flip if none is still waiting to run. */
	settleRetiredSends: (sessionId: string | null) => void;
	/** The worker's WS `start`: a turn is live even before the feed shows it. */
	noteTurnStart: (sessionId: string | null) => void;
}

/** Reset every per-feed flag. Shared by start() and teardown(). */
function resetFeedFlags(): void {
	caughtUp = false;
	everCaughtUp = false;
	bulkArrival = false;
	sentinelPending = false;
	bannerAnchor = null;
	clearBannerGrace();
	pendingResyncDirty.clear();
	eventsReduced = 0;
	transcriptPublished = false;
	hydrationSlow = false;
	historyStall = null;
	usageApplied = false;
	resumeFromSeq = 0;
	pendingRegistryTasks = null;
	lastRegistryTasks = null;
	windowStart = null;
	elidedPrefix = false;
	heldFrom = null;
	heldEvents = [];
	sealedEvents = 0;
	earlierLaunches = [];
	olderFailedAt = null;
}

/**
 * Tear the feed down. `capture` stores the current transcript for a later
 * resume; the restart path passes false because it is explicitly discarding it.
 */
function teardown(capture: boolean): void {
	if (capture) {
		// A send echoed since the last fold is on screen but not yet in the
		// reducer. Adopt it while the leaving chat is still the app's, or the
		// switch back restores the chat one message short (#1142). A refusal
		// that lands later retracts it from the cache (retractOptimisticSend).
		seedOptimistic();
		captureTranscript();
	}
	feedGeneration++;
	holdOlderLoad();
	if (feed) {
		feed.stop();
		feed = null;
	}
	clearScheduledFlush();
	if (typeof document !== 'undefined') {
		document.removeEventListener('visibilitychange', onVisibilityChange);
	}
	hiddenStreamDirty = false;
	clearCatchupFallback();
	if (pendingResyncHandle !== null) {
		clearTimeout(pendingResyncHandle);
		pendingResyncHandle = null;
	}
	// The fold clock belongs to a feed, not to the module: a fresh feed must not
	// inherit the previous session's throttle window.
	lastFoldAt = 0;
	resetFeedFlags();
	optimisticStreaming = false;
	turnStartAnnounced = false;
	currentSessionId = null;
	seededMessages = null;
	reducerState = initialState();
	turnStartedSeq = -1;
	pendingQueue.reset(null);
}

/**
 * A durable requested event is a recovery hint, not a card payload. Coalesce
 * bursts (and replayed history) into one authoritative WS snapshot per kind so
 * a late event cannot resurrect a prompt that has already been answered/expired.
 */
function schedulePendingResync(sessionId: string | null, generation: number, force = false): void {
	if (!sessionId || pendingResyncDirty.size === 0) return;
	if (!force && (!caughtUp || sentinelPending)) return;
	if (pendingResyncHandle !== null) return;
	pendingResyncHandle = setTimeout(() => {
		pendingResyncHandle = null;
		if (generation !== feedGeneration || currentSessionId !== sessionId) return;
		const kinds = [...pendingResyncDirty];
		pendingResyncDirty.clear();
		if (kinds.includes('permission')) deps?.requestPendingPermissions();
		if (kinds.includes('question')) deps?.requestPendingQuestions();
	}, 0);
}

/** Load the session again from the log, all of it when `whole`. */
function reopen(sessionId: string, whole: boolean): void {
	if (!deps) return;
	// Re-hydration replaces history, not a local send the log has not
	// confirmed yet. A new mirror may still have an empty log at its
	// opening checkpoint; dropping its echo here centres the composer
	// until replication delivers message.user. Origin seqs distinguish
	// pending echoes from confirmed rows (even ones with a user-* id).
	seedOptimistic();
	const pending = currentSessionId === sessionId
		? reducerState.messages.filter(m => m.role === 'user' && !reducerState.messageOriginSeq.has(m.id))
		: [];
	// R2: an explicit re-hydration invalidates the cached transcript — the
	// caller is saying the state it was built from is no longer trustworthy.
	transcriptCache.delete(sessionId);
	deps.update((s) =>
		s.sessionId === sessionId
			? { ...s, messages: pending, isLoadingSession: true, isHydrationSlow: false, historyStall: null }
			: s
	);
	// The banner outlives the replaced log; it finds its failure in the new one.
	const anchor = currentSessionId === sessionId && bannerAnchor ? unplaceTurnError(bannerAnchor) : null;
	wholeHistory = whole;
	teardown(false);
	feedController.start(sessionId);
	wholeHistory = false;
	if (currentSessionId === sessionId) bannerAnchor = anchor;
}

export const feedController: FeedController = {
	attach(d: FeedControllerDeps) {
		deps = d;
	},

	start(sessionId: string) {
		if (!deps) {
			console.warn('[feedController] start() before attach() — ignoring');
			return;
		}
		// Lifecycle signals for one session can arrive through the switcher, WS
		// start/session_created, and reconnect watchdog. They all mean "ensure a
		// feed exists", not "throw away hydration and replay from zero again".
		if (feed !== null && currentSessionId === sessionId) return;
		teardown(true);
		const generation = ++feedGeneration;
		currentSessionId = sessionId;
		if (typeof document !== 'undefined') {
			document.addEventListener('visibilitychange', onVisibilityChange);
		}
		resetFeedFlags();
		// A held banner belongs to the feed that took it. That feed's anchor and
		// grace timer are gone, so nothing here would ever release the hold: the
		// banner shows again, and a fold hides it once this feed has published
		// the failed turn's row (a restart keeps the anchor for that) (#1341).
		if (deps?.getState().errorBannerHeld) deps.update(s => ({ ...s, errorBannerHeld: null }));
		hydrationStartedAt = Date.now();
		hydrationCeiling = hydrationCeilingMs();

		// S2: resume from the cached transcript when we hold one. Read whether it
		// may be shown as settled BEFORE anything below touches the app state.
		const cached = readCachedTranscript(sessionId);
		const settledFromCache = cached !== null && presentsSettled(cached, sessionId);
		reducerState = cached ? cached.state : initialState();
		turnStartedSeq = -1;
		resumeFromSeq = cached ? cached.lastSeq : 0;
		usageApplied = cached ? cached.usageApplied : false;
		windowStart = cached ? cached.windowStart : null;
		elidedPrefix = cached ? cached.elidedPrefix : false;
		heldFrom = cached ? cached.heldFrom : null;
		heldEvents = cached ? cached.heldEvents.slice(0, cached.heldCount) : [];
		sealedEvents = heldEvents.length;
		earlierLaunches = cached ? cached.earlierLaunches : [];
		resumeHeldLoad(sessionId);

		pendingQueue.reset(sessionId);
		feed = createSseFeed(sessionId, {
			fromSeq: resumeFromSeq,
			epoch: cached ? cached.epoch : null,
			tail: !wholeHistory,
			full: wholeHistory,
			onOpen: () => {
				if (generation !== feedGeneration) return;
				swarms.refreshKnown(sessionId);
				// Initial hydration remains atomic until the backend's `caught_up`
				// sentinel, floored by the idle fallback. Reconnects after that
				// point resume at lastSeq and keep live cadence; they never reset
				// the reducer, and must not re-batch live events behind the timer.
				if (!everCaughtUp) {
					caughtUp = false;
					armCatchupFallback(generation);
				}
			},
			onEvent: (e) => {
				// Rendered assistant texts carry the log epoch their seq belongs to
				// (#2249). The feed learns it at `caught_up` (or, for an empty log,
				// from the first row); '0' is the empty-log placeholder, not an epoch.
				const adoptLogEpoch = () => {
					const epoch = feed?.epoch ?? null;
					if (epoch && epoch !== '0') reducerState = withLogEpoch(reducerState, epoch);
				};
				// Only the feed generation that owns this hydration may mutate it.
				if (generation !== feedGeneration || currentSessionId !== sessionId) return;
				if (older) older.silent = 0;
				const type = (e as { type?: string }).type;
				// History/live boundary sentinel: fold the whole backfill in one
				// batch, then switch to the per-frame live cadence below.
				if (type === 'caught_up') {
					adoptLogEpoch();
					// The server answered in full: whatever it holds (even nothing)
					// is now confirmed, so any earlier stall is over.
					historyStall = null;
					caughtUp = true;
					// However the feed got here (opened, back after a drop, or started
					// over on a rewritten log), turns may have ended in the replay.
					askOutputTotal();
					everCaughtUp = true;
					bulkArrival = false;
					sentinelPending = false;
					clearCatchupFallback();
					if (older && !isPartial()) endOlderLoad(true); // it came whole
					applyPendingRegistryTasks(false);
					fold(true);
					schedulePendingResync(sessionId, generation);
					// Hydration finished on a REAL sentinel — the only state exact
					// enough to cache (invalidation rule R1).
					captureTranscript();
					if (older?.page) void foldOlder(older);
					else if (older) void readOlder(older);
					return;
				}
				// A backlog follows, up to the next `caught_up`: hold it for one fold.
				if (type === 'catching_up') {
					if (!caughtUp || sentinelPending) return; // already batching
					if (scheduledMode !== 'none') {
						clearScheduledFlush();
						fold(); // what came before it is shown now
					}
					caughtUp = false;
					bulkArrival = true;
					armCatchupFallback(generation);
					return;
				}
				// This load starts at the newest turns; older ones were left out.
				if (type === 'window_start') {
					const { seq, launches } = e as { seq?: unknown; launches?: unknown };
					if (typeof seq === 'number') windowStart = heldFrom = seq;
					earlierLaunches = foldLaunches(launches);
					return;
				}
				// The server rewrote this log since the epoch our resume cursor came
				// from (cleared, restored, reseeded), so neither the cursor nor the
				// state built on it means anything. Reload it from seq 0.
				if (type === 'reset') {
					console.info(
						`[feedController] event log for ${sessionId} changed on the server; reloading it`
					);
					transcriptCache.delete(sessionId);
					feedController.restart(sessionId);
					return;
				}
				// Optional server preamble ("I am alive, backfill is coming"). The
				// client tolerates its absence — it is purely a liveness signal that
				// re-arms the pre-first-frame budget — and must never be reduced or
				// counted as a transcript event.
				if (type === 'hydrating') {
					if (!caughtUp) armCatchupFallback(generation);
					return;
				}
				if (isElidedMarker(e)) {
					elidedPrefix = true;
					heldFrom = Number((e as { seq?: unknown }).seq) + 1;
				}
				const ev = parseWireEvent(e);
				if (!ev) {
					console.warn('[feedController] Ignoring malformed session event envelope');
					return;
				}
				// R4 cursor sanity: the server filter is `seq > from_seq`, so a
				// resumed connection can never legitimately deliver an event at or
				// below the cursor. If it does, this log is not the one the cached
				// state was built from — drop the cache and replay from zero.
				if (
					resumeFromSeq > 0 &&
					!everCaughtUp &&
					typeof ev.seq === 'number' &&
					ev.seq <= resumeFromSeq
				) {
					console.warn(
						`[feedController] resumed feed for ${sessionId} delivered seq ${ev.seq} ` +
							`at cursor ${resumeFromSeq} — cached transcript is not this log; ` +
							'discarding it and replaying from seq 0'
					);
					transcriptCache.delete(sessionId);
					feedController.restart(sessionId);
					return;
				}
				const live = caughtUp || bulkArrival;
				if (live && !sentinelPending &&
					(ev.type === 'turn.started' || ev.type === 'message.user')) {
					deps?.onSessionActivity?.({ ...ev });
				}
				// A user message on the transcript is the answer to a pending bubble —
				// by turn id for a drained queue row (#588), by text for one steered
				// into the running turn (whose event carries the LIVE turn's id).
				// Reported in both phases; only live events count as a delivery.
				if (ev.type === 'message.user') {
					pendingQueue.noteDelivered(
						currentSessionId,
						typeof ev.content === 'string' ? ev.content : '',
						typeof ev.turn_id === 'string' && ev.turn_id ? ev.turn_id : undefined,
						live,
						// The bubble's own command handle: retires it exactly, history included (#524).
						typeof ev.command_id === 'string' && ev.command_id ? ev.command_id : undefined,
						typeof ev.created_at === 'string' ? ev.created_at : undefined,
						// The recorder's mark for a steer. A "Not sent" row carries it too
						// but is its own turn's message.
						ev.checkpoint_backed === false && !ev.not_sent,
						// Its row shows at the next fold, which publishes it (#1052).
						true
					);
				}
				seedOptimistic();
				// A frame arrived after the floor gave up waiting: the backfill is
				// flowing after all, so RE-ENTER batch mode (S1). Without this every
				// remaining history frame repaints individually — the transcript
				// visibly rebuilding message by message.
				if (caughtUp && sentinelPending) caughtUp = false;
				if (ev.type === 'swarm.updated') swarms.receive(ev.swarm, sessionId);
				if (typeof ev.command_id === 'string') clearCompactRetry(sessionId, ev.command_id);
				// A queued send withdrawn anywhere (another tab or device too) will
				// never run: it leaves this page's run of sends (send-run.ts).
				if (ev.type === 'queued_message.withdrawn' && typeof ev.command_id === 'string' && ev.command_id) {
					const withdrawn = ev.command_id;
					const settled = pendingQueue.settleWithdrawalReceipt(withdrawn,
						typeof ev.created_at === 'string' ? ev.created_at : undefined, live);
					deps?.update(s => retireSends(s, withdrawn));
					feedController.settleRetiredSends(sessionId);
					// This page's Unsend ended here, not on a socket verdict. Another
					// chat keeps the draft for its next switch-in, as a verdict does.
					if (settled && deps?.getState().sessionId === sessionId) {
						const restored = pendingQueue.takeWithdrawnRestore(sessionId);
						deps.update(s => ({ ...s, error: null,
							queuedMessages: pendingQueue.reconcile(s.sessionId, s.queuedMessages),
							...restoredDraftFields(s, restored) }));
					}
				}
				reducerState = reduce(reducerState, ev);
				if (heldFrom !== null) holdEvent(ev);
				if (caughtUp && (ev.type === 'turn.completed' || ev.type === 'turn.aborted')) askOutputTotal();
				// A rewind to before the turns held took all of them. The turns
				// to show now are older ones, so open the chat again at its end,
				// before the emptied window can be shown or cached. A window the
				// server has only just picked cannot be emptied this way; if one
				// is, load everything rather than ask for a window again.
				if (ev.type === 'transcript.rewound' && isPartial()
					&& !reducerState.messages.some(m => m.role === 'user' && reducerState.messageOriginSeq.has(m.id))) {
					reopen(sessionId, resumeFromSeq === 0 && !everCaughtUp);
					return;
				}
				if (ev.type === 'turn.started') turnStartedSeq = reducerState.lastSeq;
				if (bannerAnchor) bannerAnchor = followTurnError(bannerAnchor, ev);
				// A replay can end a turn before any fold saw it live: name the unnamed
				// Stop's recovery from that end, or it would bind to the next turn.
				if ((ev.type === 'turn.completed' || ev.type === 'turn.aborted') && deps?.getState().stopTimedOutTurnId) {
					const endedTurnId = typeof ev.turn_id === 'string' ? ev.turn_id : null;
					deps.update(s => ({ ...s, stopTimedOutTurnId: nameRecoveryFrom(s, endedTurnId, true) }));
				}
				// A lagged mirror can replay an entire turn before the next fold.
				// Consume optimism when the reducer confirms the turn, not only
				// when a streaming frame paints; otherwise its completed replay
				// leaves the compose's working flag stuck on. No history paints here.
				if (reducerState.isStreaming && (optimisticStreaming || deps?.getState().optimisticStreaming)) {
					optimisticStreaming = false;
					turnStartAnnounced = false;
					deps?.update(s => s.optimisticStreaming ? { ...s, optimisticStreaming: false } : s);
				}
				// An empty log learns its epoch from this first row (sse-feed).
				adoptLogEpoch();
				eventsReduced++;
				if (
					ev.type === 'interaction.requested' &&
					ev.session_id === sessionId &&
					(ev.kind === 'question' || ev.kind === 'permission') &&
					// The worker that raised a permission also sends it live; a card
					// already shown needs no re-read.
					!(ev.kind === 'permission' &&
						deps?.getState().pendingPermissions?.some((p) => p.request_id === ev.request_id))
				) {
					pendingResyncDirty.add(ev.kind);
					schedulePendingResync(sessionId, generation);
				}
				// A frame just arrived while still batching: the stream is alive,
				// so keep waiting for `caught_up`. Re-armed AFTER counting the
				// event so the budget switches from the pre-first-frame one to the
				// tighter mid-backfill idle budget.
				if (!caughtUp) armCatchupFallback(generation);
				// #606 item 4 — cross-device settle: the permission/question CARD was
				// added on THIS device via the legacy `get_pending_*` WS relay on
				// switch-in, but the user may ANSWER it on ANOTHER device, and no legacy
				// removal frame reaches here. These durable `interaction.*` events are
				// the only signal this device gets, so use them to clear the stale card.
				// Runs for BOTH backfill and live events — removal is idempotent and a
				// cheap no-op when the card isn't present (see the store method), so a
				// backfilled event for an already-gone card does nothing. Card CREATION
				// stays on the legacy relay by design (interaction.requested is not
				// used to reconstruct a card; it only triggers an authoritative resync,
				// above, through that relay).
				if (
					(ev.type === 'interaction.answered' || ev.type === 'interaction.expired') &&
					typeof ev.request_id === 'string' &&
					ev.request_id
				) {
					deps?.resolveInteractionByRequestId(ev.request_id);
				}
				if (
					(caughtUp || bulkArrival) &&
					ev.type === 'tool.use' &&
					typeof ev.name === 'string' &&
					ev.name.startsWith(BROWSER_TOOL_PREFIX)
				) {
					// Auto-open the live browser panel the first time the agent drives
					// a browser tool. LIVE events only (a bulk arrival is news too), so
					// replaying a session's history never pops the panel open;
					// `autoOpenFor` no-ops if the user closed it for this session.
					browserPanel.autoOpenFor(currentSessionId);
				}
				// During backfill (!caughtUp) accumulate — the complete fold happens
				// on `caught_up`, however long the backfill runs. After
				// catch-up, fold on the live cadence: throttled for streaming deltas,
				// next-frame for everything else.
				if (!caughtUp) return;
				scheduleFlush(
					THROTTLED_EVENT_TYPES.has(String(ev.type)) ? 'throttled' : 'immediate'
				);
			},
			onUnavailable: (status) => {
				if (generation !== feedGeneration || currentSessionId !== sessionId) return;
				console.info(`[feedController] session ${sessionId} is unavailable (HTTP ${status}); leaving it`);
				transcriptCache.delete(sessionId);
				teardown(false);
				dropHeldLoad();
				deps?.onSessionUnavailable?.(sessionId, status);
			},
			onError: (err) => {
				if (generation !== feedGeneration) return;
				console.debug('[feedController] feed error', err);
				// A real transport error, unlike silence, is evidence the feed is
				// not merely slow. Once past the first-frame budget with nothing
				// reduced and nothing published, release hydration so sends stop
				// waiting behind isRestoringSession — but keep the sentinel owed, so
				// a successful reconnect re-enters batch mode instead of repainting.
				// The history is still unknown, never empty: say it failed (#913).
				if (
					!caughtUp &&
					eventsReduced === 0 &&
					!transcriptPublished &&
					Date.now() - hydrationStartedAt >= Math.min(FIRST_FRAME_BUDGET_MS, hydrationCeiling)
				) {
					completeHydration(true, 'error');
				} else if (historyStall === 'timeout' && eventsReduced === 0) {
					// Released at the ceiling and the retries now fail outright.
					historyStall = 'error';
					deps?.update((s) =>
						s.sessionId === sessionId && s.historyStall === 'timeout' ? { ...s, historyStall: 'error' } : s
					);
				}
			},
		});
		armCatchupFallback(generation);
		// FIX B: seed optimistic messages BEFORE the immediate fold. A freshly
		// committed worktree session commits an optimistic user message +
		// isStreaming=true just before start(); folding an empty reducerState here
		// would clobber both to [] / false (surface reads it as 'cleared' → hero
		// flash → SSE replay rebuilds = the double-load). Seeding first carries the
		// optimistic message + streaming flag through this fold; the replayed
		// `message.user` later reconciles it in place by commandId (no duplicate).
		seedOptimistic();
		// On a cache hit the transcript published here is EXACT as of the resume
		// cursor, so hydration is complete for everything the user can see: fold
		// with `true` and the spinner never appears. On a miss, or an empty entry
		// opened from another view (presentsSettled), this only clears stale
		// transcript state, leaving loading/restoring true until the matching
		// caught_up folds the final view.
		fold(settledFromCache);
	},

	restart(sessionId: string) {
		// A reader who already had every turn gets every turn.
		reopen(sessionId, currentSessionId === sessionId && everCaughtUp && !isPartial());
	},

	revive(sessionId?: string) {
		if (feed === null || currentSessionId === null) return;
		if (sessionId !== undefined && sessionId !== currentSessionId) return;
		feed.revive();
	},

	stop() {
		teardown(true);
	},

	loadOlderPage(sessionId, { automatic = false, turns } = {}) {
		if (!sessionId || currentSessionId !== sessionId || feed === null) return Promise.resolve(false);
		if (older) return older.promise;
		if (caughtUp && !isPartial()) return Promise.resolve(true);
		if (automatic && olderFailedAt !== null && Date.now() - olderFailedAt < OLDER_AUTO_RETRY_MS) return Promise.resolve(false);
		let settle!: (loaded: boolean) => void;
		const promise = new Promise<boolean>((resolve) => (settle = resolve));
		const load = beginOlderLoad(turns, promise, settle);
		// Still opening: its `caught_up` starts the read, if there is more to read.
		if (caughtUp && !sentinelPending) void readOlder(load);
		deps?.update((s) => (s.sessionId === sessionId ? { ...s, ...coverage() } : s));
		return promise;
	},

	async loadFullHistory(sessionId: string | null) {
		do {
			if (!(await feedController.loadOlderPage(sessionId, { turns: WHOLE_PAGE_TURNS }))) return false;
		} while (currentSessionId === sessionId && isPartial());
		return currentSessionId === sessionId;
	},

	isWindowed(sessionId: string) {
		if (currentSessionId === sessionId) return isPartial();
		const entry = readCachedTranscript(sessionId);
		return entry !== null && (entry.windowStart !== null || entry.elidedPrefix);
	},

	isOpening(sessionId: string) {
		return feed !== null && currentSessionId === sessionId && !caughtUp && Date.now() - hydrationStartedAt < OPENING_MS;
	},

	isFeeding(sessionId?: string) {
		if (feed === null || currentSessionId === null) return false;
		return sessionId === undefined || sessionId === currentSessionId;
	},

	resyncPending() {
		if (feed === null || currentSessionId === null) return;
		pendingResyncDirty.add('question');
		pendingResyncDirty.add('permission');
		// Before the feed has caught up this only marks the kinds; the
		// caught_up flush sends the read.
		schedulePendingResync(currentSessionId, feedGeneration);
	},

	raiseTurnError(sessionId: string, message: string, turnId: string | null) {
		const hold = (held: string | null) =>
			deps?.update(s => ((s.errorBannerHeld ?? null) === held ? s : { ...s, errorBannerHeld: held }));
		if (currentSessionId === null || sessionId !== currentSessionId) {
			clearBannerGrace();
			hold(null);
			return 'shown';
		}
		const anchor = raiseTurnError(message, turnId, reducerState.turnOutcomes);
		// The caller ignores an outlived frame, so the current banner keeps its
		// hold and must keep the grace that releases it (#1341).
		if (anchor === 'outlived') return 'outlived';
		clearBannerGrace();
		// A frame naming no turn has nothing to follow: it stays until sent or dismissed.
		bannerAnchor = anchor;
		if (anchor === null) {
			hold(null);
		} else if (anchor.failure) {
			// A late frame: its failure is already reduced, so the row is known.
			hold(bannerRepeatsRow(anchor, reducerState) ? message : null);
		} else {
			// The usual order: the frame beats its turn's logged end. Hold the
			// banner until that end folds (the fold decides), or the grace runs out.
			hold(message);
			const fed = currentSessionId;
			bannerGraceTimer = setTimeout(() => {
				bannerGraceTimer = null;
				if (currentSessionId !== fed || bannerAnchor?.failure) return;
				deps?.update(s => (s.errorBannerHeld === message ? { ...s, errorBannerHeld: null } : s));
			}, TURN_ERROR_ROW_GRACE_MS);
		}
		return 'shown';
	},

	cachedPatch(sessionId: string) {
		const entry = readCachedTranscript(sessionId);
		// An empty entry primes only a re-open in place (presentsSettled); for
		// any other switch-in the switcher's own reset (loading) stands.
		if (!entry || !presentsSettled(entry, sessionId)) return null;
		// The entry is sealed, so publishing its arrays is safe; `appOptimistic`
		// is false because a switch-in has no send of its own in flight.
		return transcriptPatch(entry.state, {
			hydrationComplete: true, appOptimistic: false,
			coverage: {
				olderHistory: entry.windowStart === null ? null : 'available',
				historyStart: entry.windowStart,
				historyPartial: entry.windowStart !== null || entry.elidedPrefix,
				earlierLaunches: entry.earlierLaunches,
			},
		});
	},

	hasCachedTranscript(sessionId: string) {
		return readCachedTranscript(sessionId) !== null;
	},

	invalidate(sessionId?: string) {
		if (sessionId === undefined) transcriptCache.clear();
		else transcriptCache.delete(sessionId);
	},

	invalidateUnverified() {
		for (const [id, entry] of transcriptCache) {
			if (!entry.epoch) transcriptCache.delete(id);
		}
	},

	hasLogEpoch(sessionId: string) {
		return feed !== null && currentSessionId === sessionId && !!feed.epoch;
	},

	hasAppliedUsage(sessionId: string) {
		if (currentSessionId === sessionId) return usageApplied;
		return readCachedTranscript(sessionId)?.usageApplied ?? false;
	},

	reconcileRunningTasks(sessionId: string, tasks: readonly Task[]) {
		if (feed === null || currentSessionId !== sessionId) return false;
		lastRegistryTasks = tasks;
		if (!caughtUp) {
			pendingRegistryTasks = tasks;
			return true;
		}
		const next = reconcileRunningTasks(reducerState, tasks);
		if (next !== reducerState) {
			reducerState = next;
			scheduleFlush('immediate');
		}
		return true;
	},

	isReducerStreaming(sessionId: string | null) {
		if (sessionId === null || currentSessionId !== sessionId) return false;
		return reducerState.isStreaming;
	},

	reducerSeq(sessionId: string | null) {
		if (sessionId === null || currentSessionId !== sessionId || !caughtUp) return null;
		return reducerState.lastSeq;
	},

	hasReceipt(sessionId: string | null, commandId: string) {
		return sessionId !== null && currentSessionId === sessionId && receiptFor(commandId) !== undefined;
	},

	noteOptimisticSend(sessionId: string | null) {
		// Only the session being fed (or a brand-new chat with no id yet, which
		// this feed will adopt on `start`) may raise the flag.
		if (sessionId !== null && currentSessionId !== null && sessionId !== currentSessionId) return;
		optimisticStreaming = true;
	},

	retractOptimisticSend(sessionId: string | null, commandId: string) {
		const app = deps?.getState();
		let content = app?.sessionId === sessionId ? app.messages.find(m => m.role === 'user'
			&& m.commandId === commandId && !m.serverId && m.seq == null)?.content ?? null : null;
		const retract = (state: V2SessionState): V2SessionState => {
			const messages = state.messages.filter(m => {
				const refused = m.role === 'user' && m.commandId === commandId
					&& !m.serverId && m.seq == null && !state.messageOriginSeq.has(m.id);
				if (refused) content ??= m.content;
				return !refused;
			});
			return messages.length === state.messages.length ? state : { ...state, messages };
		};
		if (currentSessionId === sessionId) reducerState = retract(reducerState);
		const cached = sessionId ? transcriptCache.get(sessionId) : undefined;
		if (cached) transcriptCache.set(sessionId!, { ...cached, state: sealState(retract(cached.state)) });
		// Rows only. The flip is settled once the send leaves the run
		// (settleRetiredSends), which keeps a turn the socket announced ahead
		// of this feed (#1258).
		return content;
	},

	/**
	 * The optimistic flip stands for a send of this page's about to start a turn.
	 * Once every send in the run has run (receipted) or left it (withdrawn,
	 * refused, failed), nothing is behind it: withdraw it, or an idle chat whose
	 * only send Stop withdrew would show "working" until a reload. A turn the feed
	 * shows live keeps streaming (clearOptimisticSend falls back to the reducer).
	 */
	noteTurnStart(sessionId: string | null) {
		if (sessionId !== null && currentSessionId !== null && sessionId !== currentSessionId) return;
		turnStartAnnounced = true;
	},

	settleRetiredSends(sessionId: string | null) {
		if (!deps || sessionId === null || sessionId !== currentSessionId) return;
		const s = deps.getState();
		if (turnStartAnnounced || s.sessionId !== sessionId || !(optimisticStreaming || s.optimisticStreaming)) return;
		if (sendRunIn(s, sessionId).some(command => !receiptFor(command))) return;
		this.clearOptimisticSend(sessionId);
	},

	clearOptimisticSend(sessionId: string | null) {
		if (sessionId !== null && currentSessionId !== null && sessionId !== currentSessionId) return;
		optimisticStreaming = false;
		turnStartAnnounced = false;
		// Withdraw the flip on BOTH channels — the module latch above and the
		// state field the fold reads — or the next fold would re-raise it. The
		// published `isStreaming` falls back to the authoritative reducer value,
		// so withdrawing never kills a turn that is genuinely live.
		if (!deps) return;
		deps.update((s) => {
			if (sessionId !== null && s.sessionId !== sessionId) return s;
			if (!s.optimisticStreaming) return s;
			return {
				...s,
				optimisticStreaming: false,
				isStreaming:
					currentSessionId !== null && s.sessionId === currentSessionId
						? reducerState.isStreaming
						: s.isStreaming,
			};
		});
	},
};
