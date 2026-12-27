/**
 * Feed-controller tests.
 *
 * Two behaviours are pinned here:
 *
 * 1. History-batch hydration. The controller reduces backfilled events WITHOUT
 *    folding until a `caught_up` sentinel arrives, so the whole persisted
 *    transcript paints in ONE batch instead of repainting per backfilled frame
 *    (the "history paints one message at a time on open" bug). After catch-up,
 *    live events keep the incremental per-frame paint. The flag re-arms only on
 *    the FIRST connect (`onOpen` before any catch-up); reconnects after catch-up
 *    keep folding live events immediately (#611). Initial hydration treats the
 *    backend's caught_up sentinel as the publish boundary, floored by an
 *    IDLE-based fallback (CATCHUP_FALLBACK_MS): a stream that goes quiet without
 *    ever sending the sentinel publishes what it has and completes hydration,
 *    because atomic-until-sentinel with no floor leaves a stalled feed blank
 *    forever with sends blocked. Frames re-arm the timer, so a flowing backfill
 *    of any length still folds exactly once.
 *
 * 2. Flush scheduling. The post-catch-up fold coalesces onto requestAnimationFrame
 *    with a 250ms setTimeout fallback (browsers pause rAF in hidden tabs). These
 *    tests pin the timer-fallback fold and the exactly-once rAF fold.
 *
 * 3. Optimistic seeding through the immediate fold (worktree double-load fix):
 *    start() seeds optimistic messages BEFORE the immediate fold so a freshly
 *    committed worktree session's optimistic user message + isStreaming survive.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

// Capture the SSE feed's onEvent/onOpen so we can drive events directly, without a
// real fetch/stream. `vi.hoisted` keeps the shared state accessible from the
// hoisted `vi.mock` factory.
const hoisted = vi.hoisted(() => ({
	onEvent: null as ((e: Record<string, unknown>) => void) | null,
	onOpen: null as (() => void) | null,
	onError: null as ((e: unknown) => void) | null,
	onUnavailable: null as ((status: number) => void) | null,
	creates: 0,
	stops: 0,
	revives: 0,
	/** from_seq of the most recent createSseFeed (S2 resume cursor). */
	fromSeq: undefined as number | undefined,
	/** (sessionId, fromSeq) of every feed opened, oldest first. */
	opened: [] as Array<{ sessionId: string; fromSeq: number | undefined }>,
	/** `epoch` option of every feed opened, oldest first. */
	epochs: [] as Array<string | null | undefined>,
	/** What the fake feed reports as its log epoch (a real one learns it from
	 *  `caught_up`); null falls back to the seed the controller passed. */
	feedEpoch: null as string | null,
}));

vi.mock('./sse-feed', () => ({
	createSseFeed: (
		_sessionId: string,
		opts: {
			onEvent: (e: Record<string, unknown>) => void;
			onOpen?: () => void;
			onError?: (e: unknown) => void;
			onUnavailable?: (status: number) => void;
			fromSeq?: number;
			epoch?: string | null;
		},
	) => {
		hoisted.creates++;
		hoisted.epochs.push(opts.epoch);
		hoisted.onEvent = opts.onEvent;
		hoisted.onOpen = opts.onOpen ?? null;
		hoisted.onError = opts.onError ?? null;
		hoisted.onUnavailable = opts.onUnavailable ?? null;
		hoisted.fromSeq = opts.fromSeq;
		hoisted.opened.push({ sessionId: _sessionId, fromSeq: opts.fromSeq });
		return {
			get running() {
				return true;
			},
			get lastSeq() {
				return 0;
			},
			get epoch() {
				return hoisted.feedEpoch ?? opts.epoch ?? null;
			},
			revive() {
				hoisted.revives++;
			},
			stop() {
				hoisted.stops++;
			},
		};
	},
}));

import {
	feedController,
	CATCHUP_FALLBACK_MS,
	FIRST_FRAME_BUDGET_MS,
	HYDRATION_CEILING_MS,
	STREAM_FOLD_MS,
	TURN_ERROR_ROW_GRACE_MS,
} from './feed-controller';
import { visibleTurnError } from '../turn-error-banner';
import { pendingQueue } from '../pending-queue';
import { createMessageHandlers, type MessageHandlerDeps } from '../ws-message-handlers';
vi.mock('$lib/services/error-reporter', () => ({ reportClientError: vi.fn() }));
vi.mock('$lib/services/error-actions', () => ({ serverNotificationActions: vi.fn(() => []) }));

import { swarms } from '../../swarms';
import { get } from 'svelte/store';
import { browserPanel } from '../../browser-panel.svelte';
import type { ActiveSessionState } from '../../active-session';
import type { ChatMessage } from '../../types';
import { openSessionNeeds } from '$lib/components/layout/session-card-data';

// ─── rAF stub: capture callbacks, flush on demand (never auto-fires) ──────────

let rafQueue: Array<{ id: number; cb: FrameRequestCallback }> = [];
let rafId = 0;
function flushRaf(): void {
	const q = rafQueue;
	rafQueue = [];
	for (const r of q) r.cb(0);
}

function makeDeps(initial?: Partial<ActiveSessionState>) {
	let state = {
		sessionId: 's1',
		messages: [],
		isStreaming: false,
		activeTasks: [],
		queuedMessages: [],
		pendingPeerMessages: [],
		pendingPermissions: [],
		deferredPermissions: [],
		pendingQuestions: [],
		...initial,
	} as unknown as ActiveSessionState;
	const update = vi.fn((fn: (s: ActiveSessionState) => ActiveSessionState) => {
		state = fn(state);
	});
	const getState = vi.fn(() => state);
	// Mirror the real activeSession.resolveInteractionByRequestId filtering so the
	// controller's cross-device settle wiring can be asserted against `deps.state`.
	const resolveInteractionByRequestId = vi.fn((requestId: string) => {
		if (!requestId) return;
		state = {
			...state,
			pendingPermissions: (state.pendingPermissions ?? []).filter((p) => p.request_id !== requestId),
			deferredPermissions: (state.deferredPermissions ?? []).filter((p) => p.request_id !== requestId),
			pendingQuestions: (state.pendingQuestions ?? []).filter((q) => q.request_id !== requestId),
		};
	});
	const requestPendingQuestions = vi.fn();
	const requestPendingPermissions = vi.fn();
	return {
		update,
		getState,
		requestPendingQuestions,
		requestPendingPermissions,
		resolveInteractionByRequestId,
		get state() {
			return state;
		},
	};
}

// A text_delta event; the reducer opens a streaming assistant text message and
// subsequent deltas append to it. Two deltas → one message with joined content,
// proving both intake calls were reduced before the fold.
function textDelta(id: string, text: string): Record<string, unknown> {
	return {
		type: 'assistant.text_delta',
		id,
		seq: 0,
		session_id: 's1',
		created_at: '2026-07-12T00:00:00.000Z',
		text,
	};
}

// A delivered user message carrying the turn_id that correlates to a queue chip
// (queue entry id === turn id). Firing this proves the queued turn ran.
function userMessage(id: string, turnId: string, content = 'queued text'): Record<string, unknown> {
	return {
		type: 'message.user',
		id,
		seq: 0,
		session_id: 's1',
		created_at: '2026-07-12T00:00:00.000Z',
		turn_id: turnId,
		content,
	};
}

// The history/live boundary sentinel emitted by the backend after backfill.
function caughtUp(seq = 0): Record<string, unknown> {
	return { type: 'caught_up', seq };
}

// A tool.use event. `name` is the fully-qualified tool name; the reducer + the
// browser-panel auto-open hook both read `event.name`. tool_use_id is required
// (the reducer drops a tool.use without one).
function toolUse(id: string, name: string): Record<string, unknown> {
	return {
		type: 'tool.use',
		id: `evt-${id}`,
		seq: 0,
		session_id: 's1',
		created_at: '2026-07-12T00:00:00.000Z',
		tool_use_id: id,
		name,
		input: {},
	};
}

// A task.updated frame. The provider-lane subagent feed (WorkerFeed) emits one
// with state 'running' at dispatch and one with a terminal state at the end,
// both carrying task_id === tool_use_id === the worker session id.
function taskUpdated(
	taskId: string,
	state: string,
	fields: Record<string, unknown> = {},
): Record<string, unknown> {
	return {
		type: 'task.updated',
		id: `evt-task-${taskId}-${state}`,
		seq: 0,
		session_id: 's1',
		created_at: '2026-07-12T00:00:00.000Z',
		task_id: taskId,
		state,
		tool_use_id: taskId,
		...fields,
	};
}

// Durable interaction lifecycle events (#606 item 4). The FE consumes these only
// to SETTLE a card the legacy relay seeded — top-level `request_id` correlates to
// the pending permission / question's request_id.
function interaction(
	type: 'interaction.answered' | 'interaction.expired',
	requestId: string | null | undefined,
): Record<string, unknown> {
	return {
		type,
		id: `evt-${type}-${requestId ?? 'none'}`,
		seq: 0,
		session_id: 's1',
		created_at: '2026-07-12T00:00:00.000Z',
		interaction_id: 'int-1',
		request_id: requestId,
	};
}

beforeEach(() => {
	pendingQueue.reset(null, true);
	hoisted.onEvent = null;
	hoisted.onOpen = null;
	hoisted.onError = null;
	hoisted.onUnavailable = null;
	hoisted.creates = 0;
	hoisted.stops = 0;
	hoisted.revives = 0;
	hoisted.fromSeq = undefined;
	hoisted.opened = [];
	hoisted.epochs = [];
	hoisted.feedEpoch = null;
	rafQueue = [];
	rafId = 0;
	// Install fake timers FIRST — vitest's fake timers also replace
	// requestAnimationFrame, so our capturing stub must be applied afterwards to
	// win. Our stub captures rAF callbacks and never auto-fires them, modelling a
	// hidden/occluded tab where the browser has paused the rAF clock.
	vi.useFakeTimers();
	vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
		const id = ++rafId;
		rafQueue.push({ id, cb });
		return id;
	});
	vi.stubGlobal('cancelAnimationFrame', (id: number) => {
		rafQueue = rafQueue.filter((r) => r.id !== id);
	});
});

