/**
 * V2 session reducer — PURE `(state, wireEvent) -> state`.
 *
 * V2 Phase 1. For `v2_stream` sessions the
 * transcript is rebuilt deterministically from the append-only event log
 * (`GET /api/v1/sessions/{id}/events`) instead of the poller + 3-phase merge.
 *
 * INVARIANTS:
 *   - No I/O, no `Date.now()`, no randomness. Every timestamp is derived from
 *     the event's `created_at`, every id from event fields. Reducing the same
 *     log twice from `initialState()` yields deeply-equal state.
 *   - The message shapes produced here MUST match the `ChatMessage` contract
 *     that `MessageArea.svelte` renders. See the per-event handlers below for
 *     the exact field mapping.
 *   - Unknown event types are ignored (forward compatibility).
 */

import type { ChatMessage, SubagentChildMessage, Task, TeammateStatus } from '../../types';
import { apiBase } from '$lib/api/runtime';
import type { SessionEvent } from '$lib/contract/events';
import { isSwarmTool } from '$lib/utils/swarm';
import { isQueuedSummary } from '$lib/utils/subagent-status';
import { heldAgentDeliveries, type AgentDelivery } from '$lib/utils/agent-delivery';
import { stripUntrustedFence } from '$lib/utils/untrusted-fence';
import { firstTaggedText, splitTaggedBlocks } from '$lib/utils/transcript-tags';
import {
	APPROVAL_CARD_SUBTYPE,
	approvalCardFromRequest,
	approvalCardId,
	approvalStatusFromSettle
} from '$lib/utils/assistant-confirm';

// ─── Wire event shape ─────────────────────────────────────────────────────────

/**
 * A frame off the SSE feed: the DB row's payload merged with its envelope
 * (see app/api/events.py::_wire). `type` discriminates; all other fields are
 * payload/envelope and read per-type below.
 */
export interface WireEvent extends Pick<SessionEvent, 'id' | 'seq'>,
	Partial<Pick<SessionEvent, 'session_id' | 'created_at' | 'command_id' | 'run_id' | 'turn_id'>> {
	// Future event names and extension payload fields remain valid. Known
	// envelope field types come from the generated backend contract above.
	type: string;
	[k: string]: unknown;
}

/** Validate the transport envelope without rejecting newer payload types. */
export function parseWireEvent(value: unknown): WireEvent | null {
	if (!value || typeof value !== 'object') return null;
	const event = value as Record<string, unknown>;
	if (typeof event.type !== 'string' || typeof event.id !== 'string' ||
		typeof event.seq !== 'number' || !Number.isSafeInteger(event.seq) || event.seq < 0) return null;
	for (const key of ['session_id', 'created_at']) {
		if (event[key] !== undefined && typeof event[key] !== 'string') return null;
	}
	for (const key of ['command_id', 'run_id', 'turn_id']) {
		if (event[key] != null && typeof event[key] !== 'string') return null;
	}
	return event as WireEvent;
}

// ─── State ────────────────────────────────────────────────────────────────────

export interface V2SessionState {
	messages: ChatMessage[];
	isStreaming: boolean;
	parked: boolean;
	/** Authoritative queued-peer cancellations, retained across event replay. */
	cancelledPeerTurnIds?: string[];
	/** Per-task summaries keyed by task_id — drives the tasks panel + parked
	 *  indicator. Shape matches the `Task` the UI's activeTasks already renders. */
	activeTaskSummaries: Task[];
	/** Last `turn.usage` payload (raw dict). feed-controller derives the context
	 *  gauge / token totals from it best-effort. */
	usage: Record<string, unknown> | null;
	/** Context breakdown for the most recent model call, as carried by
	 *  `turn.usage`. Same shape as the `/context-usage` fetch, so the bar can
	 *  refresh per model call instead of polling. Null until a snapshot
	 *  arrives; a `turn.usage` without one leaves the previous value in place. */
	contextUsage: Record<string, unknown> | null;
	/** Session output tokens: the sum of every `turn.completed` usage
	 *  `tokens_out`. `turn.usage` records are per model call, partial while
	 *  streaming and coalesced, so they cannot be summed. */
	outputTokensTotal: number;
	lastSeq: number;
	/** Server log epoch the event `seq`s belong to, from the SSE feed's
	 *  caught-up/reset protocol (set by the feed controller through
	 *  `withLogEpoch`, never by an event). Null until the feed knows it. */
	logEpoch: string | null;
	/** Deterministic bookkeeping: id of the currently-open streaming text /
	 *  thinking message for the active turn (null = none open). Derived purely
	 *  from the event order, so replay is idempotent. */
	openTextId: string | null;
	openThinkingId: string | null;
	/** Id of the turn the FE currently believes is live (set on `turn.started`,
	 *  cleared on `turn.completed`/`turn.aborted`). Read at Stop-press time so
	 *  the stop can target that specific turn — a stop delivered after its turn
	 *  settled then no-ops server-side instead of interrupting the successor
	 *  (GitHub #585). */
	liveTurnId: string | null;
	/** First prompt of a peer turn that woke an idle or parked recipient. */
	pendingAgentWake: boolean;
	/** Profile (agent) id the live turn is running as, from `turn.started`.
	 *  Messages created on the live SSE path (streaming deltas, and a
	 *  `message.user` whose event carries no profile) are stamped with it at
	 *  CREATION time, so their name header stays pinned to the agent that
	 *  actually produced them instead of following the current selection.
	 *  Cleared on turn end — safe because stamping happens at creation. */
	liveTurnProfileId: string | null;
	/** Quiet-pump "ok" ack suppression. When a `message.user` renders a
	 *  `kind==='pump'` task-notification card we begin watching the live turn's
	 *  assistant reply: an exact "ok" ack is a bookkeeping artifact of the pump
	 *  wake and must not surface. Holds the `liveTurnId` we are watching (null =
	 *  not watching). Purely event-derived, so a from_seq=0 replay reproduces the
	 *  same suppression (R8). */
	pendingPumpAck: string | null;
	/** Buffered assistant text accumulated while `pendingPumpAck` is active and
	 *  the content is still an ack-prefix. Never rendered while it stays an
	 *  ack-prefix; the instant it exceeds the prefix the whole buffer is revealed
	 *  as a normal streaming message (delta-buffering mechanism, R5b). Always an
	 *  ack-prefix (or '') at any clear point, so dropping it is safe. */
	pumpAckBuffer: string;
	/** Model the SDK's MAIN lane is ACTUALLY running this turn, as reported by
	 *  the backend `system.note`/`model_info` event (null before the first note).
	 *  Drives the composer's reroute indicator (actual-vs-requested). Purely
	 *  event-derived, so a from_seq=0 replay self-restores it on reload. */
	liveModel: string | null;
	/** The model that was REQUESTED for the turn `liveModel` reports on (from
	 *  the same `model_info` note). Comparing actual-vs-requested per turn
	 *  avoids flagging a mere selection change as a reroute. */
	liveRequestedModel: string | null;
	/** Resolved model provider for the turn `liveModel` reports on (from the
	 *  same `model_info` note). null = native Anthropic; non-null = a gateway
	 *  provider session (e.g. OpenRouter). A provider session can never be
	 *  "rerouted" in the Anthropic-family sense, so the composer suppresses the
	 *  reroute pill whenever this is non-null (R1) — unless the note itself
	 *  says (`liveRerouted`). */
	liveProvider: string | null;
	/** The backend's own verdict from the same `model_info` note
	 *  (`rerouted`, docs/internal/guardrail-contract.md): true/false when the
	 *  provider reported the served model, null when the note did not say (an
	 *  older backend). The composer prefers it over its family heuristic. */
	liveRerouted: boolean | null;
	/** Why, when known: `refusal_fallback` (a safety check moved the model)
	 *  or `availability` (the requested model was unavailable). */
	liveRerouteReason: string | null;
	/** `transcript.rewound` bookkeeping: message id → seq of the event that
	 *  CREATED it. A message absent from this map is optimistic (seeded outside
	 *  the reducer, not yet reconciled to an event) and is EXEMPT from rewind
	 *  removal. Kept off the rendered ChatMessage so the shape stays byte-parity
	 *  with `convertServerMessage`.
	 *
	 *  A `Map`, and the ONE structure in this state the reducer mutates in place
	 *  (see "Copy-on-publish ownership" below): it is pure bookkeeping, never
	 *  rendered, and copying it per appended message is what made a large
	 *  backfill quadratic. */
	messageOriginSeq: Map<string, number>;
	/** Same, for `activeTaskSummaries` entries (keyed by task id). Stays a plain
	 *  record — tasks are a handful per session, not one per event. */
	taskOriginSeq: Record<string, number>;
	/** Whether ANY `provider_retry` card exists in `messages`.
	 *
	 *  Pure derived bookkeeping, kept because the retry-card sweeps below run on
	 *  hot events (every tool.use, every user message) and each one scanned the
	 *  entire transcript to discover that the overwhelmingly common answer is
	 *  "there are no retry cards" — O(N) per event, O(N²) over a replay. Set on
	 *  append, recomputed on rewind. */
	hasRetryCards: boolean;
	/** One-sided hint: false guarantees no LIVE retry card (one `markRetryAnswered`
	 *  would retire) is in `messages`; true means there may be one. Raised wherever
	 *  a card can become live (append, in-place attempt update, resume arming) and
	 *  lowered by the `markRetryAnswered` pass, which retires every live card. Lets
	 *  the per-delta answer check skip its transcript scan once a retry sequence is
	 *  over, instead of paying it for the rest of the session. */
	mayHaveLiveRetry: boolean;
	/** Same one-sided hint for subagent cards in 'running' status: raised on
	 *  append / reopen / park revert, lowered by `settleStaleBackgroundWork`, which
	 *  settles every running card. Keeps turn.completed from mapping the whole
	 *  transcript when no background card is running. */
	mayHaveRunningSubagents: boolean;
	/** Ids of subagent cards that the LAST `turn.completed` speculatively settled
	 *  to 'completed' via `settleStaleBackgroundWork`. If a `turn.parked` follows
	 *  (background work genuinely remains — the park gate ran AFTER turn.completed),
	 *  these were settled wrongly and are restored to 'running'. A genuine terminal
	 *  event (subagent.completed / terminal task.updated) removes an id; the next
	 *  turn.completed overwrites the whole set — so it never leaks across turns. */
	speculativelySettledCardIds: string[];
	/** Same, for `activeTaskSummaries` entries (keyed by task id). */
	speculativelySettledTaskIds: string[];
	/** Task id → turn id of the terminal `task.updated` that settled its
	 *  summary, for frames written inside a turn only (an out-of-turn settle has
	 *  no turn). A park of that same turn which still names the task proves the
	 *  frame was a delivered report, not an ending (#320). Optional so a cached
	 *  state from before the field reads as none. */
	taskSettleTurnIds?: Record<string, string>;
	/** Seq of the last event that ended a model attempt's streamed output: a
	 *  turn start, a user message, a tool result, a provider retry. Messages
	 *  created after it are the current attempt's output, which a
	 *  connection-drop retry folds into its card (see foldDroppedAttempt).
	 *  A transcript-only turn (`voice-`, `brief-`) runs beside the agent's
	 *  attempt, so it never moves this.
	 *  Optional so a cached state from before the field reads as 0. */
	attemptStartSeq?: number;
	/** The live turn's own prompt as logged, and whether a crash retry has
	 *  started that turn again since: old logs repeat the prompt there. */
	turnPrompt?: { content: string; retried: boolean };
	/** Billable calls span tool results and retries. Reset on start/terminal, not on prose boundaries. */
	runPrices?: Record<number, { missing: boolean; cost: number }>;
	/** A compaction of the main conversation in progress (`running`) or one
	 *  that just failed (`failed`), from `system.compaction_status`. Shown as
	 *  "Compacting context…" where the working indicator lives. Cleared by the
	 *  boundary card, a `compact_failed` note, every turn boundary and a
	 *  rewind, so a lost close can never leave it stuck. Optional so a cached
	 *  state from before the field reads as none. */
	compaction?: LiveCompaction | null;
	/** What the log says about failed turns and what came after them. Read by
	 *  the turn-error banner rule (turn-error-banner.ts). Optional so a cached
	 *  state from before the field reads as none. */
	turnOutcomes?: TurnOutcomes;
	/** A started worker launch (its tool_use id) whose own row a worker card
	 *  replaced: it still holds back the calls after it. Not on the card, because
	 *  a sync launch outlives a worker that failed and was sent again. Cleared by
	 *  its result, a later call's start and the next turn. */
	openLaunch?: string | null;
}

/** The neutral transcript record a user stop leaves when nothing was said since
 *  the last delivered message (the turn's own, or one steered into it), so
 *  there is no reply text below it to mark as stopped (#1340). */
export const STOPPED_BEFORE_REPLY = 'Stopped before a reply';

/** One failed turn, as the log recorded it: a `turn.aborted` with reason
 *  'error', or a `turn.completed` carrying the provider's failure. */
export interface TurnFailureFact {
	turnId: string;
	/** Seq of the event that ended it. */
	seq: number;
}

/** A turn that finished cleanly: its `turn.completed` seq and turn id. */
export interface TurnFinish {
	seq: number;
	turnId: string;
}

/** A rewind (`transcript.rewound` at `seq`) that cut away everything from `fromSeq`. */
export interface RewindCut {
	seq: number;
	fromSeq: number;
}

/**
 * The facts that say whether the log has moved past a failed turn: a rewind
 * cut it away, or a different turn finished cleanly after it (see
 * `failureOutlived`). Only `failures` is capped, at TURN_FAILURES_KEPT
 * failed turns. It is read when an error frame arrives after the feed already
 * reduced its turn's failure (a banner raised earlier is followed event by
 * event, see turn-error-banner.ts): a late frame finds its turn there and,
 * when the log has moved past it, raises nothing. Whether a failure is
 * outlived is read from `finishes` and `cuts`, which stay exact for every
 * failure ever logged.
 */
export interface TurnOutcomes {
	/** The most recent failed turns, oldest first, one per turn (its first
	 *  failed end), at most TURN_FAILURES_KEPT. */
	failures: readonly TurnFailureFact[];
	/** The latest clean finish, then the latest clean finish of any OTHER
	 *  turn. Those two answer "did a turn other than T finish cleanly after
	 *  seq N" for every T and N. */
	finishes: readonly TurnFinish[];
	/** Rewinds that cut away at least one failure, in log order. A later cut
	 *  that reaches as far back replaces earlier ones, so `fromSeq` ascends
	 *  too, and the first cut after a failure is the deepest one after it. */
	cuts: readonly RewindCut[];
}

/** How many failed turns `TurnOutcomes.failures` keeps: far more than one
 *  chat's history usually holds, so a late `error` frame still finds its turn.
 *  Failures are rare, so copying the list on each one stays cheap. */
export const TURN_FAILURES_KEPT = 1024;

export const NO_TURN_OUTCOMES: TurnOutcomes = { failures: [], finishes: [], cuts: [] };

/** Whether the log has moved past `failure`: a different turn finished
 *  cleanly after it, or a later rewind cut it away. */
export function failureOutlived(outcomes: TurnOutcomes, failure: Pick<TurnFailureFact, 'seq' | 'turnId'>): boolean {
	if (outcomes.finishes.some((f) => f.seq > failure.seq && f.turnId !== failure.turnId)) return true;
	const cut = outcomes.cuts.find((c) => c.seq > failure.seq);
	return cut !== undefined && cut.fromSeq <= failure.seq;
}

function recordCleanFinish(outcomes: TurnOutcomes, finish: TurnFinish): TurnOutcomes {
	const [latest, other] = outcomes.finishes;
	// The latest finish of another turn is the old latest when that was a
	// different turn, else the one it already kept.
	const otherTurn = latest && latest.turnId !== finish.turnId ? latest : other;
	return { ...outcomes, finishes: otherTurn ? [finish, otherTurn] : [finish] };
}

function recordRewind(outcomes: TurnOutcomes, cut: RewindCut): TurnOutcomes {
	const newest = outcomes.failures[outcomes.failures.length - 1];
	// Every logged failure is older than this rewind; when the newest is
	// before the cut, so is every other, and the cut outlives none of them.
	const cuts = newest && newest.seq >= cut.fromSeq
		? [...outcomes.cuts.filter((c) => c.fromSeq < cut.fromSeq), cut]
		: outcomes.cuts;
	return cuts === outcomes.cuts ? outcomes : { ...outcomes, cuts };
}

function recordFailure(outcomes: TurnOutcomes, failure: TurnFailureFact): TurnOutcomes {
	// A turn keeps its first failed end, the one its banner binds to; a failure
	// naming no turn has no frame to match.
	if (!failure.turnId || outcomes.failures.some((f) => f.turnId === failure.turnId)) return outcomes;
	return { ...outcomes, failures: [...outcomes.failures, failure].slice(-TURN_FAILURES_KEPT) };
}

/** A `turn.completed` that carries the provider's failure (a usage-limit 429,
 *  an `is_error` result) ended the turn without a clean answer. */
export function completedCleanly(event: Record<string, unknown>): boolean {
	if (event.api_error_status !== undefined && event.api_error_status !== null) return false;
	if (event.is_error) return false;
	const errors = event.errors;
	return !(Array.isArray(errors) ? errors.length > 0 : errors);
}

/** See `V2SessionState.compaction`. */
export interface LiveCompaction {
	phase: 'running' | 'failed';
	/** "auto" | "manual" when the engine knows. */
	trigger: string | null;
	/** "user" | "app" for a /compact turn. */
	requestedBy: string | null;
	error: string | null;
	/** created_at of the status event (ISO), for elapsed time / fade-out. */
	at: string | null;
}