afterEach(() => {
	feedController.stop();
	// The transcript cache is module state: a session cached by one test must not
	// change the hydration path of the next.
	feedController.invalidate();
	vi.useRealTimers();
	vi.unstubAllGlobals();
});

describe('refused sends through the real feed controller', () => {
	it('retracts an idle command from later live folds and cached resume without stopping another turn', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));
		deps.update(s => ({ ...s, optimisticStreaming: true, isStreaming: true,
			messages: [{ id: 'user-refused', role: 'user', content: 'recover A', commandId: 'command-a' }],
		}));
		feedController.noteOptimisticSend('s1');
		// Another device's turn seeds A before the socket refusal arrives.
		hoisted.onEvent!({ type: 'turn.started', id: 'start-b', session_id: 's1', turn_id: 'turn-b', seq: 1 });
		hoisted.onEvent!({ ...textDelta('answer-b', 'B is running'), turn_id: 'turn-b', seq: 2 });
		vi.advanceTimersByTime(STREAM_FOLD_MS);
		flushRaf();
		expect(deps.state.messages.some(m => m.commandId === 'command-a')).toBe(true);
		const handlers = createMessageHandlers({ update: deps.update, getState: deps.getState } as unknown as MessageHandlerDeps);
		handlers.handleMessage({ type: 'error', session_id: 's1', client_message_id: 'command-a', message: 'Missing agent' });
		expect(deps.state.pendingRestorePrompt).toBe('recover A');
		expect(deps.state.messages.some(m => m.commandId === 'command-a')).toBe(false);
		hoisted.onEvent!({ ...textDelta('answer-b-more', ' still running'), turn_id: 'turn-b', seq: 3 });
		vi.advanceTimersByTime(STREAM_FOLD_MS);
		flushRaf();
		expect(deps.state.messages.some(m => m.commandId === 'command-a')).toBe(false);
		expect(deps.state.isStreaming).toBe(true);
		expect(deps.state.optimisticStreaming).toBe(false);
		feedController.stop();
		feedController.start('s1');
		expect(deps.state.messages.some(m => m.commandId === 'command-a')).toBe(false);
		expect(deps.state.isStreaming).toBe(true);
		hoisted.onEvent!({ type: 'turn.completed', id: 'done-b', session_id: 's1', turn_id: 'turn-b', seq: 4 });
		hoisted.onEvent!(caughtUp(4));
		expect(deps.state.isStreaming).toBe(false);
	});

	it('defers a background refusal to its own composer and retracts the cached command', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));
		deps.update(s => ({ ...s, optimisticStreaming: true, isStreaming: true,
			messages: [{ id: 'user-refused', role: 'user', content: 'recover in s1', commandId: 'command-a' }],
		}));
		feedController.noteOptimisticSend('s1');
		hoisted.onEvent!({ type: 'turn.started', id: 'start-b', session_id: 's1', turn_id: 'turn-b', seq: 1 });
		hoisted.onEvent!({ ...textDelta('answer-b', 'B is running'), turn_id: 'turn-b', seq: 2 });
		vi.advanceTimersByTime(STREAM_FOLD_MS);
		flushRaf();
		expect(deps.state.messages.some(m => m.commandId === 'command-a')).toBe(true);
		deps.update(s => ({ ...s, sessionId: 's2', messages: [], pendingRestorePrompt: null, optimisticStreaming: false }));
		feedController.start('s2');
		expect(feedController.cachedPatch('s1')?.messages?.some(m => m.commandId === 'command-a')).toBe(true);
		hoisted.onEvent!(caughtUp(0));
		hoisted.onEvent!({ type: 'turn.started', id: 'start-c', session_id: 's2', turn_id: 'turn-c', seq: 1 });
		vi.advanceTimersByTime(STREAM_FOLD_MS);
		flushRaf();
		const handlers = createMessageHandlers({ update: deps.update, getState: deps.getState } as unknown as MessageHandlerDeps);
		handlers.handleMessage({ type: 'error', session_id: 's1', client_message_id: 'command-a', message: 'Missing agent' });
		expect(deps.state.sessionId).toBe('s2');
		expect(deps.state.pendingRestorePrompt).toBeNull();
		expect(pendingQueue.takeWithdrawnDraft('s2')).toBeNull();
		expect(deps.state.isStreaming).toBe(true);
		// Same session-scoped handoff as session-switcher when its composer mounts.
		deps.update(s => ({ ...s, sessionId: 's1', messages: [], pendingRestorePrompt: pendingQueue.takeWithdrawnDraft('s1') }));
		feedController.start('s1');
		expect(deps.state.messages.some(m => m.commandId === 'command-a')).toBe(false);
		expect(deps.state.pendingRestorePrompt).toBe('recover in s1');
		expect(pendingQueue.takeWithdrawnDraft('s1')).toBeNull();
		hoisted.onEvent!({ ...textDelta('answer-b-more', ' still running'), turn_id: 'turn-b', seq: 3 });
		vi.advanceTimersByTime(STREAM_FOLD_MS);
		flushRaf();
		expect(deps.state.messages.some(m => m.commandId === 'command-a')).toBe(false);
		expect(deps.state.isStreaming).toBe(true);
	});
});

describe('feedController live composer activity', () => {
	it('retires a retry id when the authoritative feed shows its command', () => {
		feedController.attach(makeDeps());
		feedController.start('s1');
		const id = 'client-' + 'a'.repeat(32);
		sessionStorage.setItem('compact-first-retry:s1', JSON.stringify({id, fingerprint:'continue', createdAt:Date.now()}));
		hoisted.onEvent!({ ...userMessage('confirmed', 't'), command_id:id });
		expect(sessionStorage.getItem('compact-first-retry:s1')).toBeNull();
	});
	it.each(['turn.started', 'message.user'])('forwards live %s before folding, but not replayed history', type => {
		const onSessionActivity = vi.fn();
		feedController.attach({ ...makeDeps(), onSessionActivity });
		feedController.start('s1');
		const activity = { ...userMessage('activity', 't'), type, continued: true };
		hoisted.onEvent!(activity);
		expect(onSessionActivity).not.toHaveBeenCalled();
		hoisted.onEvent!(caughtUp(1));
		const live = { ...activity, id: 'live', seq: 2 };
		hoisted.onEvent!(live);
		expect(onSessionActivity).toHaveBeenCalledExactlyOnceWith(expect.objectContaining(live));
	});
});

describe('published prose attention', () => {
	it.each(['turn.completed', 'turn.aborted'])('uses published turnParked and %s state', (terminal) => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!({ type: 'turn.started', id: 'start', session_id: 's1', seq: 1 });
		hoisted.onEvent!({ ...textDelta('question', 'Should I continue?'), seq: 2 });
		hoisted.onEvent!({ type: 'turn.parked', id: 'park', session_id: 's1', seq: 3 });
		hoisted.onEvent!(caughtUp(3));
		expect(deps.state.turnParked).toBe(true);
		expect(deps.state.activeTasks).toEqual([]);
		expect(openSessionNeeds(deps.state, true).proseQuestion).toBe(false);
		hoisted.onEvent!({ type: terminal, id: 'end', session_id: 's1', seq: 4, reason: 'error' });
		flushRaf();
		expect(deps.state.turnParked).toBe(false);
		expect(openSessionNeeds(deps.state, true).proseQuestion).toBe(terminal === 'turn.completed');
	});
});

describe('feedController history-batch hydration', () => {
	it('(a) batches backfill: no intermediate folds, one fold on caught_up with full list', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		expect(hoisted.onEvent).toBeTypeOf('function');

		// The immediate fold on start() is the only update so far.
		const callsAfterStart = deps.update.mock.calls.length;
		expect(callsAfterStart).toBe(1);

		// Backfill events arrive before the sentinel. None must fold.
		hoisted.onEvent!(textDelta('e1', 'foo'));
		hoisted.onEvent!(textDelta('e2', 'bar'));
		// Even if rAF/timers fire, nothing was scheduled during backfill.
		flushRaf();
		vi.advanceTimersByTime(500);
		expect(deps.update.mock.calls.length).toBe(callsAfterStart);
		expect((deps.state.messages as unknown[]).length).toBe(0);

		// The sentinel folds exactly once, with the full backfilled list.
		hoisted.onEvent!(caughtUp(2));
		expect(deps.update.mock.calls.length).toBe(callsAfterStart + 1);
		const msgs = deps.state.messages as Array<{ content: string }>;
		expect(msgs).toHaveLength(1);
		expect(msgs[0].content).toBe('foobar');
	});

	it('shows a backlog that arrives in an open chat in one step', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(textDelta('e1', 'here'));
		hoisted.onEvent!(caughtUp(1));
		// Still waiting for its paint when the backlog starts: shown first.
		hoisted.onEvent!(textDelta('e2', ' before'));
		hoisted.onEvent!({ type: 'catching_up' });
		const shown = () => (deps.state.messages as Array<{ content: string }>).map(m => m.content).join('|');
		expect(shown()).toBe('here before');
		const folds = deps.update.mock.calls.length;

		hoisted.onEvent!(textDelta('e3', ' while'));
		flushRaf();
		vi.advanceTimersByTime(500);
		hoisted.onEvent!(textDelta('e4', ' away'));
		flushRaf();
		vi.advanceTimersByTime(500);
		expect(deps.update.mock.calls.length).toBe(folds);
		expect(deps.state.isLoadingSession).toBeFalsy(); // the chat stays readable

		hoisted.onEvent!(caughtUp(4));
		expect(deps.update.mock.calls.length).toBe(folds + 1);
		expect(shown()).toBe('here before while away');
		// Live again.
		hoisted.onEvent!(textDelta('e5', '!'));
		flushRaf();
		vi.advanceTimersByTime(300);
		expect(shown()).toBe('here before while away!');
	});

	it('a backlog that never ends is shown by the idle fallback', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(textDelta('e1', 'here'));
		hoisted.onEvent!(caughtUp(1));
		hoisted.onEvent!({ type: 'catching_up' });
		hoisted.onEvent!(textDelta('e2', ' cut'));
		vi.advanceTimersByTime(CATCHUP_FALLBACK_MS + 10);
		expect((deps.state.messages as Array<{ content: string }>)[0].content).toBe('here cut');
	});

	it('(a-fallback) an idle stall mid-backfill publishes what arrived and completes hydration', () => {
		const deps = makeDeps({ isLoadingSession: true, isRestoringSession: true });
		feedController.attach(deps);
		feedController.start('s1');
		const callsAfterStart = deps.update.mock.calls.length;

		hoisted.onEvent!(textDelta('e1', 'foo'));
		hoisted.onEvent!(textDelta('e2', 'bar'));
		// Still inside the idle window — nothing published yet.
		vi.advanceTimersByTime(CATCHUP_FALLBACK_MS - 1);
		expect(deps.update.mock.calls.length).toBe(callsAfterStart);

		// The stream goes quiet and the sentinel never arrives. Atomic hydration
		// has to have a floor: without one the transcript stays blank forever and
		// isRestoringSession keeps blocking sends.
		vi.advanceTimersByTime(1);
		expect(deps.update.mock.calls.length).toBe(callsAfterStart + 1);
		expect((deps.state.messages as Array<{ content: string }>)[0].content).toBe('foobar');
		expect(deps.state.isLoadingSession).toBe(false);
		expect(deps.state.isRestoringSession).toBe(false);
	});

	it('(S1) a feed that produces nothing at all is released at the hard ceiling', () => {
		const deps = makeDeps({ isLoadingSession: true, isRestoringSession: true });
		feedController.attach(deps);
		feedController.start('s1');

		// Dead, not slow: sends must not stay blocked behind isRestoringSession
		// forever, so the ceiling still releases the flags.
		vi.advanceTimersByTime(HYDRATION_CEILING_MS + FIRST_FRAME_BUDGET_MS);
		expect(deps.state.isLoadingSession).toBe(false);
		expect(deps.state.isRestoringSession).toBe(false);
	});

	it('(#913) a failed history request is an error stall, never an empty chat', () => {
		const deps = makeDeps({ isLoadingSession: true });
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onError!(new Error('SSE feed HTTP 503'));
		expect(deps.state.isLoadingSession).toBe(true);
		vi.advanceTimersByTime(FIRST_FRAME_BUDGET_MS);
		hoisted.onError!(new Error('SSE feed HTTP 503'));
		expect(deps.state.isLoadingSession).toBe(false);
		expect(deps.state.historyStall).toBe('error');

		// Retry re-requests the history from seq 0 and is a load again.
		const created = hoisted.creates;
		feedController.restart('s1');
		expect(hoisted.creates).toBe(created + 1);
		expect(hoisted.fromSeq).toBe(0);
		expect(deps.state.isLoadingSession).toBe(true);
		expect(deps.state.historyStall).toBeNull();
	});

	it('duplicate same-session start is idempotent', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		const owner = hoisted.onEvent;

		feedController.start('s1');

		expect(hoisted.creates).toBe(1);
		expect(hoisted.onEvent).toBe(owner);
	});

	it('stale callbacks cannot complete a replacement hydration', () => {
		const deps = makeDeps({ isLoadingSession: true });
		feedController.attach(deps);
		feedController.start('s1');
		const staleEvent = hoisted.onEvent!;

		feedController.restart('s1');
		const currentEvent = hoisted.onEvent!;
		const callsAfterRestart = deps.update.mock.calls.length;

		staleEvent(textDelta('stale', 'wrong'));
		staleEvent(caughtUp(1));
		expect(deps.update.mock.calls.length).toBe(callsAfterRestart);
		expect(deps.state.isLoadingSession).toBe(true);

		currentEvent(textDelta('current', 'right'));
		currentEvent(caughtUp(2));
		expect((deps.state.messages as Array<{ content: string }>)[0].content).toBe('right');
		expect(deps.state.isLoadingSession).toBe(false);
	});

	it('(c) #611: after catch-up, a reconnect (onOpen) folds live events immediately — no re-batch', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		expect(hoisted.onOpen).toBeTypeOf('function');

		// Complete initial catch-up (the FIRST connection still batches history).
		hoisted.onEvent!(caughtUp(0));

		// A reconnect after catch-up: onOpen must NOT re-arm the batch flag
		// (`everCaughtUp` guard). The reconnect's near-empty backfill (cursor =
		// lastSeq) IS the live tail, so it must fold on the normal live cadence.
		hoisted.onOpen!();

		// A live event arrives with NO new `caught_up` sentinel. It must fold via
		// the normal live cadence — it must not wait for another sentinel.
		hoisted.onEvent!(textDelta('e1', 'foo'));
		vi.advanceTimersByTime(STREAM_FOLD_MS);

		const msgs = deps.state.messages as Array<{ content: string }>;
		expect(msgs).toHaveLength(1);
		expect(msgs[0].content).toBe('foo');
	});
});

describe('feedController hidden streaming publication (#1282)', () => {
	function visibility(hidden: boolean): void {
		vi.spyOn(document, 'hidden', 'get').mockReturnValue(hidden);
		document.dispatchEvent(new Event('visibilitychange'));
	}

	afterEach(() => vi.restoreAllMocks());

	it('keeps lifecycle and interaction settlement prompt while hidden, without a duplicate resume fold', () => {
		const deps = makeDeps({ pendingPermissions: [{ request_id: 'perm-1' }] as ActiveSessionState['pendingPermissions'] });
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));
		visibility(true);
		hoisted.onEvent!({ ...textDelta('start', ''), type: 'turn.started', turn_id: 't1' });
		vi.advanceTimersByTime(250);
		expect(deps.state.isStreaming).toBe(true);
		hoisted.onEvent!(textDelta('hidden', 'complete text'));
		hoisted.onEvent!({ ...textDelta('answered', ''), type: 'interaction.answered', request_id: 'perm-1' });
		expect(deps.resolveInteractionByRequestId).toHaveBeenCalledWith('perm-1');
		expect(deps.state.pendingPermissions).toEqual([]);
		hoisted.onEvent!({ ...textDelta('end', ''), type: 'turn.completed', turn_id: 't1' });
		vi.advanceTimersByTime(250);
		expect(deps.state.isStreaming).toBe(false);
		expect((deps.state.messages as Array<{ content: string }>)[0].content).toBe('complete text');
		const calls = deps.update.mock.calls.length;
		visibility(false);
		vi.advanceTimersByTime(1000);
		expect(deps.update.mock.calls.length).toBe(calls);
	});

	it('removes visibility work on stop and retains unpublished data in the session cache', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));
		visibility(true);
		hoisted.onEvent!({ ...textDelta('hidden', 'cached'), seq: 1 });
		feedController.stop();
		const calls = deps.update.mock.calls.length;
		visibility(false);
		vi.advanceTimersByTime(1000);
		expect(deps.update.mock.calls.length).toBe(calls);
		feedController.start('s1');
		expect((deps.state.messages as Array<{ content: string }>)[0].content).toBe('cached');
		expect(hoisted.fromSeq).toBe(1);
	});
});