/** Events that end any compaction progress line (see `compaction`). */
const COMPACTION_CLEARING_EVENTS = new Set([
	'turn.started',
	'turn.parked',
	'turn.completed',
	'turn.aborted',
	'system.compaction_boundary',
	'transcript.rewound',
]);

/** Shared by replay and derived-page hydration; never dismiss explicit cards. */
export function dismissCapturedProse(
	message: ChatMessage,
	origin: number | undefined,
	through: number,
	at = through
): ChatMessage {
	return message.role === 'assistant' && (!message.type || message.type === 'text') &&
		(origin ?? message.seq ?? Infinity) <= through
		? { ...message, proseQuestionDismissedAt: message.proseQuestionDismissedAt ?? at }
		: message;
}

/** Rewind a captured row, including dismissals that happened after the cut. */
export function rewindCapturedMessage(
	message: ChatMessage,
	origin: number | undefined,
	fromSeq: number
): ChatMessage | null {
	if (origin !== undefined && !(origin < fromSeq)) return null;
	if (message.proseQuestionDismissedAt == null || message.proseQuestionDismissedAt < fromSeq) {
		return message;
	}
	const { proseQuestionDismissedAt: _dismissed, ...rest } = message;
	return rest;
}

/** Chronological changes that also apply to detached, settled page rows. */
export type CapturedMessageEffect =
	| { kind: 'dismiss'; through: number; at: number; seq: number }
	| { kind: 'rewind'; fromSeq: number; seq: number };
type MessageEffectObserver = (effect: CapturedMessageEffect) => void;

/** Dismiss only captured prose; later messages and explicit cards stay intact. */
function dismissProseThrough(
	state: V2SessionState, through: number, at = through, observe?: MessageEffectObserver
): V2SessionState {
	observe?.({ kind: 'dismiss', through, at, seq: at });
	return { ...state, messages: state.messages.map((m) =>
		dismissCapturedProse(m, state.messageOriginSeq.get(m.id), through, at)) };
}

export function initialState(): V2SessionState {
	return {
		messages: [],
		isStreaming: false,
		parked: false,
		activeTaskSummaries: [],
		usage: null,
		contextUsage: null,
		outputTokensTotal: 0,
		lastSeq: 0,
		logEpoch: null,
		openTextId: null,
		openThinkingId: null,
		liveTurnId: null,
		pendingAgentWake: false,
		liveTurnProfileId: null,
		pendingPumpAck: null,
		pumpAckBuffer: '',
		liveModel: null,
		liveRequestedModel: null,
		liveProvider: null,
		liveRerouted: null,
		liveRerouteReason: null,
		messageOriginSeq: own(new Map<string, number>()),
		taskOriginSeq: {},
		hasRetryCards: false,
		mayHaveLiveRetry: false,
		mayHaveRunningSubagents: false,
		speculativelySettledCardIds: [],
		speculativelySettledTaskIds: [],
		attemptStartSeq: 0,
		compaction: null,
		turnOutcomes: NO_TURN_OUTCOMES,
	};
}

// ─── Small immutable helpers ──────────────────────────────────────────────────

/**
 * Patch one message by id.
 *
 * Same value semantics as before (returns the array to store on the next
 * state, unchanged when the id is absent), but it no longer maps the whole
 * transcript into a fresh array per event: it patches the one slot, copying the
 * array only when this lineage does not already own it (see "Copy-on-publish
 * ownership"). Searches from the END because every hot caller — a tool result,
 * a subagent update, closing the open text block — targets something recent.
 */
function replaceById(messages: ChatMessage[], id: string, patch: Partial<ChatMessage>): ChatMessage[] {
	let idx = -1;
	for (let i = messages.length - 1; i >= 0; i--) {
		if (messages[i].id === id) {
			idx = i;
			break;
		}
	}
	if (idx === -1) return messages;
	const next = ownedMessages.has(messages) ? messages : own(messages.slice());
	next[idx] = { ...next[idx], ...patch };
	return next;
}

/**
 * Card lookups. Both card kinds have a DETERMINISTIC id (`tooluse-<id>` /
 * `subagent-<id>`) and are only ever created through `appendMessage`, so
 * `messageOriginSeq` — passed as `known` — answers "does this card exist?" in
 * O(1). Without it, the miss case (every fresh tool call during a backfill)
 * scanned the whole transcript, which is O(N²) over a replay. Optimistic
 * messages are absent from that map, but they are only ever user text bubbles,
 * never cards.
 */
function findByToolId(
	messages: ChatMessage[],
	toolId: string,
	known?: Map<string, number>
): ChatMessage | undefined {
	if (known && !known.has(`tooluse-${toolId}`)) return undefined;
	for (let i = messages.length - 1; i >= 0; i--) {
		const m = messages[i];
		if (m.type === 'tool_use' && m.toolId === toolId) return m;
	}
	return undefined;
}

/** Whether a call the engine started still runs ahead of `card` (or of the next one) in this turn. */
function waitsBehindStarted({ messages, openLaunch }: V2SessionState, card?: ChatMessage): boolean {
	if (card?.toolStarted) return false;
	if (openLaunch) return true;
	for (let i = (card ? messages.indexOf(card) : messages.length) - 1; i >= 0; i--) {
		const m = messages[i];
		if (m.role === 'user') return false;
		if (m.type === 'tool_use' && m.toolStatus === 'running' && m.toolStarted) return true;
	}
	return false;
}

/** The model label a task summary already carries for a subagent card's keys. */
function taskModelFor(summaries: Task[], ...keys: (string | undefined)[]): string | undefined {
	for (const key of keys) {
		if (!key) continue;
		const hit = summaries.find((t) => t.model && (t.toolUseId === key || t.id === key));
		if (hit?.model) return hit.model;
	}
	return undefined;
}

function findSubagentByTask(
	messages: ChatMessage[],
	taskId: string,
	known?: Map<string, number>
): ChatMessage | undefined {
	// Subagent cards are correlated across started/progress/completed by task_id
	// (agent_id only appears on `subagent.started`). See shape note in reduce().
	if (known && !known.has(`subagent-${taskId}`)) return undefined;
	for (let i = messages.length - 1; i >= 0; i--) {
		const m = messages[i];
		if (m.type === 'subagent' && m.toolId === taskId) return m;
	}
	return undefined;
}

/**
 * Append a thinking delta to the text already accumulated on the open block.
 *
 * Consecutive thinking BLOCKS (the CLI's per-step summaries, each of the form
 * `**Title**\n...`) land as separate deltas on the same open message, and bare
 * concatenation glued them into `**A****B**` — markdown renders the middle `**`
 * literally, which is exactly the "Implementing X****Refactoring Y" the
 * transcript showed. A boundary where the accumulated text ENDS with a bold
 * close and the incoming chunk OPENS one can only ever be two adjacent spans, so
 * it gets a paragraph break. Every other boundary (a coalescer splitting one
 * block mid-sentence) is untouched.
 */
function joinThinking(previous: string, chunk: string): string {
	if (!previous) return chunk;
	if (previous.trimEnd().endsWith('**') && chunk.trimStart().startsWith('**')) {
		return `${previous.trimEnd()}\n\n${chunk.trimStart()}`;
	}
	return previous + chunk;
}

/** Close any open streaming text/thinking message (finalize it, clear pointers). */
function closeOpenText(state: V2SessionState): V2SessionState {
	if (!state.openTextId) return state;
	return {
		...state,
		messages: replaceById(state.messages, state.openTextId, { streaming: false }),
		openTextId: null,
	};
}

function closeOpenThinking(state: V2SessionState): V2SessionState {
	if (!state.openThinkingId) return state;
	return {
		...state,
		messages: replaceById(state.messages, state.openThinkingId, { streaming: false }),
		openThinkingId: null,
	};
}

function closeOpen(state: V2SessionState): V2SessionState {
	return closeOpenThinking(closeOpenText(state));
}

/**
 * Settle stale background work on a terminal turn (#609).
 *
 * INVARIANT (app/core/session_runtime.py::_finalize park gate): `turn.completed`
 * is emitted ONLY when NO active background work remains — a turn still holding
 * live background agents/tasks PARKS (turn.parked) instead of completing. So any
 * subagent card still 'running', or task summary still 'running', at the moment
 * turn.completed lands has MISSED its terminal `subagent.completed` / terminal
 * `task.updated` event (the #543 wake-turn delivery gap) and is stale.
 *
 * The one exception is the background-SHELL lane, which the park gate skips: a
 * `kind === 'shell'` summary outliving turn.completed is live, not stale. See
 * the guard in the summaries pass below.
 *
 * Reconcile it against that authoritative signal: finalize such cards/summaries
 * to 'completed'. This heals both live and on reload/replay with no /live fetch
 * (so it stays inside the pure reducer and replay determinism is preserved —
 * folding the same log twice yields the same settled state). A card that
 * subagent.completed already settled with its richer result is left untouched
 * (only status === 'running' is rewritten).
 */
function settleStaleBackgroundWork(state: V2SessionState): V2SessionState {
	// Record exactly which cards/summaries THIS turn.completed speculatively
	// settles so a following turn.parked can revert them — the park gate
	// runs AFTER turn.completed, so turn.parked proves the settle was premature.
	// This set OVERWRITES any prior turn's record (below), which is what stops it
	// leaking across turns.
	let cardsTouched = false;
	const settledCardIds: string[] = [];
	// No running card can exist while the hint is down; skip the O(N) map.
	const messages = !state.mayHaveRunningSubagents ? state.messages : state.messages.map((m) => {
		if (m.type === 'subagent' && m.agentStatus === 'running') {
			cardsTouched = true;
			settledCardIds.push(m.id);
			const children = (m.agentChildren ?? []).map((c) =>
				c.streaming ? { ...c, streaming: false } : c
			);
			return { ...m, agentStatus: 'completed' as const, agentChildren: children };
		}
		return m;
	});
	let summariesTouched = false;
	const settledTaskIds: string[] = [];
	const activeTaskSummaries = state.activeTaskSummaries.map((t) => {
		// Background SHELLS are exempt. A `Bash(run_in_background)` shell
		// legitimately outlives a COMPLETED turn — the park gate deliberately
		// excludes the monitor-shell lane, so the turn completes while the shell
		// keeps running and wakes the session later via the completion watcher.
		// Shells always receive their terminal task.updated (registry watcher +
		// boot reconcile), so this heal — built for AGENT cards whose
		// subagent.completed frame can be lost — has nothing to fix here.
		// Settling them hid live background shells from the tasks strip.
		if (t.kind === 'shell') return t;
		if (t.status === 'running') {
			summariesTouched = true;
			settledTaskIds.push(t.id);
			return { ...t, status: 'completed' as const };
		}
		return t;
	});
	if (!cardsTouched && !summariesTouched) {
		// Nothing stale this turn. Still overwrite (clear) any prior record so a
		// stale settle from an earlier turn can never be revived by a later park.
		if (
			state.speculativelySettledCardIds.length === 0 &&
			state.speculativelySettledTaskIds.length === 0 &&
			!state.mayHaveRunningSubagents
		)
			return state; // preserve identity (true no-op)
		return {
			...state,
			mayHaveRunningSubagents: false,
			speculativelySettledCardIds: [],
			speculativelySettledTaskIds: [],
		};
	}
	return {
		...state,
		// Every running card was settled above.
		mayHaveRunningSubagents: false,
		messages: cardsTouched ? messages : state.messages,
		activeTaskSummaries: summariesTouched ? activeTaskSummaries : state.activeTaskSummaries,
		speculativelySettledCardIds: settledCardIds,
		speculativelySettledTaskIds: settledTaskIds,
	};
}

/**
 * Close out open retry cards when the turn reaches a terminal state.
 *
 * A `provider_retry` card renders as live work — a spinner counting attempts —
 * because the engine is mid-retry when the note arrives. Nothing else ever
 * finishes it: the engine stops emitting notes on success, so without this the
 * card spins forever after the turn is over. Stamping `settled` lets
 * SystemMessage render it as a finished "Retried N times" row.
 *
 * An `exhausted` card is left alone: it records a failure and owns the Retry
 * button, which the settled rendering does not offer. Already-settled cards are
 * skipped so the array identity survives a replay folding the same log twice.
 */
function settleRetryCards(messages: ChatMessage[], present = true): ChatMessage[] {
	if (!present) return messages;
	let touched = false;
	const out = messages.map((m) => {
		if (m.role !== 'system' || m.systemSubtype !== 'provider_retry') return m;
		const data = m.systemData as Record<string, unknown> | undefined;
		if (data?.exhausted || data?.settled) return m;
		touched = true;
		return { ...m, systemData: { ...(data ?? {}), settled: true } };
	});
	return touched ? out : messages;
}

/** A tool card that only ever saw argument deltas: its call never closed. */
function isAbandonedToolCard(m: ChatMessage): boolean {
	return (
		m.type === 'tool_use' &&
		m.toolStatus === 'running' &&
		m.toolInput === undefined &&
		m.partialToolInput !== undefined
	);
}

/**
 * Retire the tool cards a re-sent request abandoned.
 *
 * A `provider_retry` means the engine dropped the last response and is sending
 * the same request again. A card that got argument deltas but never its
 * `tool.use` belonged to that response: the call never closed, never ran, and
 * the new response gives its calls new ids. Left alone it would spin until the
 * turn ends.
 */
function retireAbandonedToolCards(messages: ChatMessage[]): ChatMessage[] {
	if (!messages.some(isAbandonedToolCard)) return messages;
	return messages.map((m) =>
		isAbandonedToolCard(m) ? { ...m, streaming: false, toolStatus: 'error' as const } : m
	);
}

/**
 * A turn written for the transcript only (a voice exchange, a brief), not run
 * by the agent. It can land in the middle of the agent's model call, is no part
 * of it, and survives that call being dropped.
 */
export function isTranscriptOnlyTurn(turnId: string | undefined): boolean {
	return !!turnId && (turnId.startsWith('voice-') || turnId.startsWith('brief-'));
}

/**
 * The model a streamed reply names as its speaker: the turn's `model_info`
 * note, which precedes the reply's text in the log. Streamed text carries no
 * model of its own, so without this a Fluid reply was labelled with the
 * profile name, live and after a reload alike (#1643). A from_seq=0 replay
 * re-applies the note before the text, so a reopened chat gets the same label.
 */
function answeredModel(state: V2SessionState): { metadata?: { model: string } } {
	return state.liveModel ? { metadata: { model: state.liveModel } } : {};
}

/** Mark `seq` as the end of a model attempt's streamed output. */
function markAttemptBoundary(state: V2SessionState, seq: number): V2SessionState {
	return state.attemptStartSeq === seq ? state : { ...state, attemptStartSeq: seq };
}

/** What a dropped attempt had streamed, kept on its retry card. */
interface SupersededAttempt {
	text: string;
	tools: string[];
}

/**
 * Take a dropped attempt's output out of the transcript.
 *
 * A connection-drop retry re-sends the request, so the text, thinking and
 * tool cards the dropped attempt streamed are superseded by the reply that
 * follows. They are removed from `messages` and returned, to be kept on the
 * retry card as a collapsed "Response interrupted — retried" row. Everything
 * here comes from persisted events, so a replay folds the same messages.
 */
function foldDroppedAttempt(state: V2SessionState): {
	state: V2SessionState;
	superseded: SupersededAttempt | null;
} {
	const since = state.attemptStartSeq ?? 0;
	const dropped = (m: ChatMessage): boolean => {
		if (m.role !== 'assistant') return false;
		if (m.type !== 'text' && m.type !== 'thinking' && m.type !== 'tool_use' && m.type) return false;
		if (isTranscriptOnlyTurn(m.turnId)) return false;
		const origin = state.messageOriginSeq.get(m.id);
		return origin !== undefined && origin > since;
	};
	if (!state.messages.some(dropped)) return { state, superseded: null };
	const text: string[] = [];
	const tools: string[] = [];
	for (const m of state.messages) {
		if (!dropped(m)) continue;
		if (m.type === 'tool_use') tools.push(m.toolName || 'tool');
		else if (m.type !== 'thinking' && m.content?.trim()) text.push(m.content.trim());
	}
	return {
		state: withoutMessages(closeOpen(state), dropped),
		superseded: { text: text.join('\n\n'), tools },
	};
}

/**
 * Close what a run left open when its app process died, for logs stored before
 * recovery wrote that down itself (TurnRecorder.start, `cut_short`: a result for
 * each open tool call, then a `connection_dropped` retry note). After those
 * nothing is left here to close.
 *
 * A `turn.started` for the turn that is still live is a retry, unless it is
 * marked `continued`: that is a parked turn going on, and the `turn.parked`
 * before it can be missing from the log, so its finished answer is left alone.
 * A tool call already sent may have run, so its card stays, with the text that
 * led to it.
 */
function closeCrashedRun(state: V2SessionState, event: WireEvent, seq: number, createdAt: string): V2SessionState {
	// A voice exchange can land in the middle of the run; its cards are not the run's.
	const own = (m: ChatMessage) => m.type === 'tool_use' && !isTranscriptOnlyTurn(m.turnId);
	const sent = (m: ChatMessage) => own(m) && !isAbandonedToolCard(m);
	const since = state.attemptStartSeq ?? 0;
	const ran = state.messages.some((m) => sent(m) && (state.messageOriginSeq.get(m.id) ?? 0) > since);
	const { state: folded, superseded } = ran ? { state, superseded: null } : foldDroppedAttempt(state);
	let next = closeOpen(folded);
	if (next.messages.some((m) => own(m) && m.toolStatus === 'running')) {
		next = {
			...next,
			messages: next.messages.map((m) =>
				own(m) && m.toolStatus === 'running'
					? { ...m, streaming: false, toolStatus: 'error' as const }
					: m
			),
		};
	}
	if (!superseded || !(superseded.text || superseded.tools.length)) return next;
	return appendMessage(next, {
		id: event.id,
		role: 'system',
		type: 'system',
		content: '',
		systemSubtype: 'provider_retry',
		systemData: { cause: 'connection_dropped', settled: true, superseded },
		timestamp: createdAt || undefined,
	}, seq);
}