describe('feedController queue reconciliation (#588)', () => {
	it('correlates a live-turn peer receipt by queued id and preserves non-checkpoint provenance', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));
		deps.update(s => ({ ...s, queuedMessages: [{ id: 'human', content: 'same text', queuedAt: 1 }],
			pendingPeerMessages: [{ id: 'peer-live', content: 'same text', senderLabel: 'Reviewer', queuedAt: 1 }] }));
		const delivered = userMessage('live-peer-event', 'original-running-turn', 'attributed peer envelope');
		Object.assign(delivered, { queued_turn_id: 'peer-live', checkpoint_backed: false });
		hoisted.onEvent!(delivered);
		flushRaf();
		expect(deps.state.pendingPeerMessages).toEqual([]);
		expect(deps.state.queuedMessages?.map(m => m.id)).toEqual(['human']);
		expect(deps.state.messages?.find(m => m.id === 'live-peer-event')).toMatchObject({
			turnId: 'original-running-turn', queuedTurnId: 'peer-live', checkpointBacked: false
		});
	});

	it('removes exactly the delivered peer id once without matching human queue text', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));
		deps.update(s => ({ ...s, queuedMessages: [{ id: 'human', content: 'same text', queuedAt: 1 }],
			pendingPeerMessages: [
				{ id: 'peer-one', content: 'same text', senderLabel: 'Reviewer', queuedAt: 1 },
				{ id: 'peer-two', content: 'same text', senderLabel: 'Reviewer', queuedAt: 1 }
			] }));
		const delivered = userMessage('peer-event', 'peer-one', 'full attributed envelope');
		hoisted.onEvent!(delivered);
		flushRaf();
		expect(deps.state.pendingPeerMessages?.map(m => m.id)).toEqual(['peer-two']);
		expect(deps.state.queuedMessages?.map(m => m.id)).toEqual(['human']);
		hoisted.onEvent!(delivered);
		flushRaf();
		expect(deps.state.pendingPeerMessages?.map(m => m.id)).toEqual(['peer-two']);
		expect(deps.state.messages?.filter(m => m.id === 'peer-event')).toHaveLength(1);
	});

	it('drops a stale queue chip once its turn is delivered on the transcript', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		// Enter live mode so per-event folds run (post-catch-up incremental cadence).
		hoisted.onEvent!(caughtUp(0));

		// A queued chip is present (as the WS queue_updated broadcast would seed it),
		// keyed by the turn id.
		deps.update((s) => ({
			...s,
			queuedMessages: [
				{ id: 'turn-1', content: 'queued text', queuedAt: 1 },
				{ id: 'turn-2', content: 'still waiting', queuedAt: 2 },
			],
		}));

		// The server drains and runs turn-1: its user message lands on the SSE feed,
		// carrying turn_id === the chip id. No clearing queue_updated is ever sent.
		hoisted.onEvent!(userMessage('evt-u1', 'turn-1'));
		flushRaf();

		const queued = deps.state.queuedMessages as Array<{ id: string }>;
		expect(queued.map((q) => q.id)).toEqual(['turn-2']); // turn-1 chip self-healed
	});

	it('leaves chips intact when no matching turn has been delivered', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		// Enter live mode so per-event folds run (post-catch-up incremental cadence).
		hoisted.onEvent!(caughtUp(0));

		deps.update((s) => ({
			...s,
			queuedMessages: [{ id: 'turn-9', content: 'pending', queuedAt: 1 }],
		}));

		// A DIFFERENT (non-queued) turn's user message must not clear the chip.
		hoisted.onEvent!(userMessage('evt-u2', 'turn-other'));
		flushRaf();

		const queued = deps.state.queuedMessages as Array<{ id: string }>;
		expect(queued.map((q) => q.id)).toEqual(['turn-9']);
	});

	// A message STEERED into the running turn is recorded on THAT turn's id, not
	// the queued row's, so the id match above cannot see it. Its text is the only
	// remaining handle on the bubble it answers.
	function seedServerQueue(
		deps: ReturnType<typeof makeDeps>,
		rows: Array<{ id: string; content: string; queuedAt: number }>,
	): void {
		pendingQueue.noteAuthoritative('s1', rows);
		deps.update((s) => ({ ...s, queuedMessages: pendingQueue.reconcile('s1', rows) }));
	}

	it('drops a chip whose text is steered into the running turn', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));

		seedServerQueue(deps, [{ id: 'turn-q', content: 'steer me', queuedAt: 1 }]);

		hoisted.onEvent!(userMessage('evt-u1', 'turn-live', 'steer me'));
		flushRaf();

		expect(deps.state.queuedMessages).toEqual([]);
	});

	it('keeps a row the server put back after the interrupt that swallowed it', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));

		seedServerQueue(deps, [{ id: 'turn-q', content: 'steer me', queuedAt: 1 }]);
		hoisted.onEvent!(userMessage('evt-u1', 'turn-live', 'steer me'));
		flushRaf();
		expect(deps.state.queuedMessages).toEqual([]);

		// The turn that swallowed it was interrupted, so the backend re-queues the
		// message as a FRESH row. Its text is already in the transcript above and
		// that is intended — the bubble must come back.
		seedServerQueue(deps, [{ id: 'turn-q2', content: 'steer me', queuedAt: 2 }]);
		flushRaf();

		const queued = deps.state.queuedMessages as Array<{ id: string }>;
		expect(queued.map((q) => q.id)).toEqual(['turn-q2']);
	});

	it('ignores backfilled history when matching by text', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');

		// Replayed history (pre-catch-up): an old prompt with the same text.
		hoisted.onEvent!(userMessage('evt-old', 'turn-old', 'continue'));
		hoisted.onEvent!(caughtUp(0));

		seedServerQueue(deps, [{ id: 'turn-q', content: 'continue', queuedAt: 1 }]);
		flushRaf();

		const queued = deps.state.queuedMessages as Array<{ id: string }>;
		expect(queued.map((q) => q.id)).toEqual(['turn-q']);
	});

	// #524: a bubble restored on switch-in may already be answered by history the
	// resumed feed replays. Its command id is an exact handle (text is not).
	it('retires a restored bubble whose command id the replayed history delivered', () => {
		const deps = makeDeps();
		const cmd = 'client-' + 'd'.repeat(32);
		deps.update((s) => ({
			...s,
			queuedMessages: [
				{ id: cmd, clientMessageId: cmd, content: 'continue', queuedAt: 1 },
				{ id: 'turn-other', clientMessageId: 'client-' + 'e'.repeat(32), content: 'continue', queuedAt: 1 },
			],
		}));
		feedController.attach(deps);
		feedController.start('s1');

		hoisted.onEvent!({ ...userMessage('evt-steer', 'turn-live', 'continue'), command_id: cmd });
		hoisted.onEvent!(caughtUp(0));
		flushRaf();

		const queued = deps.state.queuedMessages as Array<{ id: string }>;
		expect(queued.map((q) => q.id)).toEqual(['turn-other']);
	});
});

describe('feedController cross-device interaction settle (#606 item 4)', () => {
	it('interaction.answered with request_id clears a seeded pending permission', () => {
		const deps = makeDeps({
			pendingPermissions: [
				{ request_id: 'perm-1' },
				{ request_id: 'perm-2' },
			],
		} as unknown as Partial<ActiveSessionState>);
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));

		hoisted.onEvent!(interaction('interaction.answered', 'perm-1'));

		expect(deps.resolveInteractionByRequestId).toHaveBeenCalledWith('perm-1');
		const perms = deps.state.pendingPermissions as Array<{ request_id: string }>;
		expect(perms.map((p) => p.request_id)).toEqual(['perm-2']);
	});

	it('does nothing when the interaction event carries no request_id', () => {
		const deps = makeDeps({
			pendingPermissions: [{ request_id: 'perm-1' }],
		} as unknown as Partial<ActiveSessionState>);
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));

		hoisted.onEvent!(interaction('interaction.answered', undefined));
		hoisted.onEvent!(interaction('interaction.expired', ''));

		expect(deps.resolveInteractionByRequestId).not.toHaveBeenCalled();
		const perms = deps.state.pendingPermissions as Array<{ request_id: string }>;
		expect(perms.map((p) => p.request_id)).toEqual(['perm-1']);
	});

	it('coalesces requested events spread across hydration chunks until caught_up', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');

		for (const seq of [1, 2, 3]) {
			hoisted.onEvent!({
				type: 'interaction.requested',
				id: `evt-history-${seq}`,
				seq,
				session_id: 's1',
				kind: 'question',
				request_id: `history-question-${seq}`,
			});
			vi.advanceTimersByTime(0);
		}
		expect(deps.requestPendingQuestions).not.toHaveBeenCalled();

		hoisted.onEvent!(caughtUp(3));
		vi.advanceTimersByTime(0);
		expect(deps.requestPendingQuestions).toHaveBeenCalledTimes(1);
	});

	it('flushes the deferred resync when the hydration floor completes without a sentinel', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!({
			type: 'interaction.requested',
			id: 'evt-floor',
			seq: 1,
			session_id: 's1',
			kind: 'question',
			request_id: 'floor-question',
		});
		hoisted.onEvent!(textDelta('floor-text', 'still loading'));

		vi.advanceTimersByTime(FIRST_FRAME_BUDGET_MS);
		vi.runOnlyPendingTimers();
		expect(deps.requestPendingQuestions).toHaveBeenCalledTimes(1);
	});

	// #1802: a permission raised on another worker (a chat running there, or a
	// remote subagent's relayed prompt) never reaches this device as a live
	// permission_request frame. The durable event is its only signal, so the
	// open chat must re-read the authoritative pending rows at once.
	it('a durable permission request while the chat is open resyncs pending permissions', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));

		for (const seq of [1, 2]) {
			hoisted.onEvent!({
				type: 'interaction.requested',
				id: `evt-perm-${seq}`,
				seq,
				session_id: 's1',
				kind: 'permission',
				request_id: `perm-${seq}`,
			});
		}
		vi.advanceTimersByTime(0);
		expect(deps.requestPendingPermissions).toHaveBeenCalledTimes(1);
		expect(deps.requestPendingQuestions).not.toHaveBeenCalled();
	});

	it('does not resync for another session', () => {
		const deps = makeDeps({
			pendingPermissions: [{ request_id: 'perm-1' }],
		} as unknown as Partial<ActiveSessionState>);
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));

		// A request for a different feed session must never refresh this
		// session's queue.
		for (const kind of ['permission', 'question']) {
			hoisted.onEvent!({
				type: 'interaction.requested',
				id: `evt-other-${kind}`,
				seq: 1,
				session_id: 's2',
				kind,
				request_id: `other-${kind}`,
			});
		}
		hoisted.onEvent!(textDelta('e1', 'foo'));
		flushRaf();
		vi.advanceTimersByTime(0);

		expect(deps.resolveInteractionByRequestId).not.toHaveBeenCalled();
		expect(deps.requestPendingQuestions).not.toHaveBeenCalled();
		expect(deps.requestPendingPermissions).not.toHaveBeenCalled();
		const perms = deps.state.pendingPermissions as Array<{ request_id: string }>;
		expect(perms.map((p) => p.request_id)).toEqual(['perm-1']);
	});

	it('re-reads both kinds when the worker reports its prompt rows changed', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		// Nothing is fed: there is no open chat to re-read for.
		feedController.resyncPending();
		vi.advanceTimersByTime(0);
		expect(deps.requestPendingQuestions).not.toHaveBeenCalled();

		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));
		// The requested event's own read ran before the row had synced here.
		hoisted.onEvent!({
			type: 'interaction.requested', id: 'evt-early', seq: 1, session_id: 's1',
			kind: 'question', request_id: 'question-1',
		});
		vi.advanceTimersByTime(0);
		expect(deps.requestPendingQuestions).toHaveBeenCalledTimes(1);

		// The row lands: a burst of signals is one more read per kind.
		feedController.resyncPending();
		feedController.resyncPending();
		vi.advanceTimersByTime(0);
		expect(deps.requestPendingQuestions).toHaveBeenCalledTimes(2);
		expect(deps.requestPendingPermissions).toHaveBeenCalledTimes(1);
	});
});