function mergeSuperseded(
	earlier: unknown,
	later: SupersededAttempt | null
): SupersededAttempt | null {
	const prev = earlier as SupersededAttempt | undefined;
	if (!prev) return later;
	if (!later) return prev;
	return {
		text: [prev.text, later.text].filter(Boolean).join('\n\n'),
		tools: [...(prev.tools ?? []), ...later.tools],
	};
}

/**
 * The typed refusal fields an error abort carries (turn_recorder copies them
 * from the provider's error): the HTTP status, the wait the provider asked for
 * and whether a 429 is a spent usage allowance. The failure row reads these to
 * say what happened and when to try again, never the error text.
 */
function abortRefusalFields(event: Record<string, unknown>, createdAt = ''): Record<string, unknown> {
	const out: Record<string, unknown> = {};
	for (const key of ['api_error_status', 'retry_after_seconds', 'retry_at']) {
		const value = event[key];
		if (typeof value === 'number' && Number.isFinite(value) && value > 0) out[key] = value;
	}
	if (typeof event.usage_limit === 'boolean') out.usage_limit = event.usage_limit;
	// The provider's wait counts from this refusal, not from the retry card
	// it folds into (that card is as old as the first retry).
	const failedAt = Date.parse(createdAt);
	if (out.retry_after_seconds !== undefined && Number.isFinite(failedAt)) out.failed_at_ms = failedAt;
	return out;
}

/** The fields `abortRefusalFields` writes: a re-spent card drops the last abort's. */
const ABORT_REFUSAL_KEYS = ['api_error_status', 'retry_after_seconds', 'retry_at', 'usage_limit', 'failed_at_ms'];

/** systemData of a `provider_retry` card, or undefined for any other message. */
function retryCardData(m: ChatMessage): Record<string, unknown> | undefined {
	if (m.role !== 'system' || m.systemSubtype !== 'provider_retry') return undefined;
	return m.systemData as Record<string, unknown> | undefined;
}

/**
 * The retry sequence is over and the model answered — retire any live retry card.
 *
 * The provider can sit silent for a minute or two before the first token, so
 * neither an active card's attempt counter nor an exhausted card's `resuming`
 * flag proves anything came back. The first sign of an actual answer — text,
 * thinking, a tool call, or the turn finishing — is what closes them out.
 *
 * Two shapes of card retire here, because both read as a spinner until they do:
 *   - a spent card whose resume is in flight → `recovered`, which also gives up
 *     its Retry button for good.
 *   - an ACTIVE card still counting attempts → `settled`, the same stamp the
 *     terminal turn event applies. Without this half the spinner has no way out
 *     before end of turn: `resuming` is only ever set on exhausted cards, so a
 *     card counting 2 of 10 kept spinning through the whole reply and only
 *     settled when the turn ended.
 *
 * Returns the SAME array when no card is live, so the hot delta paths pay one
 * `some()` and a replay folding the same log twice lands on equal state.
 */
function markRetryAnswered(messages: ChatMessage[], present = true): ChatMessage[] {
	if (!present) return messages;
	// A predicate, not a boolean helper: it also narrows `d` for the map below.
	const live = (d: Record<string, unknown> | undefined): d is Record<string, unknown> =>
		!!d && (!!d.resuming || (!d.exhausted && !d.settled));
	if (!messages.some((m) => live(retryCardData(m)))) return messages;
	return messages.map((m) => {
		const d = retryCardData(m);
		if (!live(d)) return m;
		return d.resuming
			? { ...m, systemData: { ...d, resuming: false, recovered: true } }
			: { ...m, systemData: { ...d, settled: true } };
	});
}

/** markRetryAnswered lifted to the state, keeping identity when nothing moved. */
function withRetryAnswered(state: V2SessionState): V2SessionState {
	if (!state.mayHaveLiveRetry) return state;
	const messages = markRetryAnswered(state.messages, state.hasRetryCards);
	// The pass retires every live card, so none remain whether or not it moved.
	return messages === state.messages
		? { ...state, mayHaveLiveRetry: false }
		: { ...state, messages, mayHaveLiveRetry: false };
}

/**
 * A resume turn ended without a reply — re-arm the Retry button.
 *
 * Every terminal abort lands here (interrupt, error, anything else): the card
 * stops reading as in-flight and offers the way back again, because nothing
 * else will. Cards that already recovered are untouched — they hold no
 * `resuming` flag by then.
 */
function clearRetryResuming(messages: ChatMessage[], present = true): ChatMessage[] {
	if (!present) return messages;
	if (!messages.some((m) => retryCardData(m)?.resuming)) return messages;
	return messages.map((m) => {
		const d = retryCardData(m);
		if (!d?.resuming) return m;
		return { ...m, systemData: { ...d, resuming: false } };
	});
}

/**
 * The user typed something instead of retrying — retire the spent cards.
 *
 * A reply to a NEW prompt is not this card's recovery, so the card must not
 * claim it. It reads as superseded: no button, no green check.
 */
function supersedeRetryCards(messages: ChatMessage[], present = true): ChatMessage[] {
	if (!present) return messages;
	const stale = (d: Record<string, unknown> | undefined) =>
		!!d?.exhausted && !d.recovered && !d.superseded;
	if (!messages.some((m) => stale(retryCardData(m)))) return messages;
	return messages.map((m) => {
		const d = retryCardData(m);
		if (!stale(d)) return m;
		return { ...m, systemData: { ...d, superseded: true, resuming: false } };
	});
}

function str(v: unknown): string {
	return typeof v === 'string' ? v : '';
}

/**
 * Serve URL for a screenshot content-addressed into the artifact store
 * (`tool.result` `artifact_hashes`, stamped by the recorder's Q5 ingest).
 * Returns undefined unless the first hash is a well-formed sha256 hex digest —
 * the only shape the artifact route serves.
 */
function artifactScreenshotUrl(v: unknown, sessionId?: string, apiRoot?: string): string | undefined {
	if (!Array.isArray(v)) return undefined;
	const hash = v.find((h) => typeof h === 'string' && /^[0-9a-f]{64}$/.test(h));
	return hash ? `${apiRoot ?? apiBase()}/artifacts/${hash}${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''}` : undefined;
}