describe('feedController late optimistic echoes', () => {
	function startEmptyFeed() {
		const deps = makeDeps({ isLoadingSession: true, isRestoringSession: true });
		// Observe every publication, not just the eventual reconciled state: even
		// one empty list between the echo and its receipt unmounts MessageArea.
		const publications: string[][] = [];
		const update = deps.update.getMockImplementation()!;
		deps.update.mockImplementation(fn => {
			update(fn);
			publications.push(deps.state.messages.map(m => m.id));
		});
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onOpen!();
		publications.length = 0;
		return { deps, publications };
	}

	function appendEcho(deps: ReturnType<typeof makeDeps>) {
		deps.update(s => ({ ...s, isStreaming: true, optimisticStreaming: true,
			messages: [...s.messages, {
				id: 'local-echo', role: 'user', content: 'do the thing', commandId: 'local-command',
			}],
		}));
	}

	function acknowledgeEcho() {
		hoisted.onEvent!({ ...userMessage('server-user', 'turn-local', 'do the thing'),
			seq: 2, command_id: 'local-command' });
	}

	it('never publishes an empty list when caught_up lands between a local echo and its receipt', () => {
		const { deps, publications } = startEmptyFeed();
		appendEcho(deps);
		hoisted.onEvent!(caughtUp(0));
		expect(deps.state.messages.map(m => m.id)).toEqual(['local-echo']);
		expect(deps.state.isStreaming).toBe(true);
		expect(deps.state.isRestoringSession).toBe(false);
		// Seeding an unconfirmed echo must not make an empty log cacheable.
		expect(feedController.hasCachedTranscript('s1')).toBe(false);

		hoisted.onEvent!({ type: 'turn.started', id: 'start-local', session_id: 's1',
			turn_id: 'turn-local', seq: 1 });
		acknowledgeEcho();
		flushRaf();
		expect(deps.state.messages).toHaveLength(1);
		expect(deps.state.messages[0]).toMatchObject({ id: 'local-echo', serverId: 'server-user', commandId: 'local-command', turnId: 'turn-local' });
		expect(publications.length).toBeGreaterThan(1);
		for (const ids of publications) expect(ids).toEqual(['local-echo']);
	});

	it('still publishes a confirmed empty session when there is no local echo', () => {
		const { deps, publications } = startEmptyFeed();
		hoisted.onEvent!(caughtUp(0));
		expect(publications).toEqual([[]]);
		expect(deps.state.messages).toEqual([]);
		expect(deps.state.isRestoringSession).toBe(false);
		expect(deps.state.historyStall).toBeNull();
		expect(deps.state.isStreaming).toBe(false);
		expect(feedController.hasCachedTranscript('s1')).toBe(true);
	});

	it('does not resurrect a late-seeded echo after the send is refused', () => {
		const { deps } = startEmptyFeed();
		appendEcho(deps);
		hoisted.onEvent!(caughtUp(0));
		expect(deps.state.messages.map(m => m.id)).toEqual(['local-echo']);
		const handlers = createMessageHandlers({ update: deps.update, getState: deps.getState } as unknown as MessageHandlerDeps);
		handlers.handleMessage({ type: 'error', session_id: 's1', client_message_id: 'local-command', message: 'Missing agent' });
		expect(deps.state.pendingRestorePrompt).toBe('do the thing');
		hoisted.onEvent!(interaction('interaction.expired', 'absent'));
		vi.advanceTimersByTime(250);
		hoisted.onEvent!(caughtUp(0));
		expect(deps.state.messages).toEqual([]);
		expect(deps.state.isStreaming).toBe(false);
		feedController.stop();
		feedController.start('s1');
		expect(deps.state.messages).toEqual([]);
	});

	it.each(['remote message', 'unpublished receipt', 'published receipt'])('does not resurrect a rewound %s when a new local send replaces the visible array', (source) => {
		const { deps } = startEmptyFeed();
		if (source === 'remote message') {
			hoisted.onEvent!({ ...userMessage('server-user', 'turn-local', 'do the thing'),
				seq: 2, command_id: 'remote-command' });
			hoisted.onEvent!(caughtUp(2));
		} else {
			appendEcho(deps);
			hoisted.onEvent!(caughtUp(0));
			acknowledgeEcho();
			if (source === 'published receipt') flushRaf();
		}
		const removedId = deps.state.messages[0].id;
		hoisted.onEvent!({ type: 'transcript.rewound', id: 'rewind-local', session_id: 's1',
			seq: 3, from_seq: 2 });
		// The rewind has reduced but not published: the next send still sees U.
		expect(deps.state.messages.map(m => m.id)).toEqual([removedId]);
		deps.update(s => ({ ...s, isStreaming: true, optimisticStreaming: true,
			messages: [...s.messages, { id: 'new-local', role: 'user', content: 'next prompt', commandId: 'new-command' }],
		}));
		flushRaf();
		expect(deps.state.messages.map(m => m.id)).toEqual(['new-local']);
		expect(deps.state.isStreaming).toBe(true);
		hoisted.onEvent!(caughtUp(3));
		expect(deps.state.messages.map(m => m.id)).toEqual(['new-local']);
	});
});

describe('feedController optimistic seeding (worktree double-load fix)', () => {
	it('(d) preserves the optimistic user message + isStreaming through the immediate fold', () => {
		// A freshly committed worktree session: an optimistic user message and
		// isStreaming=true are already on activeSession when start() runs.
		const deps = makeDeps({
			messages: [
				{
					id: 'opt-1',
					role: 'user',
					content: 'do the thing',
					commandId: 'req-abc',
					timestamp: '2026-07-15T00:00:00.000Z',
				},
			],
			isStreaming: true,
		} as unknown as Partial<ActiveSessionState>);
		feedController.attach(deps);
		feedController.start('s1');

		// The immediate fold must NOT have clobbered messages to [] / isStreaming
		// to false — seedOptimistic ran first, carrying both through the fold.
		const msgs = deps.state.messages as Array<{ id: string; role: string }>;
		expect(msgs.some((m) => m.id === 'opt-1')).toBe(true);
		expect(deps.state.isStreaming).toBe(true);
	});

	it('seeds new local sends after publication and reconciles acknowledgements without duplicates', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(userMessage('old', 'old-turn', 'previous question'));
		hoisted.onEvent!(caughtUp(0));

		for (const id of ['one', 'two']) {
			deps.update(s => ({ ...s, messages: [...s.messages, {
				id: `local-${id}`, role: 'user', content: `question ${id}`, commandId: `cmd-${id}`,
			}] }));
			hoisted.onEvent!(textDelta(`delta-${id}`, 'answer'));
			vi.advanceTimersByTime(STREAM_FOLD_MS);
			expect(deps.state.messages.some(m => m.id === `local-${id}`)).toBe(true);
			hoisted.onEvent!({ ...userMessage(`ack-${id}`, `turn-${id}`, `question ${id}`), command_id: `cmd-${id}` });
			flushRaf();
		}
		expect(deps.state.messages.filter(m => m.role === 'user').map(m => m.content))
			.toEqual(['previous question', 'question one', 'question two']);
	});

	it('re-seeds the same local array when a stopped feed starts with a fresh reducer', () => {
		const deps = makeDeps({ messages: [{ id: 'local', role: 'user', content: 'pending', commandId: 'cmd' }] });
		feedController.attach(deps);
		feedController.start('s1');
		const published = deps.state.messages;
		feedController.stop();
		expect(deps.state.messages).toBe(published);
		feedController.start('s1');
		expect(deps.state.messages.map(m => m.id)).toEqual(['local']);
	});
});

// ─── revive() — heal a possibly-half-open feed on an out-of-band signal ──────
// (WS reconnect → active-session onConnected calls revive when already feeding;
// unlike start() it must NOT reset the reducer or stop the feed.)

describe('feedController revive (half-open feed healing)', () => {
	it('delegates to the feed when feeding the given session, without stopping it', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		const stopsAfterStart = hoisted.stops;

		feedController.revive('s1');
		expect(hoisted.revives).toBe(1);
		// No teardown: reviving must not stop the feed (that would reset the
		// reducer and cause the #637 repaint start() was guarded against).
		expect(hoisted.stops).toBe(stopsAfterStart);
		expect(feedController.isFeeding('s1')).toBe(true);
	});
});

// ─── activeTasks from task.updated ───────────────────────────────────────────
// deriveActiveTasks keeps only summaries in state 'running', so the background
// tasks strip, the spinner overlay and the StopButton all hang off the RUNNING
// task.updated frame. A provider-lane worker that emitted only its terminal
// frame never appeared in any of them.

describe('feedController Swarm updates', () => {
 it('routes a durable update before a tool result and rejects another session', () => {
  const deps = makeDeps({ sessionId: 'swarm-feed-session' });
  feedController.attach(deps);
  feedController.start('swarm-feed-session');
  const swarm = { id: 'swarm-feed-test', session_id: 'swarm-feed-session', title: 'Review', status: 'running',
   created_at: '2026-09-07T10:00:00Z', updated_at: '2026-09-07T10:00:00Z', tasks: [] };
  hoisted.onEvent!({ id: 'swarm-event', seq: 1, type: 'swarm.updated', session_id: 'swarm-feed-session', swarm });
  expect(get(swarms).bySession[swarm.session_id][swarm.id].status).toBe('running');
  hoisted.onEvent!({ id: 'swarm-wrong', seq: 2, type: 'swarm.updated', session_id: 'swarm-feed-session', swarm: { ...swarm, session_id: 'other', status: 'failed' } });
  expect(get(swarms).bySession.other?.[swarm.id]).toBeUndefined();
  hoisted.onEvent!({ id: 'swarm-done', seq: 3, type: 'swarm.updated', session_id: 'swarm-feed-session', swarm: { ...swarm, status: 'completed', updated_at: '2026-09-07T10:01:00Z' } });
  expect(get(swarms).bySession[swarm.session_id][swarm.id].status).toBe('completed');
 });
});

describe('feedController activeTasks', () => {
	it('a running task.updated puts the task on the strip; the terminal frame clears it', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0)); // enter live mode

		hoisted.onEvent!(taskUpdated('w1', 'running', { description: 'reviewer' }));
		flushRaf();
		const active = deps.state.activeTasks as Array<{ toolUseId: string }>;
		expect(active).toHaveLength(1);
		expect(active[0].toolUseId).toBe('w1');

		hoisted.onEvent!(taskUpdated('w1', 'completed', { summary: 'prov-openai · gpt-5.5' }));
		flushRaf();
		expect(deps.state.activeTasks as unknown[]).toHaveLength(0);
	});

	// Audit item 4: a long-lived Monitor shell (a dev server) now records a
	// durable RUNNING row at spawn, so a REPLAY of the log — which is what a
	// reload and a session switch both do — has to repaint the strip with it.
	it('replays a running shell onto the strip on a from_seq=0 hydration', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');

		// Backfill (pre-`caught_up`): the spawn row, no terminal row after it.
		hoisted.onEvent!(
			taskUpdated('sh1', 'running', {
				kind: 'shell',
				description: 'npm run dev',
				tool_use_id: null,
			})
		);
		hoisted.onEvent!(caughtUp(1));
		flushRaf();

		const active = deps.state.activeTasks as Array<{ id: string; kind: string }>;
		expect(active).toHaveLength(1);
		expect(active[0].id).toBe('sh1');
		expect(active[0].kind).toBe('shell');
	});

	it('settles a shell with no tool_use_id on its terminal row', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));

		hoisted.onEvent!(
			taskUpdated('sh2', 'running', { kind: 'shell', tool_use_id: null })
		);
		flushRaf();
		expect(deps.state.activeTasks as unknown[]).toHaveLength(1);

		hoisted.onEvent!(
			taskUpdated('sh2', 'completed', { kind: 'shell', tool_use_id: null })
		);
		flushRaf();
		expect(deps.state.activeTasks as unknown[]).toHaveLength(0);
	});

	it('a running shell survives turn.completed (the staleness heal exempts shells)', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));

		hoisted.onEvent!(taskUpdated('sh3', 'running', { kind: 'shell' }));
		hoisted.onEvent!({
			type: 'turn.completed',
			id: 'evt-turn-done',
			seq: 0,
			session_id: 's1',
			created_at: '2026-07-12T00:00:00.000Z',
		});
		flushRaf();

		expect(deps.state.activeTasks as unknown[]).toHaveLength(1);
	});
});

// ─── #320: the strip follows the registry's running list ─────────────────────

describe('feedController running strip vs the task registry (#320)', () => {
	const W = 'worker-320';
	const at = (iso: string) => ({ created_at: iso });
	const registryRow = {
		id: W, subject: 'Backend fix', status: 'running' as const, kind: 'agent' as const, summary: null,
		// Resumed again at 00:55 (after the log's settle at 00:51:34.309) with
		// its start frame lost: only the registry knows it is running.
		toolUseId: W, startedAt: '2026-10-21T00:55:02.000+00:00', updatedAt: '2026-10-21T00:55:02.000+00:00',
	};
	// The parent's log around the delivered report: resumed (running), parked on
	// it, the report delivered with a terminal frame, parked on it again.
	const history = (parkNames: string[]) => [
		{ ...taskUpdated(W, 'running', { description: 'Backend fix', kind: 'agent' }), seq: 1, ...at('2026-10-21T00:44:29.874Z') },
		{ type: 'turn.parked', id: 'park-1', seq: 2, session_id: 's1', turn_id: 'turn-p', task_ids: [W] },
		// Pre-fix backend: the wake turn wrote a terminal frame for the report.
		{ ...taskUpdated(W, 'completed', { kind: 'agent' }), seq: 3, turn_id: 'turn-p', ...at('2026-10-21T00:51:34.309Z') },
		{ type: 'turn.parked', id: 'park-2', seq: 4, session_id: 's1', turn_id: 'turn-p', task_ids: parkNames },
	];

	it('keeps a worker the park names on the published strip after its report', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		for (const e of history([W])) hoisted.onEvent!(e);
		hoisted.onEvent!(caughtUp(4));
		expect((deps.state.activeTasks as Array<{ id: string }>).map((t) => t.id)).toEqual([W]);
	});

	it('a /live list that lands during the backfill is applied after it', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		// A log whose last park does not name the worker: only the registry knows.
		hoisted.onEvent!(history([])[0]);
		expect(feedController.reconcileRunningTasks('s1', [registryRow])).toBe(true);
		for (const e of history([]).slice(1)) hoisted.onEvent!(e);
		hoisted.onEvent!(caughtUp(4));
		expect((deps.state.activeTasks as Array<{ id: string }>).map((t) => t.id)).toEqual([W]);
		// ...and a fold for an unrelated event does not wipe it.
		hoisted.onEvent!({ ...textDelta('later', 'hello'), seq: 5 });
		vi.advanceTimersByTime(STREAM_FOLD_MS);
		flushRaf();
		expect((deps.state.activeTasks as Array<{ id: string }>).map((t) => t.id)).toEqual([W]);
	});
});

// ─── Browser-panel auto-open on a live browser tool.use ──────────────────────

describe('feedController browser-panel auto-open', () => {
	it('auto-opens on a LIVE mcp__browser__* tool.use', () => {
		const deps = makeDeps();
		deps.state.sessionId = 'browser-live';
		feedController.attach(deps);
		feedController.start('browser-live');
		hoisted.onEvent!(caughtUp(0)); // enter live mode

		expect(browserPanel.forSession('browser-live').open).toBe(false);
		hoisted.onEvent!(toolUse('t1', 'mcp__browser__browser_navigate'));
		expect(browserPanel.forSession('browser-live').open).toBe(true);
	});

	it('auto-opens on a browser tool.use in a backlog that reaches an open chat', () => {
		const deps = makeDeps();
		deps.state.sessionId = 'browser-backlog';
		feedController.attach(deps);
		feedController.start('browser-backlog');
		hoisted.onEvent!(caughtUp(0));
		hoisted.onEvent!({ type: 'catching_up' });
		hoisted.onEvent!(toolUse('t1', 'mcp__browser__browser_navigate'));
		hoisted.onEvent!(caughtUp(1));
		expect(browserPanel.forSession('browser-backlog').open).toBe(true);
	});

	it('does NOT open during history backfill (before caught_up)', () => {
		const deps = makeDeps();
		deps.state.sessionId = 'browser-history';
		feedController.attach(deps);
		feedController.start('browser-history');

		// A backfilled browser tool.use (no caught_up yet) must not pop the panel.
		hoisted.onEvent!(toolUse('t1', 'mcp__browser__browser_navigate'));
		expect(browserPanel.forSession('browser-history').open).toBe(false);

		// Once caught up, the same backfilled event is not replayed, so still closed.
		hoisted.onEvent!(caughtUp(1));
		expect(browserPanel.forSession('browser-history').open).toBe(false);
	});
});

// ─── S2: transcript cache + from_seq resume ──────────────────────────────────

/** A user message carrying an explicit seq, so the reducer's resume cursor
 *  (lastSeq) actually advances and the state becomes cacheable. */
function userMessageAt(seq: number, content: string): Record<string, unknown> {
	return {
		type: 'message.user',
		id: `evt-u-${seq}`,
		seq,
		session_id: 's1',
		created_at: '2026-07-12T00:00:00.000Z',
		content,
	};
}

/** Hydrate a session to a complete, cacheable state: N messages + a real
 *  `caught_up` sentinel (the ONLY thing that makes a state cacheable, R1). */
function hydrate(sessionId: string, seqs: number[]): void {
	feedController.start(sessionId);
	for (const seq of seqs) hoisted.onEvent!(userMessageAt(seq, `m${seq}`));
	hoisted.onEvent!(caughtUp(seqs[seqs.length - 1] ?? 0));
}

describe('feedController parked turn', () => {
	it('publishes turnParked from turn.parked until the wake turn starts', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));
		flushRaf();
		const turn = (type: string, id: string, turnId: string) => ({
			type, id, seq: 0, session_id: 's1', created_at: '2026-07-12T00:00:00.000Z', turn_id: turnId,
		});
		hoisted.onEvent!(turn('turn.started', 'ts1', 't1'));
		hoisted.onEvent!(turn('turn.completed', 'tc1', 't1'));
		hoisted.onEvent!(turn('turn.parked', 'tp1', 't1'));
		flushRaf();
		expect(deps.state.turnParked).toBe(true);
		// The last background task finishing does not end the park on its own.
		hoisted.onEvent!(taskUpdated('bg-1', 'completed', { kind: 'agent' }));
		flushRaf();
		expect(deps.state.turnParked).toBe(true);
		hoisted.onEvent!(turn('turn.started', 'ts2', 't2'));
		flushRaf();
		expect(deps.state.turnParked).toBe(false);
	});
});

describe('feedController long backfill (no visible replay)', () => {
	it('keeps the status the view already shows while history replays turns and tasks', () => {
		const deps = makeDeps({ isLoadingSession: true, isRestoringSession: true, isStreaming: false });
		feedController.attach(deps);
		feedController.start('s1');
		const snapshots: Array<[unknown, unknown, unknown]> = [];
		const turn = (type: string, id: string, extra: Record<string, unknown> = {}) => ({
			type, id, seq: 0, session_id: 's1', created_at: '2026-07-12T00:00:00.000Z', turn_id: 't1', ...extra,
		});
		const history = [
			turn('turn.started', 'ts1'),
			taskUpdated('bg-1', 'running', { kind: 'agent' }),
			turn('turn.completed', 'tc1'),
			turn('turn.parked', 'tp1'),
			taskUpdated('bg-1', 'completed', { kind: 'agent' }),
			turn('turn.started', 'ts2', { turn_id: 't2' }),
			turn('turn.completed', 'tc2', { turn_id: 't2' }),
		];
		for (const ev of history) {
			hoisted.onEvent!(ev);
			vi.advanceTimersByTime(400);
			snapshots.push([deps.state.isStreaming, deps.state.optimisticStreaming, deps.state.activeTasks]);
		}
		// Working → parked → done replayed without the view ever seeing a step.
		expect(new Set(snapshots.map((s) => JSON.stringify(s))).size).toBe(1);
		expect(deps.state.isStreaming).toBe(false);

		hoisted.onEvent!(caughtUp(7));
		expect(deps.state.isStreaming).toBe(false);
		expect(deps.state.isLoadingSession).toBe(false);
	});

	it('a replayed rewind before caught_up leaves only the surviving messages', () => {
		const deps = makeDeps({ isLoadingSession: true, isRestoringSession: true });
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(userMessageAt(1, 'kept'));
		vi.advanceTimersByTime(750);
		hoisted.onEvent!(textDelta('reply', 'ok'));
		vi.advanceTimersByTime(750);
		hoisted.onEvent!(userMessageAt(2, 'rewound away'));
		hoisted.onEvent!({
			type: 'transcript.rewound',
			id: 'evt-rw',
			seq: 3,
			session_id: 's1',
			created_at: '2026-07-12T00:00:00.000Z',
			from_seq: 2,
		});
		hoisted.onEvent!(userMessageAt(4, 'after'));
		hoisted.onEvent!(caughtUp(4));

		const msgs = deps.state.messages as Array<{ content: string }>;
		expect(msgs.map((m) => m.content)).toEqual(['kept', 'ok', 'after']);
		expect(deps.state.isStreaming).toBe(false);
	});
});