function scopedScreenshot(v: unknown, sessionId?: string, apiRoot?: string): string | undefined {
	const screenshot = str(v);
	const artifact = screenshot?.match(/^\/api\/v1\/artifacts\/([0-9a-f]{64})(?:\?[^#]*)?$/);
	return artifact ? artifactScreenshotUrl([artifact[1]], sessionId, apiRoot) : screenshot;
}

/** Keep server-owned captured screenshots installation-neutral. Reuse the exact
 * serving URL/scoping rule only at a read boundary (web or native phone shell).
 * The producer never persists the requesting phone's worker origin or token.
 */
export function materializeCapturedScreenshots(
	message: ChatMessage, sessionId: string, apiRoot?: string
): ChatMessage {
	const screenshot = message.toolScreenshot === undefined ? undefined :
		scopedScreenshot(message.toolScreenshot, sessionId, apiRoot);
	let next = screenshot === message.toolScreenshot ? message : { ...message, toolScreenshot: screenshot };
	if (message.agentChildren) {
		const children = message.agentChildren.map(child => {
			if (child.toolScreenshot === undefined) return child;
			const url = scopedScreenshot(child.toolScreenshot, sessionId, apiRoot);
			return url === child.toolScreenshot ? child : { ...child, toolScreenshot: url };
		});
		if (children.some((child, index) => child !== message.agentChildren![index])) next = { ...next, agentChildren: children };
	}
	return next;
}

// ─── Copy-on-publish ownership ────────────────────────────────────────────────
//
// `reduce()` is value-semantics from the outside: every call returns a NEW state
// object and never mutates a state anyone else can observe. Naively that also
// meant copying the whole `messages` array and the whole `messageOriginSeq`
// record on every appended event, which makes replaying an N-event backfill
// O(N²) in both time and allocation (the reported cost of a full switch-in
// replay on a long session).
//
// The fix is an ownership boundary. A container the reducer BUILT since the last
// time state left this module is "owned" — nobody outside holds a reference, so
// appending to it in place is unobservable. The moment a state is published to
// the UI (`releaseMessages`) or stored for later (`sealState`), its containers
// are disowned and the next append copies once. Anything the reducer did not
// create (a caller-supplied state, a restored cache entry) is unowned by
// default, so the model fails closed: an unknown array is always copied.
//
// Tracked in WeakSets rather than on the state object so the V2SessionState
// shape — and its byte-parity with `convertServerMessage` output — is unchanged.
const ownedMessages = new WeakSet<ChatMessage[]>();
const ownedOrigins = new WeakSet<Map<string, number>>();

function own<T extends ChatMessage[] | Map<string, number>>(container: T): T {
	if (Array.isArray(container)) ownedMessages.add(container);
	else ownedOrigins.add(container as Map<string, number>);
	return container;
}

/**
 * Hand this state's message array to the outside world (a fold into
 * `activeSession`, a snapshot handed to a consumer). Disowns the array so the
 * next append copies instead of mutating what the consumer now holds.
 */
export function releaseMessages(state: V2SessionState): ChatMessage[] {
	ownedMessages.delete(state.messages);
	return state.messages;
}

/**
 * Freeze a state for storage (e.g. the feed controller's transcript cache).
 * Disowns every mutable container so a later lineage that resumes FROM this
 * snapshot copies on its first write and can never mutate the stored value.
 */
export function sealState(state: V2SessionState): V2SessionState {
	ownedMessages.delete(state.messages);
	ownedOrigins.delete(state.messageOriginSeq);
	return state;
}

/** Append a message and record its origin seq (for `transcript.rewound`). */
function appendMessage(state: V2SessionState, msg: ChatMessage, seq: number): V2SessionState {
	// O(1) when this lineage owns the containers; one O(N) copy otherwise.
	const messages = ownedMessages.has(state.messages)
		? state.messages
		: own(state.messages.slice());
	messages.push(msg);
	const messageOriginSeq = ownedOrigins.has(state.messageOriginSeq)
		? state.messageOriginSeq
		: own(new Map(state.messageOriginSeq));
	messageOriginSeq.set(msg.id, seq);
	const next = { ...state, messages, messageOriginSeq };
	if (msg.systemSubtype === 'provider_retry') {
		next.hasRetryCards = true;
		next.mayHaveLiveRetry = true;
	}
	if (msg.type === 'subagent' && msg.agentStatus === 'running') {
		next.mayHaveRunningSubagents = true;
	}
	return next;
}

/**
 * Place an owner-agent post (`system.note` / `agent_post`, #2261).
 *
 * A post is not part of any turn. It never closes an open reply or thinking
 * block, so a reply streaming when it lands goes on in the same bubble (its
 * deltas find it by id), and it lands in event order: a reload replays the
 * same events and draws the same order, and the server's projection only
 * ever sees an append. The one exception is a send the server has not
 * confirmed (an optimistic row, no origin seq): the server delivered the post
 * before that send's turn, so the post goes ahead of it, which is where the
 * log puts it. Optimistic rows exist only in a live page, never on replay.
 * A post already shown (the same event id) is not added again.
 *
 * A post changed after it was made (a task's progress line, files attached)
 * comes again as a new event with the same `post_id` and a higher
 * `revision`. Its data replaces the shown card's where that card sits, as a
 * `task.updated` replaces a task summary: the card keeps its id and the
 * first event's position, live, on replay and on a mirror. A revision no
 * newer than the shown one (a late or replayed frame) changes nothing.
 */
function insertAgentPost(state: V2SessionState, msg: ChatMessage, seq: number): V2SessionState {
	if (state.messageOriginSeq.has(msg.id) || state.messages.some((m) => m.id === msg.id)) return state;
	const data = msg.systemData as Record<string, unknown> | undefined;
	const postId = str(data?.post_id);
	const index = postId
		? state.messages.findIndex(
				(m) => m.systemSubtype === 'agent_post' && str((m.systemData as Record<string, unknown> | undefined)?.post_id) === postId
			)
		: -1;
	if (index >= 0) {
		const shown = state.messages[index];
		const revision = (value: unknown) => (typeof value === 'number' && Number.isFinite(value) ? value : 0);
		if (revision(data?.revision) <= revision((shown.systemData as Record<string, unknown> | undefined)?.revision)) {
			return state;
		}
		return {
			...state,
			messages: replaceById(state.messages, shown.id, { content: msg.content, systemData: msg.systemData })
		};
	}
	const messages = state.messages;
	let at = messages.length;
	// Trailing rows no event made (no origin seq) are the page's own: unconfirmed sends.
	while (at > 0 && !state.messageOriginSeq.has(messages[at - 1].id)) at--;
	const next = appendMessage(state, msg, seq);
	if (at === messages.length) return next;
	const placed = next.messages;
	placed.pop();
	placed.splice(at, 0, msg);
	return next;
}

/**
 * Take messages out of the transcript, and their origin seqs with them.
 *
 * `messageOriginSeq` must hold only rows still in `messages`: `message.user`
 * reads "more rows than origins" as "an optimistic send is waiting". An origin
 * left behind by a removed row hid the next send from its reconcile, so the
 * server's copy rendered as a second bubble (#747).
 */
function withoutMessages(state: V2SessionState, drop: (m: ChatMessage) => boolean): V2SessionState {
	// Usually nothing matches: copy nothing until the first row that goes.
	const first = state.messages.findIndex(drop);
	if (first < 0) return state;
	const messages: ChatMessage[] = state.messages.slice(0, first);
	let messageOriginSeq = state.messageOriginSeq;
	for (let i = first; i < state.messages.length; i++) {
		const m = state.messages[i];
		if (i !== first && !drop(m)) {
			messages.push(m);
			continue;
		}
		if (!messageOriginSeq.has(m.id)) continue;
		if (messageOriginSeq === state.messageOriginSeq) {
			messageOriginSeq = ownedOrigins.has(messageOriginSeq) ? messageOriginSeq : own(new Map(messageOriginSeq));
		}
		messageOriginSeq.delete(m.id);
	}
	if (messages.length === state.messages.length) return state;
	return { ...state, messages: own(messages), messageOriginSeq };
}

/** Record an origin seq once — the earliest (creation) seq wins on replay. */
function withOrigin(map: Record<string, number>, id: string, seq: number): Record<string, number> {
	return map[id] !== undefined ? map : { ...map, [id]: seq };
}

/** `withOrigin` for the Map-backed message origins (same "earliest wins" rule). */
function withMessageOrigin(
	state: V2SessionState,
	id: string,
	seq: number
): Map<string, number> {
	if (state.messageOriginSeq.has(id)) return state.messageOriginSeq;
	const next = ownedOrigins.has(state.messageOriginSeq)
		? state.messageOriginSeq
		: own(new Map(state.messageOriginSeq));
	next.set(id, seq);
	return next;
}

/**
 * The event-log position a rendered assistant text carries (#2249): the
 * envelope `seq` of the LAST event that contributed to it, and the log epoch
 * that seq belongs to. Prose-question marks compare it with the session's
 * `last_user_message_seq`/`_epoch`. Absent when the event has no seq.
 */
function logPosition(state: V2SessionState, event: WireEvent): Pick<ChatMessage, 'seq' | 'epoch'> {
	if (typeof event.seq !== 'number') return {};
	return state.logEpoch ? { seq: event.seq, epoch: state.logEpoch } : { seq: event.seq };
}

/**
 * Adopt the server log epoch the feed reports. Messages reduced before the
 * epoch was known (a from-zero backfill learns it at `caught_up`; an empty
 * log learns it from its first row) take it now: one log has one epoch, and
 * a changed log restarts the feed from a fresh state instead of arriving
 * here. Returns `state` unchanged when nothing moves.
 */
export function withLogEpoch(state: V2SessionState, epoch: string | null): V2SessionState {
	if (!epoch || epoch === state.logEpoch) return state;
	let messages = state.messages;
	for (let i = 0; i < messages.length; i++) {
		const m = messages[i];
		if (typeof m.seq !== 'number' || m.epoch) continue;
		if (messages === state.messages) {
			messages = ownedMessages.has(state.messages) ? state.messages : own(state.messages.slice());
		}
		messages[i] = { ...m, epoch };
	}
	return { ...state, logEpoch: epoch, messages };
}

/**
 * Reconcile the running strip with the task registry's own running list (the
 * `/live` snapshot's `activeTasks`, read on switch-in, reload and reconnect).
 *
 * The event log is the strip's normal source, but it can disagree with the
 * registry: a log with no start row for a task, or a terminal frame for a run
 * that went on (#320). The registry wins only where it is NEWER than the log's
 * last word on that task, so a snapshot read just before a completion can
 * never bring a finished task back:
 *
 *   - a running task the log has no summary for is added;
 *   - a summary the log settled is running again only when the registry
 *     updated the task after that settle (`updatedAt` later than the frame);
 *   - a terminal registry row settles an older running summary, repairing a
 *     missed terminal frame without settling a newer continuation.
 *
 * Absence is not completion: snapshots can race a new start, and completed
 * registry rows are retained only briefly.
 *
 * Anything the log says later still applies on top, as usual. Not a wire
 * event: it is re-applied from each new snapshot, never replayed. Returns
 * `state` unchanged when nothing moves.
 */
export function reconcileRunningTasks(state: V2SessionState, tasks: readonly Task[]): V2SessionState {
	const at = (iso: string | null | undefined): number => {
		const ms = iso ? Date.parse(iso) : NaN;
		return Number.isNaN(ms) ? -Infinity : ms;
	};
	let summaries = state.activeTaskSummaries;
	let presentation = {
		messages: state.messages,
		speculativelySettledCardIds: state.speculativelySettledCardIds,
		speculativelySettledTaskIds: state.speculativelySettledTaskIds,
	};
	let taskSettleTurnIds = state.taskSettleTurnIds;
	for (const task of tasks) {
		if (!task?.id) continue;
		const index = summaries.findIndex((t) => t.id === task.id);
		if (task.status !== 'running') {
			// /live retains terminal rows briefly. A newer one repairs a missed
			// terminal frame, but an old completion must never stop a resumed run.
			if (!['completed', 'error', 'killed'].includes(task.status) || index === -1) continue;
			const existing = summaries[index];
			if (at(task.updatedAt) <= at(existing.updatedAt) || !Number.isFinite(at(task.updatedAt))) continue;
			summaries = summaries.slice();
			summaries[index] = { ...existing, status: task.status, summary: task.summary, updatedAt: task.updatedAt };
			presentation = settleTaskPresentation({ ...state, ...presentation }, summaries[index]);
			// This is not an in-turn report that turn.parked may undo.
			if (taskSettleTurnIds?.[task.id]) {
				taskSettleTurnIds = { ...taskSettleTurnIds };
				delete taskSettleTurnIds[task.id];
			}
			continue;
		}
		if (index === -1) {
			summaries = [...summaries, { ...task, kind: task.kind === 'shell' ? 'shell' : 'agent' }];
			continue;
		}
		const existing = summaries[index];
		if (at(task.updatedAt) <= at(existing.updatedAt)) continue;
		summaries = summaries.slice();
		summaries[index] = {
			...existing,
			status: 'running',
			startedAt: task.startedAt || existing.startedAt,
			updatedAt: task.updatedAt,
			...(task.model && !existing.model ? { model: task.model } : {}),
			...(task.worker && !existing.worker ? { worker: task.worker } : {}),
		};
	}
	return summaries === state.activeTaskSummaries ? state : { ...state, ...presentation, activeTaskSummaries: summaries, taskSettleTurnIds };
}

/** Apply an authoritative task ending to its joined card and speculative latches. */
function settleTaskPresentation(
	state: Pick<V2SessionState, 'messages' | 'messageOriginSeq' | 'speculativelySettledCardIds' | 'speculativelySettledTaskIds'>,
	task: Task
) {
	let { messages, speculativelySettledCardIds, speculativelySettledTaskIds } = state;
	// Prefer the launch tool id; older rows and host Monitor shells may only
	// carry the task id. Preserve richer results on genuinely settled cards.
	const card = (task.toolUseId
		? findSubagentByTask(messages, task.toolUseId, state.messageOriginSeq)
		: undefined) ?? findSubagentByTask(messages, task.id, state.messageOriginSeq);
	if (card && (card.agentStatus === 'running' || speculativelySettledCardIds.includes(card.id))) {
		messages = replaceById(messages, card.id, {
			agentStatus: subagentTerminalStatus(task.status),
			agentChildren: (card.agentChildren ?? []).map(child => child.streaming ? { ...child, streaming: false } : child),
			...(task.status === 'killed' && task.summary ? { agentStopNote: task.summary } : {}),
		});
	} else if (card && card.agentStatus === 'stopped' && !card.agentStopNote && task.summary) {
		messages = replaceById(messages, card.id, { agentStopNote: task.summary });
	}
	// A genuine ending must not be undone by the dispatching turn parking.
	if (speculativelySettledTaskIds.includes(task.id)) {
		speculativelySettledTaskIds = speculativelySettledTaskIds.filter(id => id !== task.id);
	}
	if (card && speculativelySettledCardIds.includes(card.id)) {
		speculativelySettledCardIds = speculativelySettledCardIds.filter(id => id !== card.id);
	}
	return { messages, speculativelySettledCardIds, speculativelySettledTaskIds };
}

/** Prefer an event payload `timestamp` over the envelope `created_at`. */
function stampTs(event: WireEvent, createdAt: string): string {
	return str(event.timestamp) || createdAt;
}

/**
 * Fold a subagent/team progress child into the accumulated children list,
 * mirroring the `subagent.progress` handler exactly. Returns the SAME array
 * reference (no-op) for an empty `chunk` so the caller can skip a re-render.
 */
function accumulateProgressChild(
	children: SubagentChildMessage[],
	event: WireEvent,
	kind: string,
	payload: Record<string, unknown>
): SubagentChildMessage[] {
	if (kind === 'tool_use') {
		return [
			...children,
			{
				id: event.id,
				type: 'tool_use',
				content: '',
				toolName: str(payload.name ?? payload.tool_name),
				toolId: str(payload.tool_use_id ?? payload.id) || undefined,
				toolInput: obj(payload.input),
				toolStatus: 'running',
			},
		];
	}
	if (kind === 'tool_result') {
		const resultText = str(payload.output ?? payload.content ?? event.note);
		const targetToolId = str(payload.tool_use_id ?? payload.id);
		const screenshotUrl = artifactScreenshotUrl(payload.artifact_hashes, event.session_id);
		const out = [...children];
		if (targetToolId) {
			for (let i = out.length - 1; i >= 0; i--) {
				if (out[i].type === 'tool_use' && out[i].toolId === targetToolId) {
					out[i] = {
						...out[i],
						toolResult: resultText,
						toolStatus: payload.is_error ? 'error' : 'complete',
						...(screenshotUrl ? { toolScreenshot: screenshotUrl } : {}),
					};
					return out;
				}
			}
		}
		out.push({
			id: event.id,
			type: 'tool_result',
			content: resultText,
			toolName: str(payload.name ?? payload.tool_name) || undefined,
			...(screenshotUrl ? { toolScreenshot: screenshotUrl } : {}),
		});
		return out;
	}
	// chunk (or unknown): accumulate streamed text into a trailing text child.
	const text = str(event.note ?? payload.text ?? payload.content);
	if (!text) return children; // no-op (same ref)
	const out = [...children];
	const last = out[out.length - 1];
	if (last && last.type === 'text' && last.streaming) {
		out[out.length - 1] = { ...last, content: last.content + text };
	} else {
		out.push({ id: event.id, type: 'text', content: text, streaming: true });
	}
	return out;
}

function teamMemberId(teamName: string, teammateName: string): string {
	return `team-${teamName}::${teammateName}`;
}

function findTeamMember(
	messages: ChatMessage[],
	teamName: string,
	teammateName: string
): ChatMessage | undefined {
	return messages.find(
		(m) => m.type === 'team_member' && m.teamName === teamName && m.teammateName === teammateName
	);
}

function obj(v: unknown): Record<string, unknown> | undefined {
	return v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>) : undefined;
}

/** An abort need not have a terminal summary. Use the same first indexed
 * snapshot per call as interrupted-turn settlement, never stream gauges. */
function recordCallPrice(state: V2SessionState, usage: unknown): V2SessionState {
	const call = obj(usage);
	const index = call?.model_call_index;
	if (!call || typeof index !== 'number' || state.runPrices?.[index]) return state;
	const price = { missing: call.cost_unpriced === true, cost: typeof call.cost_usd === 'number' ? call.cost_usd : 0 };
	return { ...state, runPrices: { ...state.runPrices, [index]: price } };
}

/** Price information belongs only on this attempt's last reply. A wake or
 * tool-only turn must never mark a previous answer as unpriced. */
function withMissingPrice(state: V2SessionState, usage: unknown): V2SessionState {
	let totals = obj(usage);
	if (state.runPrices) {
		const calls = Object.values(state.runPrices);
		state = { ...state, runPrices: undefined };
		if (totals?.cost_unpriced == null && calls.some((c) => c.missing)) {
			totals = { cost_unpriced: true, total_cost_usd: calls.reduce((sum, c) => sum + c.cost, 0) };
		}
	}
	if (totals?.cost_unpriced !== true || !state.attemptStartSeq) return state;
	for (let i = state.messages.length - 1; i >= 0; i--) {
		const msg = state.messages[i];
		if ((state.messageOriginSeq.get(msg.id) ?? 0) <= state.attemptStartSeq) break;
		if (msg.role !== 'assistant' || msg.type !== 'text' || isTranscriptOnlyTurn(msg.turnId)) continue;
		const metadata = { ...msg.metadata, cost_unpriced: true, total_cost_usd: totals.total_cost_usd };
		return { ...state, messages: replaceById(state.messages, msg.id, { metadata }) };
	}
	return state;
}

/** A completed turn's output tokens (`turn.completed` usage `tokens_out`), else 0. */
function turnOutputTokens(usage: unknown): number {
	const out = obj(usage)?.tokens_out;
	return typeof out === 'number' && Number.isFinite(out) && out > 0 ? out : 0;
}

// ─── Task-notification parsing ────────────────────────────────────────────────
// Background-task wake turns persist their synthesized prompt as a
// `message.user` event whose body is one or more `<task-notification>` XML
// blocks (app/core/turn_scheduler.py::_build_task_notification_prompt). The
// helpers below turn each block into a collapsible system card instead of a raw
// user bubble.

/** First `<tag>…</tag>` inner text (lazy), or '' when absent. The backend
 *  does not XML-escape field values (app/core/turn_scheduler.py::_esc is a
 *  plain str() passthrough), so the raw inner text is returned as-is. */
function extractTag(block: string, tag: string): string {
	return firstTaggedText(block, tag) ?? '';
}

/** The block's header slice — the text before the first `<summary>` or
 *  `<result>` (whichever index is lower; the whole block if neither present).
 *  The real `<kind>` element is emitted immediately after the opening
 *  `<task-notification>` tag, always before those fields, so it is always inside
 *  this slice. Restricting `<kind>` extraction to the header prevents an
 *  injection via UNESCAPED summary/result text. */
function kindHeaderSlice(block: string): string {
	const s = block.indexOf('<summary>');
	const r = block.indexOf('<result>');
	const idxs = [s, r].filter((i) => i >= 0);
	return idxs.length ? block.slice(0, Math.min(...idxs)) : block;
}

/** A usage number is kept as Number when it round-trips cleanly, otherwise the
 *  raw trimmed string; empty → undefined (so the field is omitted). */
function parseUsageNum(raw: string): number | string | undefined {
	const t = raw.trim();
	if (!t) return undefined;
	const n = Number(t);
	return Number.isFinite(n) && String(n) === t ? n : t;
}

/** One `agent_message` item per delivered peer message, rendered the same way
 *  as a live delivery receipt. `sole`: these are the event's only items, so a
 *  single one keeps the event id. */
function appendAgentDeliveries(
	state: V2SessionState,
	deliveries: AgentDelivery[],
	eventId: string,
	stamp: string,
	seq: number,
	sole: boolean,
	startsTurn = false
): V2SessionState {
	let next = state;
	deliveries.forEach((delivery, i) => {
		next = appendMessage(next, {
			id: sole && deliveries.length === 1 ? eventId : `${eventId}-am-${i}`,
			role: 'system',
			type: 'system',
			content: delivery.content,
			systemSubtype: 'agent_message',
			systemData: { sender: delivery.sender, content: delivery.content, delivery: 'held' },
			...(startsTurn && i === 0 ? { metadata: { agent_wake: true } } : {}),
			timestamp: stamp || undefined,
		}, seq);
	});
	return next;
}

/** Mark the reply a hidden app note follows. What the agent answers to the note
 *  must not fold that reply away (work-log's `terminalProse`), and with no row
 *  for the note nothing else tells the two apart. */
function keepReplyBeforeNote(messages: ChatMessage[]): ChatMessage[] {
	for (let i = messages.length - 1; i >= 0; i--) {
		const message = messages[i];
		if (message.role === 'user' || message.metadata?.task_wake || message.metadata?.before_app_note) break;
		if (message.role !== 'assistant' || message.type !== 'text' || !message.content?.trim()) continue;
		const next = [...messages];
		next[i] = { ...message, metadata: { ...message.metadata, before_app_note: true } };
		return next;
	}
	return messages;
}

/** Parse one `<task-notification>` block into `systemData` for a system card. */
function parseTaskNotification(block: string): Record<string, unknown> {
	const usage: Record<string, number | string> = {};
	const subagentTokens = parseUsageNum(extractTag(block, 'subagent_tokens'));
	const toolUses = parseUsageNum(extractTag(block, 'tool_uses'));
	const durationMs = parseUsageNum(extractTag(block, 'duration_ms'));
	if (subagentTokens !== undefined) usage.subagent_tokens = subagentTokens;
	if (toolUses !== undefined) usage.tool_uses = toolUses;
	if (durationMs !== undefined) usage.duration_ms = durationMs;
	return {
		task_id: extractTag(block, 'task-id'),
		tool_use_id: extractTag(block, 'tool-use-id'),
		status: extractTag(block, 'status'),
		// A shell task's output arrives inside the model-facing untrusted-data
		// fence; the card shows the output alone.
		summary: stripUntrustedFence(extractTag(block, 'summary')),
		result: stripUntrustedFence(extractTag(block, 'result')),
		output_file: extractTag(block, 'output-file'),
		// `own` (a task the parent itself launched → normal notification card) or
		// `pump` (an internal step of a still-running background agent → compact
		// chip + "ok" ack suppression). Absent tag = legacy own card. (R7/R5)
		// Extracted from the block HEADER only (text before the first `<summary>`
		// or `<result>`): the backend emits `<kind>` immediately after the opening
		// `<task-notification>` tag (turn_scheduler.py) and does NOT XML-escape
		// summary/result text, so an own notification whose body contains a literal
		// `<kind>pump</kind>` must not be misclassified as pump.
		kind: extractTag(kindHeaderSlice(block), 'kind') || 'own',
		usage,
	};
}

// ─── Quiet-pump "ok" ack classification (R5a) ─────────────────────────────────

/** True while a streaming assistant accumulation is still within the "ok" ack
 *  prefix set `{'', 'o', 'ok', 'ok.', 'ok!'}` (case-insensitive, trimmed) — the
 *  content is suppressed only as long as this holds. */
function isAckPrefix(content: string): boolean {
	const t = content.trim().toLowerCase();
	return t === '' || t === 'o' || t === 'ok' || t === 'ok.' || t === 'ok!';
}

/** True if `content` is a complete "ok" ack: trim + lowercase, strip ONE
 *  trailing `.` or `!`, equals `"ok"`. */
function isAckContent(content: string): boolean {
	let t = content.trim().toLowerCase();
	if (t.endsWith('.') || t.endsWith('!')) t = t.slice(0, -1);
	return t === 'ok';
}

// ─── Task state mapping ───────────────────────────────────────────────────────

const TASK_STATE_MAP: Record<string, Task['status']> = {
	running: 'running',
	active: 'running',
	pending: 'running',
	in_progress: 'running',
	completed: 'completed',
	done: 'completed',
	success: 'completed',
	failed: 'error',
	error: 'error',
	killed: 'killed',
	cancelled: 'killed',
};

function mapTaskStatus(state: string): Task['status'] {
	return TASK_STATE_MAP[state] ?? 'running';
}

/**
 * A subagent card's settled status. A killed task was STOPPED — by the user's
 * Stop, a cancelled swarm, a closed session — not failed: it reads "Stopped"
 * and keeps its own row instead of folding away as a failure (#1806).
 */
function subagentTerminalStatus(status: string): NonNullable<ChatMessage['agentStatus']> {
	if (status === 'completed') return 'completed';
	return status === 'killed' || status === 'cancelled' || status === 'stopped' ? 'stopped' : 'error';
}

// ─── Tool-result rejection classification (#612) ──────────────────────────────

/**
 * Map a raw model-API image-rejection error (surfaced verbatim on an
 * `is_error` `tool.result`, e.g. from a Read that attached an image) to a
 * short, friendly card message. CONSERVATIVE: returns a friendly string only
 * on a confident substring match, else `null` so the caller keeps today's raw
 * passthrough. A miss must degrade to the raw text, never a wrong substitution.
 */
function classifyToolRejection(raw: string): string | null {
	const s = raw.toLowerCase();
	// Image too large (byte size or pixel dimensions).
	if (s.includes('image exceeds') || s.includes('exceeds 5 mb') || s.includes('dimensions exceed')) {
		return 'Image too large for the model to read (limit ~5 MB / 8000 px). Try a smaller or downscaled version.';
	}
	// Unsupported / invalid image format. `invalid_request_error` only counts
	// when the message is clearly about an image (avoids catching unrelated
	// request errors).
	if (
		s.includes('unsupported image') ||
		s.includes('invalid image') ||
		(s.includes('invalid_request_error') && s.includes('image'))
	) {
		return "The model couldn't read this image (unsupported or invalid format).";
	}
	return null;
}

// ─── Reducer ──────────────────────────────────────────────────────────────────

/** `MAX_RESULT_PREVIEW_CHARS` in app/core/provider_agent_feed.py. */
const SUBAGENT_PREVIEW_CHARS = 2_000;

/**
 * Fold one wire event into the session state.
 *
 * Ownership contract (see "Copy-on-publish ownership"): `reduce` CONSUMES
 * `state` — the returned state supersedes it, and the input must not be reduced
 * down a second, divergent branch. Snapshot with `sealState(state)` first if you
 * need to keep a state you will branch from (that is exactly what the feed
 * controller's transcript cache does), and `releaseMessages(state)` before
 * handing `state.messages` to a consumer that keeps the reference.
 */
export function reduce(state: V2SessionState, event: WireEvent): V2SessionState {
	return reduceInternal(state, event);
}

/** The same fold, with exact effects for locally persisted detached rows.
 * Observe inside the authoritative branches: synthetic turns and stale-epoch
 * notes must not create effects that the normal reducer would not apply.
 */
export function reduceWithMessageEffects(
	state: V2SessionState, event: WireEvent
): { state: V2SessionState; effects: CapturedMessageEffect[] } {
	const effects: CapturedMessageEffect[] = [];
	return { state: reduceInternal(state, event, effect => effects.push(effect)), effects };
}

function reduceInternal(
	state: V2SessionState, event: WireEvent, observe?: MessageEffectObserver
): V2SessionState {
	const createdAt = str(event.created_at);
	// lastSeq only ever advances (replay is monotonic).
	const seq = typeof event.seq === 'number' ? event.seq : state.lastSeq;
	const withSeq = seq > state.lastSeq ? { ...state, lastSeq: seq } : state;
	state = withSeq;

	// Voice transcripts use synthetic turns for persistence, not execution.
	// They can arrive while a chat turn is streaming or parked on agents:
	// their lifecycle must never replace its Stop target or settle its tasks.
	// Briefs the backend posts between turns (`brief-` turns, e.g. background
	// research results in the assistant home) are persisted the same way.
	const turnId = str(event.turn_id);
	const syntheticTranscript = isTranscriptOnlyTurn(turnId);
	if (syntheticTranscript &&['turn.started', 'turn.completed', 'turn.aborted'].includes(event.type)) {
		return state;
	}

	if (
		state.compaction &&
		(COMPACTION_CLEARING_EVENTS.has(event.type) ||
			(event.type === 'system.note' && str(event.subtype) === 'compact_failed'))
	) {
		// The boundary card / failure card / turn end replaces the progress line.
		state = { ...state, compaction: null };
	}

	switch (event.type) {
		// ── Turn lifecycle ──────────────────────────────────────────────
		case 'turn.started': {
			// Track the live turn id (#585) so a Stop can target THIS turn.
			// Also reset liveModel/liveRequestedModel: the new turn's model is
			// unknown until its own model_info note arrives; without this, a
			// previous turn's reroute banner lingers even after the user aligns
			// their selection. Replay order preserves correctness: a backfill
			// replays turn.started then that turn's model_info.
			//
			// A new turn on top of an exhausted retry card is that card's resume
			// in flight: the button goes quiet ("Retrying…") but does NOT retire.
			// It only retires once a reply actually lands (markRetryAnswered) or
			// the user moves on (supersedeRetryCards) — the provider can take a
			// minute or two to answer, and a resume that fails again must leave
			// the way back on screen. Pure state, so a from_seq=0 replay agrees.
			const startedAgain = !!turnId && state.liveTurnId === turnId && !state.parked;
			const crashRetry = startedAgain && !event.continued;
			if (crashRetry) state = closeCrashedRun(state, event, seq, createdAt);
			// The log misses this turn's park: end its answer here, as the park would.
			else if (startedAgain) state = closeOpen(state);
			const arming = (d: Record<string, unknown> | undefined) =>
				!!d?.exhausted && !d.recovered && !d.superseded && !d.resuming;
			let messages = state.messages;
			let mayHaveLiveRetry = state.mayHaveLiveRetry;
			if (state.hasRetryCards && messages.some((m) => arming(retryCardData(m)))) {
				messages = messages.map((m) => {
					const d = retryCardData(m);
					return arming(d) ? { ...m, systemData: { ...d, resuming: true } } : m;
				});
				// A resuming card is live until a reply retires it.
				mayHaveLiveRetry = true;
			}
			// Match the projection's active-recipient boundary: parked work may be
			// unsettled, but a peer arriving there starts its own wake turn.
			const sessionActive = state.parked !== true && (
				state.isStreaming || Boolean(state.liveTurnId) ||
				state.activeTaskSummaries.some(task => task.status === 'running')
			);
			return {
				...state,
				messages,
				mayHaveLiveRetry,
				attemptStartSeq: seq,
				turnPrompt: crashRetry && state.turnPrompt ? { ...state.turnPrompt, retried: true } : undefined,
				runPrices: undefined,
				pendingAgentWake: (event.source === 'agent_message' || event.source === 'promotion') && !sessionActive,
				isStreaming: true,
				parked: false,
				liveTurnId: typeof event.turn_id === 'string' ? event.turn_id : state.liveTurnId,
				liveTurnProfileId:
					typeof event.profile_id === 'string' && event.profile_id ? event.profile_id : null,
				openLaunch: null,
				pendingPumpAck: null,
				pumpAckBuffer: '',
				liveModel: null,
				liveRequestedModel: null,
				liveProvider: null,
				liveRerouted: null,
				liveRerouteReason: null,
			};
		}

		case 'turn.parked': {
			// A turn parked on background work: not "streaming" but still live.
			let next = closeOpen({ ...state, isStreaming: false, parked: true });
			// turn.parked lands AFTER turn.completed (backend emits turn.completed
			// unconditionally, then the park gate emits turn.parked if background
			// work remains — session_runtime._finalize). So any card / task summary
			// the preceding turn.completed speculatively settled to 'completed'
			// (settleStaleBackgroundWork) was settled WRONGLY: the park proves that
			// work is still running. Restore those to 'running' so the ActiveTasks
			// strip / subagent card stay visible. Ids that got a genuine
			// terminal event since the settle were already dropped from the record
			// and are left settled.
			const { speculativelySettledCardIds: cardIds, speculativelySettledTaskIds: taskIds } = next;
			if (cardIds.length || taskIds.length) {
				let messages = next.messages;
				if (cardIds.length) {
					const revert = new Set(cardIds);
					messages = messages.map((m) =>
						revert.has(m.id) && m.type === 'subagent' && m.agentStatus === 'completed'
							? { ...m, agentStatus: 'running' as const }
							: m
					);
				}
				let activeTaskSummaries = next.activeTaskSummaries;
				if (taskIds.length) {
					const revert = new Set(taskIds);
					activeTaskSummaries = activeTaskSummaries.map((t) =>
						revert.has(t.id) && t.status === 'completed'
							? { ...t, status: 'running' as const }
							: t
					);
				}
				next = {
					...next,
					messages,
					activeTaskSummaries,
					mayHaveRunningSubagents: next.mayHaveRunningSubagents || cardIds.length > 0,
					speculativelySettledCardIds: [],
					speculativelySettledTaskIds: [],
				};
			}
			// Logs written before #320 was fixed: a parent's wake turn delivered a
			// worker's report with a terminal task.updated while the worker went
			// on, then parked on that same worker. The park (`task_ids`, the task
			// registry's running list) names it, so that settle was a delivered
			// report, not an ending: keep the agent on the running strip. Only an
			// agent settled 'completed' by a frame of THIS turn qualifies. Work
			// that really finished while the park was being written settles out
			// of turn (no turn id) and stays settled. The card is left alone: it
			// shows the report that was delivered.
			const parkTurn = str(event.turn_id);
			const settledIn = next.taskSettleTurnIds;
			const parkedOn = parkTurn && settledIn && Array.isArray(event.task_ids)
				? new Set(event.task_ids.filter((id): id is string =>
					typeof id === 'string' && !!id && settledIn[id] === parkTurn))
				: null;
			const revived = (t: Task) => !!parkedOn?.has(t.id) && t.kind === 'agent' && t.status === 'completed';
			if (parkedOn?.size && next.activeTaskSummaries.some(revived)) {
				next = {
					...next,
					activeTaskSummaries: next.activeTaskSummaries.map((t) =>
						revived(t) ? { ...t, status: 'running' as const } : t
					),
				};
			}
			return next;
		}

		case 'turn.completed': {
			// A resume that reached the end of a turn got its answer.
			state = withMissingPrice(withRetryAnswered(state), event.usage);
			// turn.completed fires unconditionally when the pump drains — background
			// work may still remain, in which case the park gate emits turn.parked
			// right after. Speculatively settle any still-'running' subagent card /
			// task summary that missed its terminal event (#609 self-heal); a
			// following turn.parked reverts that settle. See settleStaleBackgroundWork.
			const drained = settleStaleBackgroundWork(
				closeOpen({
					...state,
					isStreaming: false,
					parked: false,
					liveTurnId: null,
					liveTurnProfileId: null,
					pendingPumpAck: null,
					pumpAckBuffer: '',
					usage: obj(event.usage) ?? state.usage,
					outputTokensTotal: (state.outputTokensTotal ?? 0) + turnOutputTokens(event.usage),
					// A clean finish of another turn moves the transcript past every
					// earlier failure (#1175); a failed completion moves it past none,
					// and is a failure of its own turn.
					turnOutcomes: completedCleanly(event)
						? recordCleanFinish(state.turnOutcomes ?? NO_TURN_OUTCOMES, { seq, turnId: str(event.turn_id) })
						: recordFailure(state.turnOutcomes ?? NO_TURN_OUTCOMES, { turnId: str(event.turn_id), seq }),
				})
			);
			// A retry card left mid-count is finished business now — the turn
			// succeeded despite the empty responses. See settleRetryCards.
			const retrySettled = settleRetryCards(drained.messages, drained.hasRetryCards);
			const completed =
				retrySettled === drained.messages ? drained : { ...drained, messages: retrySettled };
			// SDK 0.2.126: a turn that stopped because it hit the configured
			// max-turns ceiling carries terminal_reason='max_turns'. Surface a
			// neutral (non-error) informational system card so the user knows the
			// response was truncated by the turn limit rather than finishing
			// naturally. Mirrors the turn.aborted error branch's appendMessage
			// mechanism, but with the gray 'info' subtype; systemData.content
			// feeds SystemMessage's default (neutral) renderer. The duplicate
			// guard defends against the same event folding twice on replay.
			if (str(event.terminal_reason) === 'max_turns') {
				const text =
					'Turn limit reached — the response stopped after hitting the ' +
					'configured maximum turns. Send a message to continue.';
				const last = completed.messages[completed.messages.length - 1];
				const duplicate =
					last?.role === 'system' &&
					last.systemSubtype === 'info' &&
					last.content === text;
				if (!duplicate) {
					return appendMessage(completed, {
						id: event.id,
						role: 'system',
						type: 'system',
						content: text,
						systemSubtype: 'info',
						systemData: { content: text },
						timestamp: createdAt || undefined,
					}, seq);
				}
			}
			if (str(event.terminal_reason) === 'safety_limit') {
				// Legacy replay compatibility for turns stored before automatic
				// safety termination was removed. New turns never emit this reason.
				const text =
					'Safety limit reached — this turn was halted before further model or tool ' +
					'spend. Review the warning above, then send a new message to continue.';
				const last = completed.messages[completed.messages.length - 1];
				if (!(last?.role === 'system' && last.content === text)) {
					return appendMessage(completed, {
						id: event.id,
						role: 'system',
						type: 'system',
						content: text,
						systemSubtype: 'warning',
						systemData: { content: text },
						timestamp: createdAt || undefined,
					}, seq);
				}
			}
			return completed;
		}

		case 'queue.cancelled': {
			const ids = Array.isArray(event.cancelled_turn_ids)
				? event.cancelled_turn_ids.filter((id): id is string => typeof id === 'string') : [];
			return { ...state, cancelledPeerTurnIds: [...new Set([...(state.cancelledPeerTurnIds ?? []), ...ids])] };
		}

		case 'turn.aborted': {
			const reason = str(event.reason);
			let next = dismissProseThrough(closeOpen(withMissingPrice(state, event.usage)), seq, seq, observe);
			if (reason === 'error') {
				// Both returns below spread `next`, so the failure is recorded once.
				next = { ...next, turnOutcomes: recordFailure(next.turnOutcomes ?? NO_TURN_OUTCOMES, { turnId: str(event.turn_id), seq }) };
			}
			if (reason === 'interrupt') {
				// Mark any still-running tool card as errored (mirrors the legacy
				// interrupt cleanup in message-sender).
				next = {
					...next,
					messages: next.messages.map((m) =>
						m.type === 'tool_use' && m.toolStatus === 'running'
							? { ...m, streaming: false, toolStatus: 'error' as const }
							: m.streaming
								? { ...m, streaming: false }
								: m
					),
				};
				// Mark the truncated assistant text as stopped. It is metadata,
				// not text: the reply renders a badge, and Copy takes only what
				// the model wrote.
				// Only mark output produced by THIS turn — scan back no further
				// than the last user message so a stop-before-first-output never
				// stamps a previous turn's response. A not-sent row is no barrier:
				// Stop writes it before this turn's terminal event arrives.
				const msgs = next.messages;
				let target = -1;
				let recorded = false;
				for (let i = msgs.length - 1; i >= 0; i--) {
					const m = msgs[i];
					// A reply an app note followed was complete too (keepReplyBeforeNote).
					if ((m.role === 'user' && !m.metadata?.not_sent) || m.metadata?.before_app_note) break;
					if (m.role === 'system' && m.systemSubtype === 'info' && m.content === STOPPED_BEFORE_REPLY) {
						recorded = true;
					}
					if (m.role === 'assistant' && m.type === 'text' && m.content.trim()) {
						target = i;
						break;
					}
				}
				if (target !== -1 && !msgs[target].metadata?.stopped) {
					const marked = [...msgs];
					marked[target] = {
						...marked[target],
						metadata: { ...marked[target].metadata, stopped: true },
					};
					next = { ...next, messages: marked };
				} else if (target === -1 && !recorded) {
					// No reply text to mark (stopped while thinking, or after
					// only tool calls): leave one neutral record instead, so the
					// stop survives a reload like the marker does (#1340). It is
					// folded from the durable event, so every device shows it;
					// the scan above keeps a replayed event from adding a second.
					next = appendMessage(next, {
						id: event.id,
						role: 'system',
						type: 'system',
						content: STOPPED_BEFORE_REPLY,
						systemSubtype: 'info',
						systemData: { content: STOPPED_BEFORE_REPLY },
						timestamp: createdAt || undefined,
					}, seq);
				}
			} else if (reason === 'error') {
				// Surface the abort's error message in the transcript (#606 item 2).
				// Spawn-time refusals (e.g. WorktreeUnavailableError) reach the log as
				// turn.aborted(reason='error', message=...) via turn_recorder's
				// extra_payload — without this, a viewer on a NON-runner device sees
				// streaming stop with no explanation. Rendered as the standard
				// error-styled system card (SystemMessage.svelte case 'error').
				//
				// Double-display note: on the RUNNER's own device the legacy WS
				// 'error' handler surfaces this same message as a transient BANNER
				// (activeSession.error), never a transcript message — so appending
				// here cannot duplicate a transcript entry. The guard below only
				// defends against the same/repeated event folding twice (replay).
				const message = str(event.message);
				if (message) {
					const last = next.messages[next.messages.length - 1];
					// A retry card that burned its last attempt IS this failure —
					// the abort is the cap being reached. Fold the error into the
					// card (which then offers Retry) rather than stacking a second
					// error card underneath saying the same thing.
					const retryData =
						last?.role === 'system' && last.systemSubtype === 'provider_retry'
							? (last.systemData as Record<string, unknown> | undefined)
							: undefined;
					const exhausted =
						!!retryData &&
						typeof retryData.attempt === 'number' &&
						typeof retryData.max_attempts === 'number' &&
						retryData.attempt >= retryData.max_attempts;
					if (exhausted) {
						// The freshly spent card owns Retry from here, so it starts
						// clean: whatever resume brought it about is over. Older
						// exhausted cards step aside rather than offering a second,
						// competing button for the same head.
						const folded: Record<string, unknown> = { ...retryData };
						for (const key of ABORT_REFUSAL_KEYS) delete folded[key];
						Object.assign(folded, abortRefusalFields(event, createdAt), { exhausted: true, error: message });
						delete folded.resuming;
						const lastIndex = next.messages.length - 1;
						const messages = next.messages.map((m, i) => {
							if (i === lastIndex) return { ...last, systemData: folded };
							const d = retryCardData(m);
							if (!d?.exhausted || d.recovered || d.superseded) return m;
							return { ...m, systemData: { ...d, superseded: true, resuming: false } };
						});
						return {
							...next,
							messages,
							isStreaming: false,
							parked: false,
							liveTurnId: null,
							liveTurnProfileId: null,
							pendingPumpAck: null,
							pumpAckBuffer: '',
						};
					}
					const duplicate =
						last?.role === 'system' &&
						last.systemSubtype === 'error' &&
						last.content === message;
					if (!duplicate) {
						const refusal = abortRefusalFields(event, createdAt);
						next = appendMessage(next, {
							id: event.id,
							role: 'system',
							type: 'system',
							content: message,
							systemSubtype: 'error',
							...(Object.keys(refusal).length ? { systemData: refusal } : {}),
							timestamp: createdAt || undefined,
						}, seq);
					}
				}
			}
			// Every abort that did NOT fold into an exhausted card lands here —
			// an interrupt, or an error that arrived without a retry card at the
			// cap. Any retry note still counting is over either way, so settle it
			// rather than leaving a spinner behind. See settleRetryCards. A resume
			// that died here answered nothing, so its card re-arms Retry.
			return {
				...next,
				messages: clearRetryResuming(
					settleRetryCards(next.messages, next.hasRetryCards),
					next.hasRetryCards
				),
				isStreaming: false,
				parked: false,
				liveTurnId: null,
				liveTurnProfileId: null,
				pendingPumpAck: null,
				pumpAckBuffer: '',
			};
		}

		case 'turn.usage':
			if (!syntheticTranscript) state = recordCallPrice(state, event.usage);
			return {
				...state,
				usage: obj(event.usage) ?? state.usage,
				// Only events that actually carry a snapshot move this — the
				// key is omitted from the payload when the engine had none, and
				// a later usage record must not blank the last known breakdown.
				contextUsage: obj(event.context_usage) ?? state.contextUsage,
			};

		// ── User message (+ optimistic reconcile) ───────────────────────
		case 'message.user': {
			// The live turn's own prompt: a steer and a "Not sent" row carry the
			// turn's id too, but always `checkpoint_backed: false`. A crash retry
			// used to record the prompt again; only that exact copy is left out.
			if (turnId && turnId === state.liveTurnId && event.checkpoint_backed !== false && !event.queued_turn_id) {
				const prompt = str(event.content);
				const copy = state.turnPrompt?.retried && state.turnPrompt.content === prompt;
				state = { ...state, turnPrompt: { content: prompt, retried: false } };
				if (copy) return markAttemptBoundary(state, seq);
			}
			// A not-sent row was never given to the model: it starts no turn and
			// ends no attempt, so what was streaming when Stop landed can still be
			// discarded after it.
			const startsAgentTurn = state.pendingAgentWake && !event.not_sent;
			if (startsAgentTurn) state = { ...state, pendingAgentWake: false };
			if (!syntheticTranscript && !event.not_sent) state = markAttemptBoundary(state, seq);
			// "Send now" cut the reply for this message: the answer is a new row
			// below it, not more of the row above.
			if (event.ends_reply === true) state = closeOpen(state);
			const content = str(event.content);

			// The app's own note to the agent (a check-in on long background work),
			// which the server cut out (transcript_replay._wire): no row for it.
			// Agent messages that rode the same prompt still show below.
			if (event.app_note === true) {
				state = { ...state, messages: keepReplyBeforeNote(state.messages) };
				if (!content) return { ...state, pendingPumpAck: null, pumpAckBuffer: '' };
			}

			// Background-task wake turns persist their synthesized prompt as a
			// message.user event whose body is one or more <task-notification>
			// XML blocks (turn_scheduler::_build_task_notification_prompt).
			// Render each as a collapsible "task notification" system card rather
			// than a raw user chat bubble. If the marker substring is present but
			// NOTHING parses, fall through to the normal user-bubble path below.
			if (content.includes('<task-notification>')) {
				const { blocks, outside } = splitTaggedBlocks(content, 'task-notification');
				if (blocks.length > 0) {
					const notifStamp = stampTs(event, createdAt);
					let next = state;
					let anyPump = false;
					blocks.forEach((block, i) => {
						const data = parseTaskNotification(block);
						if (data.kind === 'pump') anyPump = true;
						const msg: ChatMessage = {
							id: blocks.length === 1 ? event.id : `${event.id}-tn-${i}`,
							role: 'system',
							type: 'system',
							content: '',
							systemSubtype: 'task_notification',
							systemData: data,
							// The wake prompt itself (not a notice streamed mid-turn):
							// the transcript keeps it on screen like a steer (#835).
							metadata: { task_wake: true },
							timestamp: notifStamp || undefined,
						};
						next = appendMessage(next, msg, seq);
					});
					// Peer messages held while parked ride the same wake, after its
					// notifications (turn_scheduler::_unpark_prompt).
					const held = heldAgentDeliveries(outside);
					if (held) next = appendAgentDeliveries(next, held, event.id, notifStamp, seq, false);
					// A pump card arms "ok"-ack suppression for the live turn; a purely
					// own notification (or nothing pumped) clears any stale watch.
					return anyPump
						? { ...next, pendingPumpAck: next.liveTurnId, pumpAckBuffer: '' }
						: { ...next, pendingPumpAck: null, pumpAckBuffer: '' };
				}
				// substring present but no complete block parsed → safe fallback.
			}

			// A wake that delivers peer messages held while the session was parked
			// (a promotion, or an urgent message after held ones) records them inside
			// a harness <system-reminder>. Show one attributed agent message per peer
			// and never the reminder itself (#1618).
			if (content.includes('<system-reminder>')) {
				const held = heldAgentDeliveries(content);
				if (held) return appendAgentDeliveries(state, held, event.id, stampTs(event, createdAt), seq, true, startsAgentTurn);
			}

			// A real typed message (wake-turn notifications returned above): the
			// user chose to move on rather than retry, so any spent retry card
			// retires. Whatever this new prompt gets back is not its recovery.
			// A not-sent row is not a choice to move on: Stop wrote it, nothing ran.
			const superseded = event.not_sent ? state.messages : supersedeRetryCards(state.messages, state.hasRetryCards);
			if (superseded !== state.messages) state = { ...state, messages: superseded };

			const commandId = typeof event.command_id === 'string' ? event.command_id : null;
			// Whether a reconcile is even possible, both answered in O(1):
			//   - an OPTIMISTIC message is one the feed controller seeded outside
			//     the reducer, so it has no origin seq — which is exactly when the
			//     message count and the origin-map size disagree.
			//   - a DUPLICATE delivery of this same event (the case the `m.id ===
			//     event.id` branch below keeps idempotent) is one map lookup.
			// Without these, every backfilled user message scanned the whole
			// transcript twice — O(N²) over a replay, for nothing.
			const reconcilable =
				state.messages.length !== state.messageOriginSeq.size ||
				state.messageOriginSeq.has(event.id);
			// A row is only a reconcile target while the server has not confirmed it
			// (an optimistic send has no origin seq) or when this very event is
			// being delivered again. A confirmed row is a real earlier message and
			// must never absorb a different event: a command id is NOT unique per
			// message — a mid-turn steer could carry its turn's id, the same one
			// the turn's opening message has — and absorbing it overwrote that
			// opening message with the steer while the optimistic copy stayed, so
			// the steer rendered twice (#2016).
			const unconfirmed = (m: ChatMessage) => m.id === event.id || !state.messageOriginSeq.has(m.id);
			// 1. Reconcile against an optimistic message with a matching command_id.
			let idx = -1;
			if (commandId && reconcilable) {
				idx = state.messages.findIndex(
					(m) => m.role === 'user' && m.commandId === commandId && unconfirmed(m)
				);
			}
			// 2. Fallback: the same text on a row the server has not confirmed yet
			//    (an optimistic send has no origin seq), or a repeat delivery of
			//    this very event. No clock is compared (#1800): the optimistic row
			//    is stamped by the browser and `created_at` by the worker running
			//    the session — on a chat that runs on another worker those clocks
			//    can differ by more than any window, which rendered the owner's
			//    message twice. A row that already has an origin seq is a real
			//    earlier message and must never absorb a second identical send.
			if (idx === -1 && reconcilable) {
				idx = state.messages.findIndex(
					(m) => m.role === 'user' && m.content === content && unconfirmed(m)
				);
			}
			// 3. Server-vs-server repair: logs written before the backfill fix
			//    (history_backfill._without_pending_prompt) carry the first user
			//    message twice — once seeded by the legacy backfill
			//    (turn_id 'backfill'), once by the turn recorder. Absorb the
			//    recorder's copy onto the adjacent backfill copy so those
			//    sessions render one bubble. Deliberately outside the
			//    `reconcilable` gate (both copies are real persisted events, so
			//    the origin map is balanced) and O(1): only the LAST message
			//    qualifies, which is exactly where the backfill copy sits when
			//    the duplicate follows it.
			if (idx === -1) {
				const last = state.messages[state.messages.length - 1];
				if (last && last.role === 'user' && last.turnId === 'backfill' && last.content === content) {
					idx = state.messages.length - 1;
				}
			}
			const stamp = stampTs(event, createdAt);
			// Pin the sending agent at creation time: the event's own profile wins,
			// then the optimistic message's (the reconcile branch already knows who
			// sent it), then the live turn's.
			const senderProfileId =
				str(event.profile_id) ||
				(idx >= 0 ? state.messages[idx].profileId : '') ||
				state.liveTurnProfileId ||
				'';
			// `turnId` is the owning turn, straight off the envelope. A message
			// steered into a running turn (turn_recorder::record_steered_user_message)
			// carries THAT turn's id rather than opening one of its own, which is how
			// the transcript tells a mid-turn prompt from a turn-initiating one.
			const uploadPaths = Array.isArray(event.upload_paths)
				&& event.upload_paths.length > 0
				&& event.upload_paths.every((path) => typeof path === 'string' && path.length > 0)
				? event.upload_paths : null;
			const userMsg = (id: string): ChatMessage => ({
				id,
				role: 'user',
				type: 'text',
				content,
				timestamp: stamp || undefined,
				...(turnId ? { turnId } : {}),
				...((startsAgentTurn || event.not_sent || uploadPaths) ? { metadata: {
					...(startsAgentTurn ? { agent_wake: true } : {}),
					...(uploadPaths ? { upload_paths: uploadPaths,
                            ...(str(event.upload_owner_id) && str(event.id) ? { upload_references: uploadPaths.map((path, index) => ({
                                owner_id: str(event.upload_owner_id), event_id: str(event.id), index, path
                            })) } : {}) } : {}),
					...(event.not_sent ? {
						not_sent: true, not_sent_id: event.id,
						// The turn still running when Stop wrote this row (see not-sent-hold).
						...(state.liveTurnId ? { not_sent_during_turn: state.liveTurnId } : {}),
					} : {}),
				} } : {}),
				...(typeof event.queued_turn_id === 'string' ? { queuedTurnId: event.queued_turn_id } : {}),
				...(str(event.uuid) ? { jsonlUuid: str(event.uuid) } : {}),
				...(typeof event.checkpoint_backed === 'boolean' ? { checkpointBacked: event.checkpoint_backed } : {}),
				...(commandId ? { commandId } : {}),
				...(senderProfileId ? { profileId: senderProfileId } : {}),
			});
			if (idx >= 0) {
				// Replace in place — keep the optimistic id for stable Svelte keying.
				// The reconciled message now has an origin seq (it is no longer a
				// pending optimistic message), so it participates in rewinds.
				const keepId = state.messages[idx].id;
				const messages = [...state.messages];
				// Remember the server id the row carries after a reload, so state
				// keyed by it (transcript folds) can be remapped onto it.
				messages[idx] = keepId === event.id ? userMsg(keepId) : { ...userMsg(keepId), serverId: event.id };
				return {
					...state,
					messages,
					messageOriginSeq: withMessageOrigin(state, keepId, seq),
					pendingPumpAck: null,
					pumpAckBuffer: '',
				};
			}
			return { ...appendMessage(state, userMsg(event.id), seq), pendingPumpAck: null, pumpAckBuffer: '' };
		}

		// ── Assistant text / thinking deltas ────────────────────────────
		case 'assistant.text_delta': {
			// First real token back — a resume that was in flight has recovered.
			state = withRetryAnswered(state);
			const text = str(event.text);
			let next = closeOpenThinking(state);
			// Quiet-pump suppression: while watching the live pump turn's reply,
			// buffer assistant text instead of rendering it. As long as the
			// accumulation is still an ack-prefix it stays hidden (no message
			// created — avoids any visible flash / renderer leak). The instant it
			// exceeds the prefix (the model is narrating/acting) reveal the whole
			// buffer as a normal streaming message and stop watching. (R5a/R5b)
			if (next.pendingPumpAck && next.pendingPumpAck === next.liveTurnId && !next.openTextId) {
				const buffer = next.pumpAckBuffer + text;
				if (isAckPrefix(buffer)) {
					return { ...next, pumpAckBuffer: buffer };
				}
				const revealId = `text-${event.id}`;
				const revealMsg: ChatMessage = {
					id: revealId,
					role: 'assistant',
					type: 'text',
					content: buffer,
					streaming: true,
					timestamp: createdAt || undefined,
					...logPosition(next, event),
					...(next.liveTurnProfileId ? { profileId: next.liveTurnProfileId } : {}),
					...answeredModel(next),
				};
				return {
					...appendMessage({ ...next, pendingPumpAck: null, pumpAckBuffer: '' }, revealMsg, seq),
					openTextId: revealId,
				};
			}
			if (next.openTextId) {
				const open = next.messages.findLast((m) => m.id === next.openTextId);
				return {
					...next,
					// The folded text's position advances to THIS delta: the
					// last contributing event, not the first (messageOriginSeq).
					messages: replaceById(next.messages, next.openTextId, {
						content: (open?.content ?? '') + text,
						...logPosition(next, event),
					}),
				};
			}
			const id = `text-${event.id}`;
			const msg: ChatMessage = {
				id,
				role: 'assistant',
				type: 'text',
				content: text,
				streaming: true,
				timestamp: createdAt || undefined,
				...logPosition(next, event),
				...(next.liveTurnProfileId ? { profileId: next.liveTurnProfileId } : {}),
				...answeredModel(next),
			};
			return { ...appendMessage(next, msg, seq), openTextId: id };
		}

		// ── Closed assistant message (never merges/opens a stream) ───────
		case 'message.assistant': {
			const content = str(event.content);
			if (syntheticTranscript) {
				// Speech is a separate closed bubble, not the end (or recovery) of
				// the backend's current text/thinking stream.
				return appendMessage(state, {
					id: event.id, role: 'assistant', type: 'text', content,
					streaming: false, turnId: str(event.turn_id),
					timestamp: stampTs(event, createdAt) || undefined,
					...logPosition(state, event),
					...(str(event.model) ? { metadata: { model: str(event.model) } } : {}),
				}, seq);
			}
			const kind = str(event.kind) === 'thinking' ? 'thinking' : 'text';
			// Quiet-pump suppression, closed / no-delta path (R8 replay parity):
			// a closed assistant text arriving while we watch the live pump turn is
			// dropped entirely when it is either an exact "ok" ack OR empty /
			// whitespace-only. The empty case covers the new silent no-reply
			// instruction — the model ends the turn with no text — so a whitespace-
			// only closed bubble never leaks into the transcript.
			if (
				kind === 'text' &&
				state.pendingPumpAck &&
				state.pendingPumpAck === state.liveTurnId &&
				(isAckContent(content) || content.trim() === '')
			) {
				return { ...closeOpen(state), pendingPumpAck: null, pumpAckBuffer: '' };
			}
			// A closed bubble is a reply too, so a retry in flight is answered and
			// its card retires here instead of waiting for end of turn. The pump
			// branch above returned early: an "ok" ack or an empty bubble is NOT an
			// answer, and the empty case is the very condition that triggers a
			// retry — settling on it would close the card over another failure.
			if (content.trim() !== '') state = withRetryAnswered(state);
			// Always a CLOSED bubble: close any open stream first, then append.
			// It must never merge into or reopen a streaming text/thinking msg.
			const next = closeOpen(state);
			const metadata: Record<string, unknown> = {};
			if (str(event.model)) metadata.model = str(event.model);
			const msg: ChatMessage = {
				id: event.id,
				role: 'assistant',
				type: kind,
				content,
				streaming: false,
				timestamp: stampTs(event, createdAt) || undefined,
				...(kind === 'text' ? logPosition(next, event) : {}),
				...(kind === 'thinking' && str(event.subtype) ? { thinkingSubtype: str(event.subtype) } : {}),
				...(str(event.uuid) ? { jsonlUuid: str(event.uuid) } : {}),
				...(str(event.profile_id) ? { profileId: str(event.profile_id) } : {}),
				...(Object.keys(metadata).length ? { metadata } : {}),
			};
			// A rendered (non-ack) closed text means the model narrated → stop
			// watching. Thinking closes never clear the watch (mirror deltas).
			const settled = appendMessage(next, msg, seq);
			return kind === 'text'
				? { ...settled, pendingPumpAck: null, pumpAckBuffer: '' }
				: settled;
		}

		case 'assistant.thinking_delta': {
			// Thinking counts too: the provider is answering.
			state = withRetryAnswered(state);
			const text = str(event.text);
			const subtype = str(event.subtype) || undefined;
			let next = closeOpenText(state);
			if (next.openThinkingId) {
				const open = next.messages.findLast((m) => m.id === next.openThinkingId);
				// The provider's summary and its reasoning text are different
				// voices: a subtype change closes the open block and opens a
				// new one rather than gluing the two under one label.
				if ((open?.thinkingSubtype ?? undefined) === subtype) {
					return {
						...next,
						messages: replaceById(next.messages, next.openThinkingId, {
							content: joinThinking(open?.content ?? '', text),
						}),
					};
				}
				next = closeOpenThinking(next);
			}
			const id = `thinking-${event.id}`;
			const msg: ChatMessage = {
				id,
				role: 'assistant',
				type: 'thinking',
				content: text,
				streaming: true,
				timestamp: createdAt || undefined,
				...(subtype ? { thinkingSubtype: subtype } : {}),
				...(next.liveTurnProfileId ? { profileId: next.liveTurnProfileId } : {}),
			};
			return { ...appendMessage(next, msg, seq), openThinkingId: id };
		}

		// ── Tool cards ──────────────────────────────────────────────────
		case 'tool.use': {
			const toolUseId = str(event.tool_use_id);
			if (!toolUseId) return state;
			// The model acted, so a resume in flight has its answer.
			state = withRetryAnswered(state);
			// A tool use means the model is acting → stop watching for an "ok" ack.
			let next = { ...closeOpen(state), pendingPumpAck: null, pumpAckBuffer: '' };
			const input = obj(event.input);
			const screenshot = scopedScreenshot(event.screenshot, event.session_id);
			const existing = findByToolId(next.messages, toolUseId, next.messageOriginSeq);
			if (existing) {
				// Card already created by an earlier input_delta — fill in name/input.
				return {
					...next,
					messages: replaceById(next.messages, existing.id, {
						toolName: str(event.name),
						...(input ? { toolInput: input } : {}),
						...(screenshot ? { toolScreenshot: screenshot } : {}),
						...(waitsBehindStarted(next, existing) ? { toolQueued: true } : {}),
					}),
				};
			}
			const msg: ChatMessage = {
				id: `tooluse-${toolUseId}`,
				role: 'assistant',
				type: 'tool_use',
				content: '',
				toolName: str(event.name),
				toolId: toolUseId,
				toolStatus: 'running',
				streaming: true,
				timestamp: stampTs(event, createdAt) || undefined,
				...(input ? { toolInput: input } : {}),
				...(screenshot ? { toolScreenshot: screenshot } : {}),
				// A voice research card outlives a dropped agent attempt.
				...(syntheticTranscript ? { turnId } : {}),
				...(waitsBehindStarted(next) ? { toolQueued: true } : {}),
			};
			return appendMessage(next, msg, seq);
		}

		// The engine reached this call. The calls made after it wait their turn
		// until their own start; an engine that sends no starts queues nothing.
		case 'tool.started': {
			const toolUseId = str(event.tool_use_id);
			const card = toolUseId && findByToolId(state.messages, toolUseId, state.messageOriginSeq);
			if (!card || card.toolStatus !== 'running') return state;
			const from = state.messages.indexOf(card);
			return {
				...state,
				openLaunch: null, // never read-only, so nothing starts before it ends
				messages: state.messages.map((m, i) => {
					if (i === from) return { ...m, toolStarted: true, toolQueued: false };
					const waits = i > from && m.type === 'tool_use' && m.toolStatus === 'running'
						&& !m.toolStarted && !m.toolQueued && m.toolInput !== undefined;
					return waits ? { ...m, toolQueued: true } : m;
				}),
			};
		}

		case 'tool.input_delta': {
			const toolUseId = str(event.tool_use_id);
			const partial = str(event.partial_json);
			const deltaToolName = str(event.name);
			if (!toolUseId) return state;
			const existing = findByToolId(state.messages, toolUseId, state.messageOriginSeq);
			if (existing) {
				return {
					...state,
					messages: replaceById(state.messages, existing.id, {
						partialToolInput: (existing.partialToolInput ?? '') + partial,
						// A placeholder opened by an earlier nameless delta gets
						// its label as soon as one arrives. Never overwrites a
						// name already set — tool.use is authoritative.
						...(deltaToolName && !existing.toolName
							? { toolName: deltaToolName }
							: {}),
					}),
				};
			}
			// A background subagent launch emits input_delta for the launch
			// tool_use block but never tool.use/tool.result. Once the subagent
			// card exists for that id (launch tool_use_id == task_id), the card
			// is the rendering surface — do not recreate the orphan placeholder.
			if (findSubagentByTask(state.messages, toolUseId, state.messageOriginSeq)) return state;
			// input_delta before the tool.use envelope: open a placeholder card.
			const next = closeOpen(state);
			const msg: ChatMessage = {
				id: `tooluse-${toolUseId}`,
				role: 'assistant',
				type: 'tool_use',
				content: '',
				// Named from the first fragment when the producer knows it, so
				// the card reads "Write" while the file content streams in
				// rather than sitting anonymous until the call completes.
				toolName: deltaToolName,
				toolId: toolUseId,
				toolStatus: 'running',
				streaming: true,
				partialToolInput: partial,
				timestamp: createdAt || undefined,
				...(syntheticTranscript ? { turnId } : {}),
			};
			return appendMessage(next, msg, seq);
		}

		case 'tool.result': {
			// Results come after a model attempt completed: the next one starts here.
			if (!syntheticTranscript) state = markAttemptBoundary(state, seq);
			const toolUseId = str(event.tool_use_id);
			if (!toolUseId) return state;
			const existing = findByToolId(state.messages, toolUseId, state.messageOriginSeq);
			if (!existing) {
				if (state.openLaunch === toolUseId) state = { ...state, openLaunch: null };
				// A Task launch that fails before spawning a worker may surface ONLY
				// as an error/rejection tool.result joined to the card by toolId —
				// without this belt the card spins forever.
				const card = findSubagentByTask(state.messages, toolUseId, state.messageOriginSeq);
				if (!card || card.agentStatus !== 'running') return state;
				const preview = str(event.content_preview);
				let errorText: string | null = event.is_error ? preview : null;
				const trimmed = preview.trim();
				if (trimmed.startsWith('{')) {
					try {
						const parsed = JSON.parse(trimmed);
						if (parsed && typeof parsed === 'object' && parsed.ok === false) {
							errorText = parsed.error != null ? String(parsed.error) : preview;
						}
					} catch {
						/* not JSON — fall back to the is_error verdict above */
					}
				}
				if (errorText === null) return state; // non-failure: settles via its own events
				const children = (card.agentChildren ?? []).map((c) =>
					c.streaming ? { ...c, streaming: false } : c
				);
				const speculativelySettledCardIds = state.speculativelySettledCardIds.includes(card.id)
					? state.speculativelySettledCardIds.filter((c) => c !== card.id)
					: state.speculativelySettledCardIds;
				return {
					...state,
					speculativelySettledCardIds,
					messages: replaceById(state.messages, card.id, {
						agentStatus: 'error',
						agentChildren: children,
						content: errorText,
					}),
				};
			}
			const rawResult = str(event.content_preview);
			// On an API rejection (#612), swap the raw provider error text for a
			// friendly message when we confidently recognize it; otherwise keep the
			// raw preview (conservative — a miss degrades to today's passthrough).
			const toolResult = event.is_error
				? classifyToolRejection(rawResult) ?? rawResult
				: rawResult;
			// A screenshot result (browser/computer-use image block) arrives as a
			// content-addressed artifact hash — surface it on the tool card so the
			// image renders below the call. Keep an existing toolScreenshot (e.g.
			// a backfilled data URI stamped on tool.use) if one is already set.
			const screenshotUrl = existing.toolScreenshot
				? undefined
				: artifactScreenshotUrl(event.artifact_hashes, event.session_id);
			return {
				...state,
				messages: replaceById(state.messages, existing.id, {
					toolResult,
					toolStatus: event.is_error ? 'error' : 'complete',
					streaming: false,
					...(screenshotUrl ? { toolScreenshot: screenshotUrl } : {}),
				}),
			};
		}

		// ── Subagent card (correlated by task_id) ───────────────────────
		case 'subagent.started': {
			const taskId = str(event.task_id);
			if (!taskId) return state;
			let next = closeOpen(state);
			if (findSubagentByTask(next.messages, taskId, next.messageOriginSeq)) return next; // idempotent
			// Reverse ordering of the same fluid dispatch: the worker-keyed card
			// already landed and absorbed THIS launch id, so a late launch-keyed
			// `subagent.started` would duplicate it. The surviving card records the
			// absorption on agentLaunchToolUseId — treat it as the idempotency key.
			if (next.messages.some((m) => m.type === 'subagent' && m.agentLaunchToolUseId === taskId))
				return next;
			// The launch tool_use block emitted only tool.input_delta (never
			// tool.use/tool.result), opening a `tooluse-${taskId}` placeholder
			// that would spin forever. The subagent card is the designed surface
			// for the launch — drop the orphan placeholder now the card exists.
			// Fluid-leg Task workers key task_id on the WORKER session id, so the
			// model's actual launch tool_use_id rides separately as
			// launch_tool_use_id — absorb that block too, or the transcript shows
			// both a Task tool call and the worker card for one dispatch. That id
			// may also already carry a full subagent CARD (the in-stream
			// `subagent.started` keyed on the model's Task tool_use_id fired first
			// on the native leg): absorb it as well — drop it and inherit its
			// children below — so one dispatch renders exactly one card.
			// Swarm children share one aggregate launch id. Its workflow card
			// owns the graph and must survive every child's individual receipt.
			const launchToolUseId = str(event.launch_tool_use_id);
			const absorbedCard = launchToolUseId
				? next.messages.find((m) => m.type === 'subagent' && m.toolId === launchToolUseId)
				: undefined;
			const launchCall = launchToolUseId
				? findByToolId(next.messages, launchToolUseId, next.messageOriginSeq)
				: undefined;
			if (launchCall?.toolStarted && launchCall.toolStatus === 'running' && !isSwarmTool(launchCall.toolName ?? '')) {
				next = { ...next, openLaunch: launchToolUseId };
			}
			// Id first: this runs over every row once per started task, and the
			// swarm test allocates for each tool row it reads.
			next = withoutMessages(next, (m) =>
				(m.type === 'tool_use' &&
					(m.toolId === taskId || (!!launchToolUseId && m.toolId === launchToolUseId)) &&
					!isSwarmTool(m.toolName ?? '')) ||
				(!!absorbedCard && m.id === absorbedCard.id)
			);
			// The absorbed card no longer exists, so a following turn.parked could
			// never revive it — drop its id from the speculative-settle record.
			if (absorbedCard && next.speculativelySettledCardIds.includes(absorbedCard.id)) {
				next = {
					...next,
					speculativelySettledCardIds: next.speculativelySettledCardIds.filter(
						(c) => c !== absorbedCard.id
					),
				};
			}
			const msg: ChatMessage = {
				id: `subagent-${taskId}`,
				role: 'assistant',
				type: 'subagent',
				content: '',
				toolId: taskId,
				agentId: typeof event.agent_id === 'string' ? event.agent_id : undefined,
				// Older app workers used the session ID as both join keys and
				// carried a separate launch ID. Native SDK IDs alone are not links.
				agentSessionId: str(event.worker_session_id) ||
					(event.agent_id === taskId && launchToolUseId && launchToolUseId !== taskId
						? taskId : undefined),
				agentType: typeof event.agent_type === 'string' ? event.agent_type : undefined,
				// The dispatched agent's display NAME — the card's identity, with
				// agentType (the model slug) demoted to a secondary chip.
				agentName:
					typeof event.agent_name === 'string' && event.agent_name
						? event.agent_name
						: undefined,
				agentDescription: typeof event.description === 'string' ? event.description : undefined,
				agentPrompt: typeof event.prompt_preview === 'string' ? event.prompt_preview : undefined,
				agentStatus: 'running',
				agentChildren: absorbedCard?.agentChildren ?? [],
				agentLaunchToolUseId: launchToolUseId || undefined,
				// A task.updated that landed before the card already named the model.
				agentModel: taskModelFor(next.activeTaskSummaries, taskId, launchToolUseId) ?? absorbedCard?.agentModel,
				timestamp: createdAt || undefined,
			};
			return appendMessage(next, msg, seq);
		}

		case 'subagent.progress': {
			const taskId = str(event.task_id);
			const card = findSubagentByTask(state.messages, taskId, state.messageOriginSeq);
			if (!card) return state;
			const kind = str(event.kind);
			const children = [...(card.agentChildren ?? [])];
			const payload = obj(event.payload) ?? {};
			if (kind === 'tool_use') {
				children.push({
					id: event.id,
					type: 'tool_use',
					content: '',
					toolName: str(payload.name ?? payload.tool_name),
					toolId: str(payload.tool_use_id ?? payload.id) || undefined,
					toolInput: obj(payload.input),
					toolStatus: 'running',
				});
			} else if (kind === 'tool_result') {
				const resultText = str(payload.output ?? payload.content ?? event.note);
				const targetToolId = str(payload.tool_use_id ?? payload.id);
				const screenshotUrl = artifactScreenshotUrl(payload.artifact_hashes, event.session_id);
				// Merge into the matching tool_use child when identifiable.
				let merged = false;
				if (targetToolId) {
					for (let i = children.length - 1; i >= 0; i--) {
						if (children[i].type === 'tool_use' && children[i].toolId === targetToolId) {
							children[i] = {
								...children[i],
								toolResult: resultText,
								toolStatus: payload.is_error ? 'error' : 'complete',
								...(screenshotUrl ? { toolScreenshot: screenshotUrl } : {}),
							};
							merged = true;
							break;
						}
					}
				}
				if (!merged) {
					children.push({
						id: event.id,
						type: 'tool_result',
						content: resultText,
						toolName: str(payload.name ?? payload.tool_name) || undefined,
						...(screenshotUrl ? { toolScreenshot: screenshotUrl } : {}),
					});
				}
			} else {
				// chunk (or unknown): accumulate streamed text into a trailing text child.
				const text = str(event.note ?? payload.text ?? payload.content);
				if (!text) return state;
				const last = children[children.length - 1];
				if (last && last.type === 'text' && last.streaming) {
					children[children.length - 1] = { ...last, content: last.content + text };
				} else {
					children.push({ id: event.id, type: 'text', content: text, streaming: true });
				}
			}
			// Re-open belt: progress only ever flows while the agent genuinely
			// works, so any progress after a premature settle (from a terminal
			// chip that landed early) must re-open the card. Only 'completed'
			// re-opens — never 'error'/'killed' (those are authoritative).
			const reopen = card.agentStatus === 'completed' ? { agentStatus: 'running' as const } : {};
			return {
				...state,
				messages: replaceById(state.messages, card.id, { agentChildren: children, ...reopen }),
				mayHaveRunningSubagents: state.mayHaveRunningSubagents || card.agentStatus === 'completed',
			};
		}

		case 'subagent.completed': {
			const taskId = str(event.task_id);
			const card = findSubagentByTask(state.messages, taskId, state.messageOriginSeq);
			if (!card) return state;
			const status = str(event.status);
			const agentStatus = subagentTerminalStatus(status);
			// Finalize any streaming children.
			const children = (card.agentChildren ?? []).map((c) =>
				c.streaming ? { ...c, streaming: false } : c
			);
			// Genuine terminal for this card: drop it from the speculative-settle
			// record so a following turn.parked cannot revive it to 'running'.
			const speculativelySettledCardIds = state.speculativelySettledCardIds.includes(card.id)
				? state.speculativelySettledCardIds.filter((c) => c !== card.id)
				: state.speculativelySettledCardIds;
			// The worker's authoritative token counts, when the feed forwarded
			// them — ProviderAgent worker cards rendered no usage row at all.
			const usage = obj(event.usage);
			// The full report (`result`, up to 64 KiB) when the backend sends it;
			// otherwise the 2,000-character `result_preview`. The card says the
			// report goes on in the transcript when the backend reports a cut, or
			// when only a preview arrived and it carries the feed's clip mark.
			const fullReport = str(event.result);
			const preview = str(event.result_preview);
			const agentReportTruncated =
				event.result_truncated === true ||
				(!fullReport && preview.length >= SUBAGENT_PREVIEW_CHARS && preview.endsWith('…'));
			return {
				...state,
				speculativelySettledCardIds,
				messages: replaceById(state.messages, card.id, {
					agentStatus,
					agentChildren: children,
					content: fullReport || preview,
					agentReportTruncated,
					...(usage ? { agentUsage: usage as ChatMessage['agentUsage'] } : {}),
				}),
			};
		}

		// ── Team-member card (correlated by team_name + teammate_name) ──
		case 'team.member_started': {
			const teamName = str(event.team_name);
			const teammateName = str(event.teammate_name);
			if (!teamName || !teammateName) return state;
			const next = closeOpen(state);
			if (findTeamMember(next.messages, teamName, teammateName)) return next; // idempotent
			const msg: ChatMessage = {
				id: teamMemberId(teamName, teammateName),
				role: 'assistant',
				type: 'team_member',
				content: '',
				teamName,
				teammateName,
				teammateStatus: 'running',
				agentChildren: [],
				...(str(event.description) ? { agentDescription: str(event.description) } : {}),
				...(str(event.prompt) ? { agentPrompt: str(event.prompt) } : {}),
				timestamp: stampTs(event, createdAt) || undefined,
			};
			return appendMessage(next, msg, seq);
		}

		case 'team.member_progress': {
			const teamName = str(event.team_name);
			const teammateName = str(event.teammate_name);
			const card = findTeamMember(state.messages, teamName, teammateName);
			if (!card) return state;
			const before = card.agentChildren ?? [];
			const children = accumulateProgressChild(before, event, str(event.kind), obj(event.payload) ?? {});
			if (children === before) return state; // empty chunk: no-op
			return { ...state, messages: replaceById(state.messages, card.id, { agentChildren: children }) };
		}

		case 'team.member_completed': {
			const teamName = str(event.team_name);
			const teammateName = str(event.teammate_name);
			const card = findTeamMember(state.messages, teamName, teammateName);
			if (!card) return state;
			const status = str(event.status);
			const teammateStatus: TeammateStatus =
				status === 'completed' ? 'completed' : status === 'killed' ? 'killed' : 'error';
			const children = (card.agentChildren ?? []).map((c) => (c.streaming ? { ...c, streaming: false } : c));
			const patch: Partial<ChatMessage> = { teammateStatus, agentChildren: children };
			const resultPreview = str(event.result_preview);
			if (resultPreview) patch.content = resultPreview;
			const usage = obj(event.usage);
			if (usage) patch.agentUsage = usage as ChatMessage['agentUsage'];
			return { ...state, messages: replaceById(state.messages, card.id, patch) };
		}

		// ── Background task summaries (parked visibility / tasks panel) ──
		case 'task.updated': {
			const taskId = str(event.task_id);
			if (!taskId) return state;
			const status = mapTaskStatus(str(event.state));
			const existing = state.activeTaskSummaries.find((t) => t.id === taskId);
			// The backend stamps the registry kind ("agent" | "shell") onto
			// task.updated frames; fall back to the existing summary's kind, then
			// 'agent' (older logs carry no kind at all).
			const kind: Task['kind'] =
				event.kind === 'shell' || event.kind === 'agent'
					? event.kind
					: (existing?.kind ?? 'agent');
			const summary: Task = {
				id: taskId,
				subject: typeof event.description === 'string' ? event.description : existing?.subject ?? '',
				status,
				kind,
				summary: typeof event.summary === 'string' ? event.summary : existing?.summary ?? null,
				toolUseId: typeof event.tool_use_id === 'string' ? event.tool_use_id : existing?.toolUseId ?? null,
				// New assignments reuse the task id, but not its original clock.
				// Explicit registry time also fixes resumes whose prior terminal was lost.
				startedAt: str(event.started_at) ||
					(status === 'running' && existing?.status !== 'running'
						? createdAt : existing?.startedAt) || createdAt,
				updatedAt: createdAt || existing?.updatedAt || '',
			};
			// A remote Task child names its worker (additive; local tasks carry none).
			const workerName = str(event.worker_name);
			if (workerName) summary.worker = { name: workerName };
			else if (existing?.worker) summary.worker = existing.worker;
			// The model a Task worker runs on (#1827): kept across later frames
			// that omit it, so the label never flickers off a running row.
			const model = str(event.model);
			if (model) summary.model = model;
			else if (existing?.model) summary.model = existing.model;
			const activeTaskSummaries = existing
				? state.activeTaskSummaries.map((t) => (t.id === taskId ? summary : t))
				: [...state.activeTaskSummaries, summary];
			const taskOriginSeq = withOrigin(state.taskOriginSeq, taskId, seq);
			const settleTurn = status === 'running' ? '' : str(event.turn_id);
			let taskSettleTurnIds = state.taskSettleTurnIds;
			if ((taskSettleTurnIds?.[taskId] ?? '') !== settleTurn) {
				taskSettleTurnIds = { ...taskSettleTurnIds };
				if (settleTurn) taskSettleTurnIds[taskId] = settleTurn;
				else delete taskSettleTurnIds[taskId];
			}
			let messages = state.messages;
			let speculativelySettledCardIds = state.speculativelySettledCardIds;
			let speculativelySettledTaskIds = state.speculativelySettledTaskIds;
			// The joined subagent card shows the model too (#1827), and whether its
			// start is still Queued behind database pressure (#583).
			const queued = status === 'running' && isQueuedSummary(summary.summary);
			if (summary.model || queued || isQueuedSummary(existing?.summary)) {
				const card =
					(summary.toolUseId
						? findSubagentByTask(messages, summary.toolUseId, state.messageOriginSeq)
						: undefined) ?? findSubagentByTask(messages, taskId, state.messageOriginSeq);
				const patch: Partial<ChatMessage> = {};
				if (card && summary.model && card.agentModel !== summary.model) patch.agentModel = summary.model;
				if (card && !!card.agentQueued !== queued) patch.agentQueued = queued;
				if (card && Object.keys(patch).length) messages = replaceById(messages, card.id, patch);
			}
			// A background subagent finishing BETWEEN turns reports only via this
			// chip (the drain pump dispatches no subagent.completed), so a
			// terminal update must also settle the joined subagent card — else a
			// replay leaves it spinning forever. Join through tool_use_id (the
			// card key); never downgrade a card subagent.completed already
			// settled with its richer result.
			if (status === 'completed' || status === 'error' || status === 'killed') {
				({ messages, speculativelySettledCardIds, speculativelySettledTaskIds } =
					settleTaskPresentation({ ...state, messages, speculativelySettledCardIds, speculativelySettledTaskIds }, summary));
			}
			return {
				...state,
				messages,
				activeTaskSummaries,
				taskOriginSeq,
				taskSettleTurnIds,
				speculativelySettledCardIds,
				speculativelySettledTaskIds,
			};
		}

		// A Plan update is a historical event snapshot, not an execution task or
		// a live view of the session's latest API state. Replaying this same fold
		// on the server hydrates cold transcripts without a parallel feed/store.
		case 'plan.updated': {
			const plan = obj(event.plan);
			if (!plan || plan.version !== 1 || event.status_source !== 'model_reported' ||
				typeof plan.generation !== 'number' || !Number.isSafeInteger(plan.generation) || plan.generation < 1 ||
				typeof plan.revision !== 'number' || !Number.isSafeInteger(plan.revision) || plan.revision < 1 ||
				typeof plan.goal !== 'string' || typeof plan.done_when !== 'string' ||
				!Array.isArray(plan.tasks) || plan.tasks.length > 50) return state;
			if (state.messageOriginSeq.has(event.id)) return state;
			return appendMessage(closeOpen(state), {
				id: event.id,
				role: 'system',
				type: 'system',
				content: '',
				systemSubtype: 'session_plan',
				// Transport payloads are JSON. Disown nested task/evidence arrays so
				// a later revision or caller cannot rewrite an older event's card.
				systemData: { plan: JSON.parse(JSON.stringify(plan)), status_source: 'model_reported' },
				seq,
				...(turnId ? { turnId } : {}),
				timestamp: stampTs(event, createdAt) || undefined,
			}, seq);
		}

		// ── System messages ─────────────────────────────────────────────
		case 'system.note': {
			if (str(event.subtype) === 'unsent_restored') {
				const id = str(obj(event.data)?.message_id);
				return withoutMessages(state, (m) => !!(m.metadata?.not_sent && m.metadata?.not_sent_id === id));
			}
			if (str(event.subtype) === 'session_settled') {
				const cutoff = typeof event.through_seq === 'number' ? event.through_seq : seq;
				if (event.epoch == null || state.logEpoch == null || event.epoch === state.logEpoch) {
					state = dismissProseThrough(state, cutoff, seq, observe);
				}
			}
			// `background_tasks_changed` is a CLI/SDK bookkeeping event that
			// exists only to drive the active-tasks strip (which is fed from
			// `task.updated` -> activeTaskSummaries, NOT from this note). It
			// carries no conversation content, so mapping it to a transcript
			// message renders its raw JSON payload as a "Background Tasks
			// Changed" card (issue #638). Filter it here -- the earliest
			// mapping point -- so no message is ever created. activeTasks
			// state is untouched (this event never feeds it).
			if (str(event.subtype) === 'background_tasks_changed') return state;
			// `model_info` reports the model the SDK's MAIN lane is actually
			// running (vs. what was requested) at turn start and whenever it
			// changes mid-turn (rerouting). It drives the composer's reroute
			// indicator only — never a transcript card — so fold it into
			// `liveModel` and return without appending, exactly like
			// `background_tasks_changed` above. A from_seq=0 replay re-applies
			// these notes, so `liveModel` self-restores on reload.
			if (str(event.subtype) === 'model_info') {
				const model = str(obj(event.data)?.model);
				const requested = str(obj(event.data)?.requested_model);
				const provider = str(obj(event.data)?.provider);
				const rerouted = obj(event.data)?.rerouted;
				const reason = str(obj(event.data)?.reroute_reason);
				return {
					...state,
					liveModel: model || null,
					liveRequestedModel: requested || null,
					liveProvider: provider || null,
					liveRerouted: typeof rerouted === 'boolean' ? rerouted : null,
					liveRerouteReason: reason || null,
				};
			}
			// `attempt_discarded`: the engine dropped the model call that just
			// streamed (a provider safety check declined it; see
			// docs/internal/guardrail-contract.md). Its text, thinking and
			// tool cards leave the transcript, the same fold a connection-drop
			// retry does, but nothing is kept: no card. Persisted, so a replay
			// drops the same messages. The next attempt starts after it.
			if (str(event.subtype) === 'attempt_discarded') {
				state = foldDroppedAttempt(closeOpen(state)).state;
				return markAttemptBoundary(state, seq);
			}
			let data = obj(event.data);
			// `provider_retry` arrives once per attempt while the engine
			// re-sends an empty completion — up to ten of them in a row. They
			// must read as ONE card counting 1 → 2 → 3, not ten stacked
			// cards, so when the newest message is already a retry note the
			// new attempt replaces it in place. The id is reused so
			// messageOriginSeq and transcript rewind keep lining up, and a
			// retry that follows anything else still appends a fresh card.
			// An EXHAUSTED card is finished business — it records a turn that
			// already failed, and its Retry button is the only way back — so a
			// retry note from the NEXT turn appends a fresh card beside it
			// rather than overwriting the failure. A SETTLED card is finished
			// the same way: it records a turn that already ended, so the next
			// turn's retries append beside it instead of rewriting history.
			if (str(event.subtype) === 'provider_retry') {
				// A connection-drop retry supersedes what the dropped attempt
				// streamed: it moves onto this card, collapsed.
				let superseded: SupersededAttempt | null = null;
				if (data?.cause === 'connection_dropped') {
					const folded = foldDroppedAttempt(state);
					state = folded.state;
					superseded = folded.superseded;
				}
				const retired = retireAbandonedToolCards(state.messages);
				if (retired !== state.messages) state = { ...state, messages: retired };
				const last = state.messages[state.messages.length - 1];
				const lastData = last?.systemData as Record<string, unknown> | undefined;
				const lastFinished = !!(lastData?.exhausted || lastData?.settled);
				const inPlace =
					!!last &&
					last.type === 'system' &&
					last.systemSubtype === 'provider_retry' &&
					!lastFinished;
				const merged = mergeSuperseded(inPlace ? lastData?.superseded : undefined, superseded);
				if (merged && data) data = { ...data, superseded: merged };
				// The next attempt's output starts after this note.
				state = markAttemptBoundary(state, seq);
				if (inPlace) {
					const messages = state.messages.slice();
					messages[messages.length - 1] = {
						...last,
						content: str(data?.content ?? data?.text),
						...(data ? { systemData: data } : {}),
						timestamp: stampTs(event, createdAt) || undefined,
					};
					// The replaced card is unfinished, so it is live again.
					return { ...state, messages, mayHaveLiveRetry: true };
				}
			}
			const msg: ChatMessage = {
				id: event.id,
				role: 'system',
				type: 'system',
				content: str(data?.content ?? data?.text),
				systemSubtype: str(event.subtype),
				...(data ? { systemData: data } : {}),
				timestamp: stampTs(event, createdAt) || undefined,
			};
			// The owner agent's post (#2261) is not part of any turn: it never
			// closes a reply that is streaming and lands in event order (ahead of
			// only an unconfirmed send), the same live and on reload (see
			// insertAgentPost).
			if (msg.systemSubtype === 'agent_post') return insertAgentPost(state, msg, seq);
			return appendMessage(closeOpen(state), msg, seq);
		}

		case 'system.compaction_boundary': {
			// A Claude Code compaction (the delegated leg) carries the CLI's
			// own metadata: show it as the "Context Compacted" card, with its
			// trigger and size. Anything else (the replay's elided-prefix
			// marker) stays the plain marker it always was.
			const data = obj(event.data);
			if (str(event.subtype) === 'compact_boundary' && obj(data?.compact_metadata)) {
				const card: ChatMessage = {
					id: event.id,
					role: 'system',
					type: 'system',
					content: '',
					systemSubtype: 'compact_boundary',
					systemData: data,
					timestamp: createdAt || undefined,
				};
				return appendMessage(closeOpen(state), card, seq);
			}
			const msg: ChatMessage = {
				id: event.id,
				role: 'system',
				type: 'system',
				content: '',
				systemSubtype: 'compaction_boundary',
				timestamp: createdAt || undefined,
			};
			return appendMessage(closeOpen(state), msg, seq);
		}

		case 'system.compaction_status': {
			// Progress only: never a transcript message. `started` shows the
			// "Compacting context…" line; `failed` shows the reason briefly;
			// `ended` closes it (a success also closes via the boundary card).
			const phase = str(event.state);
			if (phase === 'started' || phase === 'failed') {
				return {
					...state,
					compaction: {
						phase: phase === 'started' ? 'running' : 'failed',
						trigger: str(event.trigger) || null,
						requestedBy: str(event.requested_by) || null,
						error: str(event.error) || null,
						at: createdAt || null,
					},
				};
			}
			return state.compaction ? { ...state, compaction: null } : state;
		}

		// ── Transcript rewind (replay-deterministic truncation) ─────────
		case 'transcript.rewound': {
			const fromSeq = typeof event.from_seq === 'number' ? event.from_seq : NaN;
			if (Number.isNaN(fromSeq)) return state; // malformed: no-op
			observe?.({ kind: 'rewind', fromSeq, seq });
			// Drop every message/task CREATED at seq >= fromSeq. Optimistic
			// messages (absent from messageOriginSeq) are exempt. Reducing the
			// full log from seq 0 reproduces the same truncation → determinism.
			const keptMessages = own(
				state.messages.flatMap((m) => {
					const kept = rewindCapturedMessage(m, state.messageOriginSeq.get(m.id), fromSeq);
					return kept ? [kept] : [];
				})
			);
			const messageOriginSeq = own(new Map<string, number>());
			for (const [id, origin] of state.messageOriginSeq) {
				if (origin < fromSeq) messageOriginSeq.set(id, origin);
			}
			const taskOriginSeq: Record<string, number> = {};
			const activeTaskSummaries = state.activeTaskSummaries.filter((t) => {
				const origin = state.taskOriginSeq[t.id];
				if (origin === undefined || origin < fromSeq) {
					if (origin !== undefined) taskOriginSeq[t.id] = origin;
					return true;
				}
				return false;
			});
			const keptTasks = new Set(activeTaskSummaries.map((t) => t.id));
			const taskSettleTurnIds = state.taskSettleTurnIds && Object.fromEntries(
				Object.entries(state.taskSettleTurnIds).filter(([id]) => keptTasks.has(id))
			);
			// Clear open pointers if their target message was truncated away.
			const liveIds = new Set(keptMessages.map((m) => m.id));
			const openTextId = state.openTextId && liveIds.has(state.openTextId) ? state.openTextId : null;
			const openThinkingId =
				state.openThinkingId && liveIds.has(state.openThinkingId) ? state.openThinkingId : null;
			const hasRetryCards =
				state.hasRetryCards && keptMessages.some((m) => m.systemSubtype === 'provider_retry');
			return {
				...state,
				messages: keptMessages,
				messageOriginSeq,
				taskOriginSeq,
				taskSettleTurnIds,
				hasRetryCards,
				mayHaveLiveRetry: state.mayHaveLiveRetry && hasRetryCards,
				activeTaskSummaries,
				openTextId,
				openThinkingId,
				// A rewind removes every failure at or after its cut (#1082).
				turnOutcomes: recordRewind(state.turnOutcomes ?? NO_TURN_OUTCOMES, { seq, fromSeq }),
			};
		}

		// ── Approvals asked in words (#483) ─────────────────────────────
		// A request marked `assistant_confirm` is one card in the transcript,
		// keyed by its request id, at the point it was raised; its answer or
		// expiry settles that same card. Every other interaction stays on the
		// legacy WS card path and leaves the transcript alone.
		case 'interaction.requested':
		case 'interaction.answered':
		case 'interaction.expired':
			return reduceApprovalCard(state, event, seq, createdAt);

		// ── Phase-1 non-goals (stay on legacy WS) / envelope-only ───────
		// Queue UI, interrupt affordance, permissions/questions and artifacts
		// are handled by the legacy WS path or deferred; they do not mutate the
		// rendered transcript here.
		case 'turn.queued':
		case 'turn.interrupting':
		case 'artifact.created':
			return state;

		// ── Unknown types: ignore (forward compatibility) ───────────────
		default:
			return state;
	}
}

/**
 * `interaction.*` for a request asked in words: `requested` appends its card
 * (or, for a deferred request re-asked under the same id, re-opens it in
 * place); `answered` / `expired` settle it in place. One card per request id,
 * so the request keeps its position and its outcome, live and on replay.
 */
function reduceApprovalCard(state: V2SessionState, event: WireEvent, seq: number, createdAt: string): V2SessionState {
	const requestId = str(event.request_id);
	if (!requestId) return state;
	const id = approvalCardId(requestId);
	const known = state.messageOriginSeq.has(id);
	if (event.type === 'interaction.requested') {
		if (str(event.kind) !== 'permission') return state;
		if (known) return updateApprovalCard(state, id, { status: 'pending' });
		const data = approvalCardFromRequest(requestId, obj(event.request), state.messages);
		if (!data) return state;
		const card: ChatMessage = {
			id,
			role: 'system',
			type: 'system',
			content: data.question,
			systemSubtype: APPROVAL_CARD_SUBTYPE,
			systemData: data as unknown as Record<string, unknown>,
			timestamp: createdAt || undefined,
		};
		return appendMessage(closeOpen(state), card, seq);
	}
	if (!known) return state;
	const status = approvalStatusFromSettle(
		event.type as 'interaction.answered' | 'interaction.expired',
		event.type === 'interaction.answered' ? obj(event.answer) : (event as Record<string, unknown>)
	);
	return status ? updateApprovalCard(state, id, { status }) : state;
}

function updateApprovalCard(state: V2SessionState, id: string, patch: Record<string, unknown>): V2SessionState {
	const index = state.messages.findIndex((m) => m.id === id);
	if (index < 0) return state;
	const current = state.messages[index];
	const messages = ownedMessages.has(state.messages) ? state.messages : own(state.messages.slice());
	messages[index] = { ...current, systemData: { ...(current.systemData ?? {}), ...patch } };
	return { ...state, messages };
}

/** Convenience: fold an ordered event log from scratch (used by replay/tests). */
export function reduceAll(events: WireEvent[], from: V2SessionState = initialState()): V2SessionState {
	// Sealed: replay helpers hand the result around freely (tests branch off it),
	// so the returned state must not keep in-place-append ownership.
	return sealState(events.reduce(reduce, from));
}

// Re-export for callers that seed optimistic messages.
export type { ChatMessage, SubagentChildMessage };