describe('feedController unreadable session (#1908)', () => {
	it.each([404, 403])('stops the feed and tells the store once on HTTP %i', (status) => {
		const onSessionUnavailable = vi.fn();
		const deps = { ...makeDeps({ isLoadingSession: true }), onSessionUnavailable };
		feedController.attach(deps);
		feedController.start('s1');
		expect(feedController.isFeeding('s1')).toBe(true);

		hoisted.onUnavailable!(status);
		expect(onSessionUnavailable).toHaveBeenCalledTimes(1);
		expect(onSessionUnavailable).toHaveBeenCalledWith('s1', status);
		expect(feedController.isFeeding()).toBe(false);
		expect(hoisted.stops).toBe(1);
		expect(feedController.hasCachedTranscript('s1')).toBe(false);

		// A late duplicate from the dead feed is ignored.
		hoisted.onUnavailable!(status);
		expect(onSessionUnavailable).toHaveBeenCalledTimes(1);
	});
});

describe('feedController log epoch (resume verification)', () => {
	it('caches the log epoch with the transcript and sends it on resume', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		hoisted.feedEpoch = 'ep-1';
		hydrate('s1', [1, 2, 3]);
		expect(feedController.hasLogEpoch('s1')).toBe(true);
		expect(feedController.hasLogEpoch('other')).toBe(false);
		feedController.stop();
		hoisted.feedEpoch = null;

		feedController.start('s1');
		expect(hoisted.fromSeq).toBe(3);
		expect(hoisted.epochs.at(-1)).toBe('ep-1');
		expect(feedController.hasLogEpoch('s1')).toBe(true);
	});

	it('rendered assistant texts take the log epoch the feed learns at caught_up (#2249)', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		// Backfill: the fake feed does not know its epoch until the sentinel.
		hoisted.onEvent!({ ...textDelta('d1', 'Staging '), seq: 4 });
		hoisted.onEvent!({ ...textDelta('d2', 'or prod?'), seq: 6 });
		hoisted.feedEpoch = 'ep-7';
		hoisted.onEvent!(caughtUp(6));
		flushRaf();
		const msg = (deps.state.messages as ChatMessage[]).find((m) => m.role === 'assistant');
		expect(msg).toMatchObject({ content: 'Staging or prod?', seq: 6, epoch: 'ep-7' });
		// Live deltas stamp it directly.
		hoisted.onEvent!({ ...textDelta('d3', ' Now.'), seq: 9 });
		flushRaf();
		vi.advanceTimersByTime(500);
		const live = (deps.state.messages as ChatMessage[]).find((m) => m.role === 'assistant');
		expect(live).toMatchObject({ seq: 9, epoch: 'ep-7' });
		hoisted.feedEpoch = null;
	});

	it('a reset frame drops the cached transcript and reloads the session from seq 0', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		hoisted.feedEpoch = 'ep-1';
		hydrate('s1', [1, 2, 3]);
		feedController.stop();
		hoisted.feedEpoch = null;

		feedController.start('s1');
		expect(hoisted.fromSeq).toBe(3);
		const opened = hoisted.creates;
		hoisted.onEvent!({ type: 'reset', reason: 'epoch', epoch: 'ep-2' });

		expect(feedController.hasCachedTranscript('s1')).toBe(false);
		expect(hoisted.creates).toBe(opened + 1);
		expect(hoisted.fromSeq).toBe(0);
		expect(hoisted.epochs.at(-1)).toBeNull();
		expect(deps.state.messages).toHaveLength(0);
		expect(deps.state.isLoadingSession).toBe(true);

		// The new log hydrates atomically as a fresh load.
		hoisted.onEvent!(userMessageAt(1, 'new log'));
		hoisted.onEvent!(caughtUp(1));
		expect((deps.state.messages as Array<{ content: string }>).map((m) => m.content)).toEqual([
			'new log',
		]);
	});

	it('invalidateUnverified() keeps only transcripts the server can vouch for', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		hoisted.feedEpoch = 'ep-a';
		hydrate('with-epoch', [1, 2]);
		feedController.stop();
		hoisted.feedEpoch = null;
		hydrate('no-epoch', [1, 2]);
		feedController.stop();

		feedController.invalidateUnverified();
		expect(feedController.hasCachedTranscript('with-epoch')).toBe(true);
		expect(feedController.hasCachedTranscript('no-epoch')).toBe(false);
	});
});

describe('feedController transcript cache (S2)', () => {
	it('a switch back folds the cached transcript synchronously and resumes at lastSeq', () => {
		const deps = makeDeps();
		feedController.attach(deps);

		// Open s1, hydrate it, then leave (the switcher stops the feed).
		hydrate('s1', [1, 2, 3]);
		expect(hoisted.opened[0]).toEqual({ sessionId: 's1', fromSeq: 0 });
		feedController.stop();

		// Come back. The transcript must be on screen in the SAME synchronous
		// call — no spinner, no empty list, no fold scheduled for later.
		deps.update.mockClear();
		deps.update((s) => ({ ...s, messages: [], isLoadingSession: true, isRestoringSession: true }));
		const callsBeforeStart = deps.update.mock.calls.length;
		feedController.start('s1');

		expect(deps.update.mock.calls.length).toBe(callsBeforeStart + 1);
		expect((deps.state.messages as unknown[]).length).toBe(3);
		expect(deps.state.isLoadingSession).toBe(false);
		expect(deps.state.isRestoringSession).toBe(false);

		// …and the feed resumes at the cached cursor instead of replaying the log.
		expect(hoisted.fromSeq).toBe(3);
	});

	it('R1: a hydration completed by the FLOOR (no sentinel) is never cached', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(userMessageAt(1, 'partial'));
		// Stall → the floor publishes what arrived, but the sentinel is still owed
		// so this state is NOT known to be complete.
		vi.advanceTimersByTime(CATCHUP_FALLBACK_MS);
		expect(deps.state.messages).toHaveLength(1);
		feedController.stop();

		expect(feedController.hasCachedTranscript('s1')).toBe(false);
		feedController.start('s1');
		expect(hoisted.fromSeq).toBe(0); // full replay
	});

	it('R2: a rewind replayed on a RESUMED feed truncates, so it needs no invalidation', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		hydrate('s1', [1, 2, 3]);
		feedController.stop();

		// The rewind happened while the user was away. It is an APPENDED event
		// (never a row deletion), so the resume replays it and the reducer drops
		// everything created at/after its from_seq — exactly what a full replay
		// would have produced.
		feedController.start('s1');
		hoisted.onEvent!({
			type: 'transcript.rewound',
			id: 'evt-rw',
			seq: 4,
			session_id: 's1',
			created_at: '2026-07-12T00:00:00.000Z',
			from_seq: 2,
		});
		hoisted.onEvent!(caughtUp(4));

		const msgs = deps.state.messages as Array<{ content: string }>;
		expect(msgs.map((m) => m.content)).toEqual(['m1']);
	});

	it('R4: an event at/below the resume cursor discards the cache and replays from 0', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		hydrate('s1', [1, 2, 3]);
		feedController.stop();

		feedController.start('s1');
		expect(hoisted.fromSeq).toBe(3);

		// The server filter is `seq > from_seq`, so this cannot happen for the log
		// the cache was built from: the log was rewritten (restore, seq reset, an
		// id reused by a fork). Trusting the cache here would show a transcript
		// that never existed.
		hoisted.onEvent!(userMessageAt(2, 'not-our-log'));

		expect(feedController.hasCachedTranscript('s1')).toBe(false);
		expect(hoisted.fromSeq).toBe(0); // re-hydrating from scratch
		expect(deps.state.isLoadingSession).toBe(true);
		expect(deps.state.messages).toHaveLength(0);
	});

	it('caches an empty log a real sentinel caught up, so re-opening a cleared chat IN PLACE keeps it settled', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		// A cleared chat: its log has no events, the sentinel says so.
		hydrate('s1', []);
		expect(deps.state.isLoadingSession).toBe(false);
		feedController.stop();
		expect(feedController.hasCachedTranscript('s1')).toBe(true);

		// Re-open while the view still shows it settled and empty (the deep-link
		// boot re-opens the linked chat once its row is in). The switcher primes
		// its single update with the patch, so it never shows cleared → loading
		// → cleared.
		const patch = feedController.cachedPatch('s1');
		expect(patch?.messages).toEqual([]);
		expect(patch?.isLoadingSession).toBe(false);
		deps.update((s) => ({ ...s, ...patch }));
		feedController.start('s1');
		expect(deps.state.isLoadingSession).toBe(false);
		expect(hoisted.fromSeq).toBe(0);
		// A message sent elsewhere meanwhile still arrives on the resumed feed.
		hoisted.onEvent!(userMessageAt(1, 'later'));
		hoisted.onEvent!(caughtUp(1));
		expect((deps.state.messages as Array<{ content: string }>).map((m) => m.content)).toEqual(['later']);
	});

	it('never presents a cached EMPTY log as settled to a view opening it from elsewhere', () => {
		// The chat was empty when this tab last saw it; since then another
		// device, a mirror replication or a background delivery wrote to it.
		// Showing the cached emptiness would read "Conversation cleared" and
		// then jump to the messages.
		const deps = makeDeps();
		feedController.attach(deps);
		hydrate('s1', []);
		feedController.stop();
		expect(feedController.hasCachedTranscript('s1')).toBe(true);

		// The user is on another chat, then opens s1 (the switcher's reset).
		deps.update((s) => ({ ...s, sessionId: 's2', messages: [{ id: 'x', role: 'user', content: 'other' }] as never, isLoadingSession: false }));
		expect(feedController.cachedPatch('s1')).toBeNull();
		const published: ActiveSessionState[] = [];
		const write = deps.update.getMockImplementation()!;
		deps.update.mockImplementation((fn) => {
			write(fn);
			published.push(deps.state);
		});
		deps.update((s) => ({ ...s, sessionId: 's1', messages: [], isLoadingSession: true }));
		feedController.start('s1');
		// Still loading: the empty entry is only the resume cursor.
		expect(deps.state.isLoadingSession).toBe(true);
		expect(hoisted.fromSeq).toBe(0);
		hoisted.onEvent!(userMessageAt(1, 'written elsewhere'));
		expect(deps.state.isLoadingSession).toBe(true);
		hoisted.onEvent!(caughtUp(1));
		expect(deps.state.isLoadingSession).toBe(false);
		expect((deps.state.messages as Array<{ content: string }>).map((m) => m.content)).toEqual(['written elsewhere']);
		// No frame of s1 was ever a settled empty chat (the "cleared" surface).
		const clearedFrames = published.filter(
			(s) => s.sessionId === 's1' && !s.isLoadingSession && !s.isRestoringSession && s.messages.length === 0
		);
		expect(clearedFrames).toEqual([]);
	});

	it('never caches rows the log does not hold yet (an optimistic send before its first event)', () => {
		const deps = makeDeps({
			messages: [
				{ id: 'opt-1', role: 'user', content: 'hi', commandId: 'req-abc', timestamp: '2026-07-15T00:00:00.000Z' },
			],
			isStreaming: true,
		} as unknown as Partial<ActiveSessionState>);
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));
		expect((deps.state.messages as unknown[]).length).toBe(1);
		feedController.stop();
		expect(feedController.hasCachedTranscript('s1')).toBe(false);
	});
});

// ─── S6: isStreaming has ONE writer ──────────────────────────────────────────

describe('feedController isStreaming single-writer (S6)', () => {
	function turnStarted(seq: number): Record<string, unknown> {
		return {
			type: 'turn.started',
			id: `evt-turn-${seq}`,
			seq,
			session_id: 's1',
			created_at: '2026-07-12T00:00:00.000Z',
			turn_id: `turn-${seq}`,
		};
	}
	function turnCompleted(seq: number, turnId: string): Record<string, unknown> {
		return {
			type: 'turn.completed',
			id: `evt-done-${seq}`,
			seq,
			session_id: 's1',
			created_at: '2026-07-12T00:00:00.000Z',
			turn_id: turnId,
		};
	}

	it('a fold between the optimistic flip and turn.started never flips it back', () => {
		// This is the reported stutter: the send (or a WS `start`) set streaming
		// true, then an SSE frame folded BEFORE `turn.started` reset it from the
		// reducer, then `turn.started` set it true again.
		const deps = makeDeps({ isStreaming: true, optimisticStreaming: true });
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));
		expect(deps.state.isStreaming).toBe(true);

		// A frame that is NOT turn.started folds — the indicator must hold.
		hoisted.onEvent!(userMessageAt(1, 'hi'));
		flushRaf();
		expect(deps.state.isStreaming).toBe(true);
		expect(deps.state.optimisticStreaming).toBe(true);

		// The server confirms: the reducer takes over and the flag is retired.
		hoisted.onEvent!(turnStarted(2));
		flushRaf();
		expect(deps.state.isStreaming).toBe(true);
		expect(deps.state.optimisticStreaming).toBe(false);

		// And the reducer alone ends it — no stale optimistic flag revives it.
		hoisted.onEvent!(turnCompleted(3, 'turn-2'));
		flushRaf();
		expect(deps.state.isStreaming).toBe(false);
		expect(deps.state.optimisticStreaming).toBe(false);
	});
});

// ─── W7: the feed owns usage once it has published any ───────────────────────

describe('feedController usage ownership (W7)', () => {
	function turnUsage(seq: number, inputTokens: number): Record<string, unknown> {
		return {
			type: 'turn.usage',
			id: `evt-usage-${seq}`,
			seq,
			session_id: 's1',
			created_at: '2026-07-12T00:00:00.000Z',
			usage: { input_tokens: inputTokens, output_tokens: 1 },
		};
	}

	it('keeps the output row a session total across per-call usage records', () => {
		const deps = makeDeps({ totalTokensOut: 900 }); // seeded from /live
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));
		// Per-call records (partial while streaming) never replace the total.
		hoisted.onEvent!(turnUsage(1, 100));
		flushRaf();
		expect(deps.state.totalTokensOut).toBe(900);
		const completed = (seq: number, tokensOut: number) => ({
			type: 'turn.completed', id: `evt-done-${seq}`, seq, session_id: 's1',
			created_at: '2026-07-12T00:00:00.000Z', usage: { tokens_in: 10, tokens_out: tokensOut },
		});
		hoisted.onEvent!(completed(2, 400));
		hoisted.onEvent!(turnUsage(3, 120));
		hoisted.onEvent!(completed(4, 250));
		flushRaf();
		// The replayed log sums every completed turn (was: the last call's 1).
		expect(deps.state.totalTokensOut).toBe(650);
	});

	it('claims the usage fields only once a turn.usage has been folded', () => {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));
		// A slow /live snapshot landing now is the only source there is.
		expect(feedController.hasAppliedUsage('s1')).toBe(false);

		hoisted.onEvent!(turnUsage(1, 12345));
		flushRaf();
		expect(deps.state.totalTokensIn).toBe(12345);
		// From here a snapshot carrying older DB totals must not roll it back.
		expect(feedController.hasAppliedUsage('s1')).toBe(true);
		expect(feedController.hasAppliedUsage('other')).toBe(false);
	});
});

describe('feedController turn-error banner (#1082, #1175, #1238)', () => {
	const FAILED = 'provider returned HTTP 500';
	const logged = (type: string, seq: number, fields: Record<string, unknown> = {}) =>
		({ type, id: `ev-${seq}`, seq, session_id: 's1', created_at: '2026-07-12T00:00:00.000Z', ...fields });
	const failure = (turn: string, seq: number, message = FAILED) => [
		logged('turn.started', seq, { turn_id: turn }),
		logged('turn.aborted', seq + 1, { turn_id: turn, reason: 'error', message }),
	];
	const success = (turn: string, seq: number) => [
		logged('turn.started', seq, { turn_id: turn }),
		logged('turn.completed', seq + 1, { turn_id: turn }),
	];

	function chat(history: Record<string, unknown>[] = [], hydrated = true) {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		for (const e of history) hoisted.onEvent!(e);
		if (hydrated) hoisted.onEvent!(caughtUp(history.length ? (history.at(-1)!.seq as number) : 0));
		const socket = createMessageHandlers({ update: deps.update, getState: deps.getState } as unknown as MessageHandlerDeps);
		// The runtime's `error` frame, naming its turn (#1238) or, from an older worker, not.
		const raise = (turnId: string | null) => {
			socket.handleMessage({ type: 'error', session_id: 's1', message: FAILED, ...(turnId ? { turn_id: turnId } : {}) });
		};
		/** Live events, each folded on its own frame: the banner after each. */
		const live = (events: Record<string, unknown>[]) =>
			events.map((e) => {
				hoisted.onEvent!(e);
				flushRaf();
				return deps.state.error === FAILED ? 'shown' : 'cleared';
			});
		return { deps, raise, live };
	}

	it('clears the banner on the live fold once another turn finishes cleanly, not before', () => {
		const { deps, raise, live } = chat([logged('turn.started', 1, { turn_id: 't1' })]);
		raise('t1');
		expect(deps.state.error).toBe(FAILED);
		expect(live([logged('turn.aborted', 2, { turn_id: 't1', reason: 'error', message: FAILED }), ...success('t2', 3)]))
			.toEqual(['shown', 'shown', 'cleared']);
	});

	// Round 5 S7: a voice tool result persists through a synthetic `voice-tool-*`
	// turn whose lifecycle the reducer ignores; its turn.completed is no successor.
	const voiceTool = (seq: number) => [
		logged('turn.started', seq, { turn_id: 'voice-tool-call' }),
		logged('tool.use', seq + 1, { turn_id: 'voice-tool-call', tool_use_id: 'call', name: 'WebSearch', input: {} }),
		logged('tool.result', seq + 2, { turn_id: 'voice-tool-call', tool_use_id: 'call', is_error: true, content_preview: 'search failed' }),
		logged('turn.completed', seq + 3, { turn_id: 'voice-tool-call', stop_reason: 'tool_result' }),
	];

	it('round 5 S7: a timely frame survives a voice tool\'s synthetic turn finishing, then clears on a real successor', () => {
		const { raise, live } = chat(failure('t1', 1));
		raise('t1');
		expect(live(voiceTool(3))).toEqual(['shown', 'shown', 'shown', 'shown']);
		expect(live(success('t2', 7))).toEqual(['shown', 'cleared']);
	});

	it('a frame naming no turn (older worker) stays through a reconnect gap and later outcomes until sent', () => {
		const { deps, raise, live } = chat(success('t0', 1));
		hoisted.onOpen!();
		raise(null);
		expect(live([...failure('t1', 3), ...success('t2', 5)])).toEqual(['shown', 'shown', 'shown', 'shown']);
		hoisted.onEvent!(caughtUp(6));
		expect(live([...failure('t3', 7), ...success('t4', 9)])).toEqual(['shown', 'shown', 'shown', 'shown']);
		expect(deps.state.error).toBe(FAILED);
	});

});

describe('turn-error banner held for its turn\'s own row (#1341)', () => {
	const MSG = 'provider returned HTTP 500: fake-ai: scripted internal server error';
	function liveTurn() {
		const deps = makeDeps();
		feedController.attach(deps);
		feedController.start('s1');
		hoisted.onEvent!(caughtUp(0));
		hoisted.onEvent!({ type: 'turn.started', id: 'ts', session_id: 's1', turn_id: 't1', seq: 1 });
		hoisted.onEvent!({ type: 'message.user', id: 'mu', session_id: 's1', turn_id: 't1', seq: 2, content: 'hi' });
		vi.advanceTimersByTime(STREAM_FOLD_MS);
		flushRaf();
		// The socket's error frame, as ws-message-handlers sets it.
		deps.update(s => ({ ...s, error: MSG }));
		expect(feedController.raiseTurnError('s1', MSG, 't1')).toBe('shown');
		return deps;
	}
	const abortT1 = (message = MSG) =>
		({ type: 'turn.aborted', id: 'ta', session_id: 's1', turn_id: 't1', seq: 3, reason: 'error', message });

	it('holds the banner back while the matching error row arrives, so the failure shows once', () => {
		const deps = liveTurn();
		expect(visibleTurnError(deps.state)).toBeNull();
		hoisted.onEvent!(abortT1());
		vi.advanceTimersByTime(STREAM_FOLD_MS);
		flushRaf();
		vi.advanceTimersByTime(TURN_ERROR_ROW_GRACE_MS * 2);
		expect(deps.state.error).toBe(MSG);
		expect(visibleTurnError(deps.state)).toBeNull();
		expect(deps.state.messages.filter(m => m.systemSubtype === 'error' && m.content === MSG)).toHaveLength(1);
		feedController.stop();
	});
});
