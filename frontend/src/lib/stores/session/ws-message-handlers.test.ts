/**
 * Tests for ws-message-handlers.ts — Message dispatch and key handler behavior.
 *
 * Architecture (SSE-fed): the SSE-fed reducer (feedController) owns the session
 * transcript and its streaming state — it is the sole writer of `messages` /
 * isStreaming for the active session. These handlers NEVER render stream content;
 * they adopt sessions (start the feed), manage permissions/questions and the
 * cross-session streaming map, and fire side-effect callbacks (completion
 * notifications, error banners).
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import {
	createMessageHandlers,
	SESSION_LIST_RELOAD_DEBOUNCE_MS,
	SEND_MAYBE_APPLIED_MESSAGE,
	type MessageHandlerDeps,
	type InternalMutableState,
} from './ws-message-handlers';
import type { AttentionMap } from './attention';
import type { ActiveSessionState } from '../active-session';
import { compactingSessions } from '../streaming-sessions';

// Mock the side-effect services the error handlers call. Keeps this a true unit
// test of message dispatch — isolated from the heavy active-session/layout
// module graph, and no real network POST or chat navigation fires. The services
// have their own dedicated tests (error-reporter.test.ts, fix-with-ai.test.ts).
vi.mock('$lib/services/error-reporter', () => ({ reportClientError: vi.fn() }));
vi.mock('$lib/services/fix-with-ai', () => ({ startFixChat: vi.fn() }));
// Error actions read the support capabilities; drive them per test.
vi.mock('$lib/stores/support-report.svelte', () => ({
	canSendSupportReport: vi.fn(() => true),
	canFixWithAi: vi.fn(() => false),
	openSupportReport: vi.fn(),
}));
// The unified notification funnel: assert the handler feeds server events into
// the store via `notify.ingest`, rather than rendering them itself. `notify.error`
// is used by the failed-answer-relay path to toast the user.
vi.mock('../notifications', () => ({ notify: { ingest: vi.fn(), error: vi.fn(), warning: vi.fn(), banner: vi.fn() } }));
// The SSE-fed reducer singleton. Session adoption (session_created/start) starts
// the feed; mock it so we can assert adoption without a real EventSource, and so
// isFeeding() reports "not yet feeding" (the branch that triggers start()).
vi.mock('./v2/feed-controller', () => ({
	feedController: {
		attach: vi.fn(),
		start: vi.fn(),
		stop: vi.fn(),
		restart: vi.fn(),
		isFeeding: vi.fn(() => false),
		invalidate: vi.fn(),
		retractOptimisticSend: vi.fn(),
		raiseTurnError: vi.fn(() => 'shown'),
		settleRetiredSends: vi.fn(),
		noteTurnStart: vi.fn(),
	},
	// Mirrors the real constant: `start` marks streaming OPTIMISTICALLY so the
	// fold clears it once the reducer confirms the turn, instead of competing
	// with the feed as a second writer of isStreaming.
	OPTIMISTIC_STREAMING_ON: { isStreaming: true, optimisticStreaming: true },
}));

import { notify } from '../notifications';
import { awayMode } from '../away-mode.svelte';
import { startFixChat } from '$lib/services/fix-with-ai';
import { canFixWithAi, openSupportReport } from '$lib/stores/support-report.svelte';
import { feedController } from './v2/feed-controller';
import { pendingQueue } from './pending-queue';
import { composerSuggestion } from './composer-suggestion';
import { markQuestionSent, sentQuestions } from './sent-questions';
import { get } from 'svelte/store';
import { rateLimit, resolveBucket } from '../rate-limit';
import { sessionEphemeralCache } from '../session-cache';
import { fixedAgentChats } from '../subagent-chats';
import { noteSentEffortPin } from './sent-effort-pin';
import { __resetWatchChats, chatAnswer, watchChats } from '../watch-chats';
import { thoughtChoices } from './thought-choices';
import { _resetProseQuestions, proseQuestionSessions, observeSessionRows,
	rememberLeavingProseQuestion } from './prose-questions';

// ─── Test Helpers ───────────────────────────────────────────────────────────

function createMockInternal(): InternalMutableState {
	return {
		pendingTools: new Set(),
		awaitingNewSession: false,
		pendingRequestId: null,
		stopRequestedBeforeSession: false,
		worktreeCreationGeneration: 0,
		worktreeCreateAbort: null,
	};
}

function createMockDeps(overrides?: Partial<MessageHandlerDeps>): MessageHandlerDeps {
	return {
		update: vi.fn((fn) => fn(mockState())),
		getState: vi.fn(() => mockState()),
		wsSend: vi.fn(() => true),
		streamingSessions: {
			update: vi.fn(),
			set: vi.fn(),
		},
		backgroundPermissions: {
			update: vi.fn(),
		},
		gitRefreshStatus: vi.fn(),
		gitRefreshDiffStats: vi.fn(),
		gitRefreshPrState: vi.fn(),
		gitGetProjectId: vi.fn(() => null),
		gitGetLoading: vi.fn(() => false),
		appLoadSessions: vi.fn(),
		appLoadApiUserSessions: vi.fn(),
		mergeSessionPatch: vi.fn(() => true),
		internal: createMockInternal(),
		onNewChat: vi.fn(),
		onPersistSession: vi.fn(),
		onNotifySessionComplete: vi.fn(),
		onNotifyWaitingForResponse: vi.fn(),
		wsIsConnected: vi.fn(() => true),
		clearStopTimeout: vi.fn(),
		...overrides,
	};
}

function mockState(): ActiveSessionState {
	return {
		sessionId: 'session-1',
		mode: 'code',
		title: '',
		messages: [],
		isStreaming: false,
		liveTurnId: null,
		liveModel: null,
		liveRequestedModel: null,
		liveProvider: null,
		wsConnected: true,
		wsReconnectRequired: false,
		wsManualReconnect: 'idle',
		error: null,
		profile: 'default',
		sessionProfileId: null,
		currentQueryProfileId: null,
		project: '',
		projectV2Id: null,
		totalTokensIn: 0,
		totalTokensOut: 0,
		totalCacheCreationTokens: 0,
		totalCacheReadTokens: 0,
		contextUsed: null,
		liveContextUsage: null,
		contextMax: 0,
		modelOverride: null,
		permissionModeOverride: null,
		effortLevelOverride: null,
		fastMode: false,
		contextWindowChoice: '1m',
		pendingPermissions: [],
		deferredPermissions: [],
		pendingQuestions: [],
		queuedMessages: [],
		pendingPeerMessages: [],
		activeTasks: [],
		draft: '',
		scrollTop: 0,
		streamStartTime: null,
		worktreeIntent: 'local',
	deviceIntent: null,
		worktreeBranch: '',
		worktreeBaseBranch: '',
		worktreeCreateNewBranch: true,
		worktreeId: null,
		worktreeMode: 'new',
		selectedWorktreeBranch: null,
		isCreatingWorktree: false,
		worktreeError: null,
		worktreeDeleted: false,
		pendingRestorePrompt: null,
		isRestoringSession: false,
		isLoadingSession: false,
	};
}

// ─── Tests ──────────────────────────────────────────────────────────────────

describe('ws-message-handlers', () => {
	let deps: MessageHandlerDeps;
	let handlers: ReturnType<typeof createMessageHandlers>;

	beforeEach(() => {
		(feedController.start as ReturnType<typeof vi.fn>).mockClear();
		(feedController.noteTurnStart as ReturnType<typeof vi.fn>).mockClear();
		(feedController.isFeeding as ReturnType<typeof vi.fn>).mockReturnValue(false);
		deps = createMockDeps();
		handlers = createMessageHandlers(deps);
	});

	describe('composer suggestions', () => {
		it.each([true, false])('routes a hint notification to the authoritative reader (envelope: %s)', envelope => {
			const receive = vi.spyOn(composerSuggestion, 'receive').mockImplementation(() => {});
			const frame = { type: 'composer_suggestion', session_id: 'session-1', turn_id: 't', suggestion: 'Next?' };
			handlers.handleMessage(envelope ? { event_type: 'stream_frame', data: frame } : frame);
			expect(receive).toHaveBeenCalledWith(frame);
			receive.mockRestore();
		});
		it.each(['stopped', 'interrupted', 'error'])('invalidates current-session %s, not background events', type => {
			const invalidate = vi.spyOn(composerSuggestion, 'invalidate');
			handlers.handleMessage({ type, session_id: 'other', message: 'test' });
			expect(invalidate).not.toHaveBeenCalled();
			handlers.handleMessage({ type, session_id: 'session-1', message: 'test' });
			expect(invalidate).toHaveBeenCalledOnce();
			invalidate.mockRestore();
		});
	});

	describe('rate_limit frames', () => {
		it('drops a frame without a window type, logging once, and forwards typed ones', () => {
			const apply = vi.spyOn(rateLimit, 'applyLiveEvent').mockImplementation(() => {});
			const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
			try {
				handlers.handleMessage({ type: 'rate_limit', status: 'rejected', utilization: 0.9 });
				handlers.handleMessage({ type: 'rate_limit', rate_limit_type: '', utilization: 0.9 });
				handlers.handleMessage({ type: 'rate_limit', rate_limit_type: null, status: 'allowed' });
				expect(apply).not.toHaveBeenCalled();
				expect(warn.mock.calls.filter((c) => String(c[0]).includes('rate_limit'))).toHaveLength(1);

				handlers.handleMessage({
					type: 'rate_limit', rate_limit_type: 'five_hour', status: 'rejected',
					utilization: null, resets_at: '1900000000', instance_id: 'inst-a',
				});
				expect(apply).toHaveBeenCalledOnce();
				expect(apply.mock.calls[0][0]).toMatchObject({
					rate_limit_type: 'five_hour', status: 'rejected', instance_id: 'inst-a',
				});
			} finally {
				apply.mockRestore();
				warn.mockRestore();
			}
		});
	});

	describe('usage_snapshot frames', () => {
		it('keep the reading merged across devices on one Claude account', () => {
			rateLimit.__resetForTests();
			const weekly = (utilization: number, observed_at: number) => ({
				type: 'seven_day', utilization, resets_at: null, observed_at,
			});
			try {
				handlers.handleMessage({
					type: 'usage_snapshot', windows: [weekly(79, 1000)], fetched_at: 1, available: true,
					snapshots: [
						{ instance_id: 'here', available: true, account_key: 'acct', windows: [weekly(79, 1000)] },
						{ instance_id: 'peer', available: true, account_key: 'acct', windows: [weekly(76, 2000)] },
					],
					accounts: [{
						account_key: 'acct', instance_ids: ['here', 'peer'], available: true,
						windows: [{ ...weekly(76, 2000), instance_id: 'peer' }],
					}],
					self_instance_id: 'here',
				});
				expect(resolveBucket(rateLimit.current, null)?.windows.seven_day.utilization).toBe(76);
			} finally {
				rateLimit.__resetForTests();
			}
		});

		it('keep self_networked, including false, after a REST snapshot set it', () => {
			rateLimit.__resetForTests();
			const frame = (extra: Record<string, unknown>) => ({
				type: 'usage_snapshot', windows: [], fetched_at: null, available: true,
				snapshots: [{ instance_id: 'install-here', available: false, windows: [] }],
				self_instance_id: 'install-here', self_device_id: 'install-here', ...extra,
			});
			try {
				rateLimit.applySnapshot({ ...frame({ self_networked: false }), providers: [] });
				expect(rateLimit.current.selfNetworked).toBe(false);
				handlers.handleMessage(frame({ self_networked: false }));
				expect(rateLimit.current.selfNetworked).toBe(false);
				// A frame without the flag keeps the last known value.
				handlers.handleMessage(frame({}));
				expect(rateLimit.current.selfNetworked).toBe(false);
				handlers.handleMessage(frame({ self_networked: true }));
				expect(rateLimit.current.selfNetworked).toBe(true);
			} finally {
				rateLimit.__resetForTests();
			}
		});
	});

	describe('message dispatch', () => {
		it('should handle ping messages by sending pong', () => {
			handlers.handleMessage({ type: 'ping' });
			expect(deps.wsSend).toHaveBeenCalledWith({ type: 'pong' });
		});

		it('unwraps a stream_frame envelope and routes the inner event (tool_use)', () => {
			// The per-session sync fan-out (session_runtime.py::_default_broadcast)
			// wraps a normal legacy WS frame under `data` and tags it
			// `event_type: 'stream_frame'`. Pre-fix, the dispatcher's `if (eventType)`
			// branch matched none of its cases and `return`ed, silently dropping the
			// frame — a device watching the session via stream_frame never saw the
			// tool_use tick (or permission_request, done, etc.) that this test guards.
			const state = mockState();
			state.sessionId = 'session-1';
			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				event_type: 'stream_frame',
				session_id: 'session-1',
				data: {
					type: 'tool_use',
					session_id: 'session-1',
					id: 'tool-wrapped',
					name: 'Read',
				},
			});

			expect(deps.internal.pendingTools.has('tool-wrapped')).toBe(true);
		});

		it('should handle unknown message types without throwing', () => {
			expect(() => {
				handlers.handleMessage({ type: 'totally_unknown_type' });
			}).not.toThrow();
		});

		it('user_branch_changed refreshes status, diff stats, and PR state', () => {
			deps = createMockDeps({
				gitGetProjectId: vi.fn(() => 'project-1'),
				gitGetLoading: vi.fn(() => false),
				gitRefreshStatus: vi.fn(),
				gitRefreshDiffStats: vi.fn(),
				gitRefreshPrState: vi.fn(),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'user_branch_changed', project_id: 'project-1' });

			expect(deps.gitRefreshStatus).toHaveBeenCalled();
			expect(deps.gitRefreshDiffStats).toHaveBeenCalled();
			expect(deps.gitRefreshPrState).toHaveBeenCalled();
		});

		it('user_branch_changed skips a different project entirely', () => {
			deps = createMockDeps({
				gitGetProjectId: vi.fn(() => 'other-project'),
				gitRefreshStatus: vi.fn(),
				gitRefreshDiffStats: vi.fn(),
				gitRefreshPrState: vi.fn(),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'user_branch_changed', project_id: 'project-1' });

			expect(deps.gitRefreshStatus).not.toHaveBeenCalled();
			expect(deps.gitRefreshPrState).not.toHaveBeenCalled();
		});
	});

	describe('notification handler (unified funnel)', () => {
		// `notify.ingest` / `startFixChat` are module-level mocks; clear their call
		// history per-test so each can assert on `mock.calls[0]`.
		beforeEach(() => {
			(notify.ingest as ReturnType<typeof vi.fn>).mockClear();
			(startFixChat as ReturnType<typeof vi.fn>).mockClear();
			(openSupportReport as ReturnType<typeof vi.fn>).mockClear();
			(canFixWithAi as ReturnType<typeof vi.fn>).mockReturnValue(false);
		});

		it('strips the wire action descriptor before ingesting', () => {
			handlers.handleMessage({
				type: 'notification',
				notification: {
					id: 'srv-2',
					severity: 'error',
					category: 'api_error',
					message: 'API error: HTTP 500',
					action: { kind: 'fix_with_ai', payload: { status_code: 500 } },
				},
			});

			const [payload] = (notify.ingest as ReturnType<typeof vi.fn>).mock.calls[0];
			// The server `{kind, payload}` descriptor can't render as a button, so it
			// must not be forwarded as part of the ingested payload.
			expect(payload.action).toBeUndefined();
		});

		it('offers only "Send report to support" for api_error when Fix with AI is off', () => {
			handlers.handleMessage({
				type: 'notification',
				notification: {
					id: 'srv-3a',
					severity: 'error',
					category: 'api_error',
					message: 'API error: HTTP 500',
					session_id: 'session-9',
					action: { kind: 'fix_with_ai', payload: { status_code: 500, session_id: 'session-9' } },
				},
			});

			const [payload, action, secondary] = (notify.ingest as ReturnType<typeof vi.fn>).mock.calls[0];
			expect(payload.duration_ms).toBe(10000);
			expect(action.label).toBe('Send report to support');
			expect(secondary).toBeUndefined();
			action.onClick();
			expect(openSupportReport).toHaveBeenCalledWith({
				error: { source: 'ws', message: 'API error: HTTP 500', status_code: 500 },
			});
			expect(startFixChat).not.toHaveBeenCalled();
		});

		it('adds Fix with AI as a second action on a source checkout and wires startFixChat', () => {
			(canFixWithAi as ReturnType<typeof vi.fn>).mockReturnValue(true);
			handlers.handleMessage({
				type: 'notification',
				notification: {
					id: 'srv-3',
					severity: 'error',
					category: 'api_error',
					message: 'API error: HTTP 500',
					session_id: 'session-9',
					action: { kind: 'fix_with_ai', payload: { status_code: 500, session_id: 'session-9' } },
				},
			});

			const [payload, report, action] = (notify.ingest as ReturnType<typeof vi.fn>).mock.calls[0];
			expect(payload.duration_ms).toBe(10000);
			expect(report.label).toBe('Send report to support');
			expect(action).toBeTruthy();
			expect(action.label).toBe('Fix with AI');

			action.onClick();
			expect(startFixChat).toHaveBeenCalledTimes(1);
			expect((startFixChat as ReturnType<typeof vi.fn>).mock.calls[0][0]).toMatchObject({
				status_code: 500,
				session_id: 'session-9',
			});
		});

		it('treats a 429 api_error as a transient warning with no Fix-with-AI action', () => {
			handlers.handleMessage({
				type: 'notification',
				notification: {
					id: 'srv-4',
					severity: 'warning',
					category: 'api_error',
					message: 'Rate limited — slow down or wait for the next window.',
				},
			});

			const [payload, action] = (notify.ingest as ReturnType<typeof vi.fn>).mock.calls[0];
			expect(payload.duration_ms).toBe(5000);
			expect(action).toBeUndefined();
		});
	});

	describe('authoritative user-wide streaming state', () => {
		it.each(['done', 'stopped', 'interrupted', 'error'])(
			'keeps a successor run busy after a delayed %s frame', (type) => {
				// Use the real handlers to produce the map, not pre-seeded state.
				let streaming = new Map();
				deps = createMockDeps({
					streamingSessions: {
						update: (fn) => { streaming = fn(streaming); },
						set: (value) => { streaming = value; },
					},
				});
				handlers = createMessageHandlers(deps);
				const busy = (session_id: string, is_streaming: boolean) =>
					handlers.handleMessage({ type: 'user_streaming_changed', session_id, is_streaming });
				busy('session-1', true);
				busy('other-session', true);
				busy('session-1', false); // previous run releases
				busy('session-1', true); // next run claims before the old WS frame arrives
				handlers.handleMessage({ type, session_id: 'session-1', message: 'old turn failed' });
				expect([...streaming.keys()].sort()).toEqual(['other-session', 'session-1']);
				busy('session-1', false);
				expect([...streaming.keys()]).toEqual(['other-session']);
				// Reconnect snapshots remain authoritative, including empty snapshots.
				handlers.handleMessage({ type: 'user_streaming_sessions', sessions: [] });
				expect(streaming.size).toBe(0);
			},
		);

		it('names the session each live change is about, so a slower list cannot undo it (#1527)', () => {
			handlers.handleMessage({ type: 'user_streaming_changed', session_id: 'session-2', is_streaming: false });
			handlers.handleMessage({ type: 'user_session_deleted', session_id: 'session-3' });
			const ids = (deps.streamingSessions.update as ReturnType<typeof vi.fn>).mock.calls.map((c) => c[1]);
			expect(ids).toEqual(['session-2', 'session-3']);
		});
	});

	describe('done handler', () => {
		it('stays silent while parked and notifies when the resumed turn completes', () => {
			const state = mockState();
			state.sessionId = 'session-1';
			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'done', session_id: 'session-1', outcome: 'parked' });
			expect(deps.onNotifySessionComplete).not.toHaveBeenCalled();
			expect(deps.onPersistSession).toHaveBeenCalledOnce();
			expect(deps.clearStopTimeout).toHaveBeenCalledOnce();

			handlers.handleMessage({ type: 'done', session_id: 'session-1', outcome: 'completed' });
			expect(deps.onNotifySessionComplete).toHaveBeenCalledOnce();
		});

		it.each([['open', 'session-1', 1], ['not open', 'session-2', 0]])("reloads the API users' chats for one the sidebar lacks: %s", async (_, id, reloads) => {
			vi.useFakeTimers();
			try {
				const state = { ...mockState(), sessionId: 'session-1' } as ActiveSessionState;
				deps = createMockDeps({ getState: vi.fn(() => state), mergeSessionPatch: vi.fn(() => false) });
				createMessageHandlers(deps).handleMessage({ type: 'done', session_id: id });
				await vi.advanceTimersByTimeAsync(SESSION_LIST_RELOAD_DEBOUNCE_MS + 10);
				expect(deps.appLoadSessions).toHaveBeenCalledOnce();
				expect(deps.appLoadApiUserSessions).toHaveBeenCalledTimes(reloads);
			} finally {
				vi.useRealTimers();
			}
		});

		it('should call onNotifySessionComplete with metadata', () => {
			const state = mockState();
			state.isStreaming = true;
			state.sessionId = 'session-1';

			deps = createMockDeps({
				getState: vi.fn(() => state),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'done',
				session_id: 'session-1',
				metadata: {
					total_cost_usd: 0.01,
					tokens_in: 100,
					tokens_out: 50,
					model: 'claude-sonnet-4-20250514',
				},
			});

			expect(deps.onNotifySessionComplete).toHaveBeenCalledWith(
				expect.objectContaining({
					sessionId: 'session-1',
					totalCostUsd: 0.01,
				})
			);
		});

		it.each(['done', 'stopped'])('leaves the finished session waiting on what the server says it waits on (%s)', (type) => {
			// A posted question and a worker's approval, which its parent holds,
			// both outlive the turn: the server's count clears them, not this.
			const state = mockState();
			state.sessionId = 'session-active';
			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type, session_id: 'session-bg' });

			expect(deps.backgroundPermissions.update).not.toHaveBeenCalled();
		});
	});

	describe('stopped handler', () => {
		it('does NOT clobber the active session when a BACKGROUND session stops', () => {
			// Bug 3: pre-fix, handleStoppedOrInterrupted ignored data.session_id and
			// always mutated the ACTIVE session — so a stopped/interrupted event for
			// any OTHER session wiped the active session's pendingTools. Route by the
			// event's session_id (mirror handleDone) so the active session's
			// active-only block is skipped for a background stop.
			const state = mockState();
			state.sessionId = 'session-active';
			deps = createMockDeps({ getState: vi.fn(() => state) });
			deps.internal.pendingTools.add('tool-keep');
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'stopped', session_id: 'session-bg' });

			// The active session is untouched: pending tools preserved, no stop-timeout
			// clear (the whole active-only block is skipped).
			expect(deps.internal.pendingTools.has('tool-keep')).toBe(true);
			expect(deps.clearStopTimeout).not.toHaveBeenCalled();
		});

		it('clears the active session pendingTools on its OWN stopped event', () => {
			const state = mockState();
			state.sessionId = 'session-1';
			deps = createMockDeps({ getState: vi.fn(() => state) });
			deps.internal.pendingTools.add('tool-x');
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'stopped', session_id: 'session-1' });

			expect(deps.internal.pendingTools.has('tool-x')).toBe(false);
			expect(deps.clearStopTimeout).toHaveBeenCalled();
		});

		it('treats a stopped event with no session_id as the active session', () => {
			// Backward-compat: events that omit session_id still apply to the session
			// in view (matches handleDone's `!sessionId` fallback).
			const state = mockState();
			state.sessionId = 'session-1';
			deps = createMockDeps({ getState: vi.fn(() => state) });
			deps.internal.pendingTools.add('tool-y');
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'stopped' });

			expect(deps.internal.pendingTools.has('tool-y')).toBe(false);
			expect(deps.clearStopTimeout).toHaveBeenCalled();
		});
	});

	// #1109: a Stop for a turn that had already ended reached nothing.
	describe('stop_result handler', () => {
		function waitingOn(stopRequestedTurnId: string | null, stopTimedOutTurnId: string | null = null) {
			let state = { ...mockState(), sessionId: 'session-1', stopRequestedTurnId, stopTimedOutTurnId, error: null };
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { state = fn(state); }),
			});
			handlers = createMessageHandlers(deps);
			return () => state;
		}
		const missed = { type: 'stop_result', session_id: 'session-1', turn_id: 'turn-1', stopped: false,
			message: 'Nothing was stopped: that reply had already finished.' };

		it('ends the Stop it answers, for no turn, and says why', () => {
			const read = waitingOn('turn-1', 'turn-1');
			handlers.handleMessage(missed);
			expect(deps.clearStopTimeout).toHaveBeenCalled();
			expect(read().stopRequestedTurnId).toBeNull();
			expect(read().stopTimedOutTurnId).toBeNull();
			expect(read().error).toBe(missed.message);
		});

		it.each([
			['a newer Stop', { stopRequested: 'turn-2' }, {}],
			['another session', { stopRequested: 'turn-1' }, { session_id: 'session-2' }],
			['a Stop that stopped something', { stopRequested: 'turn-1' }, { stopped: true }],
		])('leaves %s alone', (_label, { stopRequested }, frame) => {
			const read = waitingOn(stopRequested);
			handlers.handleMessage({ ...missed, ...frame });
			expect(deps.clearStopTimeout).not.toHaveBeenCalled();
			expect(read().stopRequestedTurnId).toBe(stopRequested);
			expect(read().error).toBeNull();
		});
	});

	describe('queued_message_removal handler (outcome of x on a pending message)', () => {
		beforeEach(() => {
			(notify.warning as ReturnType<typeof vi.fn>).mockClear();
		});

		function activeOn(sessionId: string) {
			const state = mockState();
			state.sessionId = sessionId;
			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);
		}

		it('tells the user a message the agent already read was not taken back', () => {
			activeOn('session-1');

			handlers.handleMessage({
				type: 'queued_message_removal',
				session_id: 'session-1',
				message_id: 'turn-1',
				outcome: 'already_delivered',
			});

			expect(notify.warning).toHaveBeenCalledTimes(1);
			const [message, opts] = (notify.warning as ReturnType<typeof vi.fn>).mock.calls[0];
			expect(message).toMatch(/already sent/i);
			expect(opts).toMatchObject({ session_id: 'session-1' });
			expect(deps.update).toHaveBeenCalledTimes(1);
		});

		it('stays quiet when the cancel took effect', () => {
			activeOn('session-1');

			handlers.handleMessage({
				type: 'queued_message_removal',
				session_id: 'session-1',
				message_id: 'turn-1',
				outcome: 'cancelled',
			});

			expect(notify.warning).not.toHaveBeenCalled();
		});
	});

	it.each([[true, 0], [false, 1], [undefined, 1]])('tells whether a new chat kept its Away, also once another chat is open (%s)', (stored, notices) => {
		vi.mocked(notify.banner).mockClear();
		const d = createMockDeps();
		pendingQueue.trackSend(null, { id: 'user-1', clientMessageId: 'client-away', content: 'work alone', queuedAt: Date.now() }, undefined,
			{ requestId: 'req-away', away: true, worker: null });
		const created = { type: 'session_created', session_id: `away-${stored}`, request_id: 'req-away', ...(stored === undefined ? {} : { away_mode: stored }) };
		createMessageHandlers(d).handleMessage(created);
		createMessageHandlers(d).handleMessage(created);
		expect(notify.banner).toHaveBeenCalledTimes(notices);
		expect(awayMode.isChatAway(`away-${stored}`)).toBe(!!stored);
		vi.mocked(notify.banner).mockClear();
	});

	describe('deferred Stop delivery (stopRequestedBeforeSession)', () => {
		// A new session has no id when the user clicks Stop, so stopGeneration
		// records the intent on internal.stopRequestedBeforeSession. The
		// session_created / start handlers must flush it once the backend mints
		// the id, then clear the flag so it never double-fires.
		// The deferred stop flushes only when the frame is ACTUALLY adopted, which
		// now requires the echoed adoption token to match (see the hijack fix). The
		// realistic flow always has a pendingRequestId set by sendMessage and the
		// backend echoes it, so the fixture carries a matching token.
		const TOKEN = 'req-defer-abc';
		function newSessionDeps() {
			const state = mockState();
			state.sessionId = null; // brand-new session, no id yet
			const d = createMockDeps({ getState: vi.fn(() => state) });
			d.internal.awaitingNewSession = true;
			d.internal.pendingRequestId = TOKEN;
			d.internal.stopRequestedBeforeSession = true;
			return d;
		}

		function stopSends(d: MessageHandlerDeps) {
			return (d.wsSend as ReturnType<typeof vi.fn>).mock.calls.filter(
				([m]) => (m as any)?.type === 'stop',
			);
		}

		it('session_created flushes a deferred stop and clears the flag', () => {
			deps = newSessionDeps();
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'session_created', session_id: 'sess-new', request_id: TOKEN });

			const sends = stopSends(deps);
			expect(sends).toHaveLength(1);
			expect((sends[0][0] as any).session_id).toBe('sess-new');
			expect(deps.internal.stopRequestedBeforeSession).toBe(false);
		});

		it('does not send a stop when none was deferred', () => {
			const state = mockState();
			state.sessionId = null;
			deps = createMockDeps({ getState: vi.fn(() => state) });
			deps.internal.awaitingNewSession = true;
			deps.internal.pendingRequestId = TOKEN;
			// stopRequestedBeforeSession stays false
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'session_created', session_id: 'sess-new', request_id: TOKEN });

			expect(stopSends(deps)).toHaveLength(0);
		});
	});

	describe('new-session adoption authentication (hijack fix)', () => {
		// PRIMARY BUG: while a brand-new chat is awaiting its minted session
		// (sessionId=null, awaitingNewSession=true), the OLD adoption predicate
		// accepted ANY session_created / start frame. The device WS is shared, so a
		// FOREIGN session's server-initiated turn (unpark follow-up / queue drain)
		// unparking during that window got adopted: its sessionId, polls, messages
		// and running tasks flashed on the new chat's page. The fix authenticates
		// adoption with a client-generated request_id echoed by the backend in both
		// frames — a frame without the matching token can no longer be adopted.

		function awaitingState() {
			const state = mockState();
			state.sessionId = null; // brand-new chat, no id yet
			state.activeTasks = []; // clean board
			return state;
		}

		it('does NOT adopt a foreign start frame that lacks the matching request_id', () => {
			const state = awaitingState();
			deps = createMockDeps({ getState: vi.fn(() => state) });
			deps.internal.awaitingNewSession = true;
			deps.internal.pendingRequestId = 'req-mine-123';
			handlers = createMessageHandlers(deps);

			// A foreign session's server-initiated start — NO request_id (deferred /
			// unpark turns never carry one).
			handlers.handleMessage({ type: 'start', session_id: 'other-session', message_id: 'm-foreign' });

			// Must NOT be adopted: state untouched, feed not started, still awaiting.
			expect(deps.update).not.toHaveBeenCalled();
			expect(feedController.start).not.toHaveBeenCalled();
			expect(feedController.noteTurnStart).not.toHaveBeenCalled();
			expect(deps.internal.awaitingNewSession).toBe(true);
			expect(deps.internal.pendingRequestId).toBe('req-mine-123');
		});

		it('does NOT adopt a frame whose request_id mismatches ours', () => {
			const state = awaitingState();
			deps = createMockDeps({ getState: vi.fn(() => state) });
			deps.internal.awaitingNewSession = true;
			deps.internal.pendingRequestId = 'req-mine-123';
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'start', session_id: 'other-session', request_id: 'req-someone-else' });

			expect(deps.update).not.toHaveBeenCalled();
			expect(feedController.start).not.toHaveBeenCalled();
			expect(deps.internal.awaitingNewSession).toBe(true);
		});

		it('adopts a start with the matching request_id, resets activeTasks, and starts the feed', () => {
			const state = awaitingState();
			state.activeTasks = [
				{ id: 'inherited', subject: 'stale', status: 'running', kind: 'shell', summary: null, startedAt: '', updatedAt: '' },
			] as ActiveSessionState['activeTasks'];
			let applied: ActiveSessionState | undefined;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { applied = fn(state); return applied; }),
			});
			deps.internal.awaitingNewSession = true;
			deps.internal.pendingRequestId = 'req-mine-123';
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'start',
				session_id: 'my-session',
				message_id: 'm1',
				request_id: 'req-mine-123',
			});

			expect(applied?.sessionId).toBe('my-session');
			expect(applied?.activeTasks).toEqual([]);
			expect(feedController.start).toHaveBeenCalledWith('my-session');
			expect(deps.internal.awaitingNewSession).toBe(false);
			expect(deps.internal.pendingRequestId).toBeNull();
		});

		it('still adopts a start for the ALREADY-open session without a request_id (existing-session turn)', () => {
			// An existing-session query (e.g. interrupt_for_query follow-up) routes by
			// the known sessionId and needs no token. Its start must still be accepted
			// and must NOT wipe the live task strip (sessionId unchanged).
			const state = mockState();
			state.sessionId = 'session-1';
			state.activeTasks = [
				{ id: 'live', subject: 'running work', status: 'running', kind: 'agent', summary: null, startedAt: '', updatedAt: '' },
			] as ActiveSessionState['activeTasks'];
			let applied: ActiveSessionState | undefined;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { applied = fn(state); return applied; }),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'start', session_id: 'session-1', message_id: 'm2' });

			expect(applied?.sessionId).toBe('session-1');
			// sessionId did NOT change → activeTasks preserved (reset is adoption-only).
			expect(applied?.activeTasks).toHaveLength(1);
			expect(feedController.start).toHaveBeenCalledWith('session-1');
			// A turn the worker announced is live: retiring sends never hides it (round 6 S3).
			expect(feedController.noteTurnStart).toHaveBeenCalledWith('session-1');
		});
	});

	describe('error handler', () => {
		it('resets streaming on its OWN error', () => {
			const state = mockState();
			state.sessionId = 'session-1';
			let applied: ActiveSessionState | undefined;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { applied = fn(state); return applied; }),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'error',
				session_id: 'session-1',
				message: 'boom',
			});

			// Active error: banner shown + isStreaming reset so the user can send again.
			expect(applied?.error).toBe('boom');
			expect(applied?.isStreaming).toBe(false);
		});

		it('offers a local fork when the owning worker is unreachable', () => {
			// The backend stamps `offer_fork: true` on the error frame when the
			// session's owner cannot be reached; the chat renders a "Fork here"
			// action from `forkOfferSessionId`. A plain error must NOT offer it.
			const state = mockState();
			state.sessionId = 'session-1';
			let applied: ActiveSessionState | undefined;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { applied = fn(state); return applied; }),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'error', session_id: 'session-1', message: 'owner offline', offer_fork: true });
			expect(applied?.error).toBe('owner offline');
			expect(applied?.forkOfferSessionId).toBe('session-1');

			handlers.handleMessage({ type: 'error', session_id: 'session-1', message: 'plain failure' });
			expect(applied?.forkOfferSessionId).toBeNull();
		});

		it('hands the banner to the feed with the frame\'s turn id; raises none for a turn the log has moved past', () => {
			const state = { ...mockState(), isStreaming: false, optimisticStreaming: false };
			let applied: ActiveSessionState | undefined;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { applied = fn(state); return applied; }),
			});
			handlers = createMessageHandlers(deps);
			const raise = feedController.raiseTurnError as ReturnType<typeof vi.fn>;
			raise.mockClear();
			handlers.handleMessage({ type: 'error', session_id: 'session-1', message: 'boom', turn_id: 't1' });
			expect(raise).toHaveBeenLastCalledWith('session-1', 'boom', 't1');
			expect(applied?.error).toBe('boom');

			// A frame from an older worker names no turn.
			handlers.handleMessage({ type: 'error', session_id: 'session-1', message: 'boom' });
			expect(raise).toHaveBeenLastCalledWith('session-1', 'boom', null);

			// Its failure is already behind the log: the late frame is stale.
			applied = undefined;
			raise.mockReturnValueOnce('outlived');
			handlers.handleMessage({ type: 'error', session_id: 'session-1', message: 'boom', turn_id: 't1' });
			expect(applied).toBeUndefined();
		});

		it.each([
			['the turn it timed out on', 'turn-1', 'turn-1'],
			['a later turn', 'turn-2', null],
		])('on a refused Stop during %s, keeps only that turn\'s recovery', (_name, liveTurnId, kept) => {
			const state = mockState();
			state.sessionId = 'session-1';
			state.liveTurnId = liveTurnId;
			state.stopRequestedTurnId = liveTurnId;
			state.stopTimedOutTurnId = 'turn-1';
			let applied: ActiveSessionState | undefined;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { applied = fn(state); return applied; }),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'error', session_id: 'session-1', message: 'owner offline' });
			expect(applied?.stopRequestedTurnId).toBeNull();
			expect(applied?.stopTimedOutTurnId).toBe(kept);
		});
	});

	describe('the live thinking estimate belongs to one chat (#1271)', () => {
		const estimate = (sessionId: string) => ({ sessionId, tokens: 1200, at: 1 });
		function withEstimate(active: string, owner: string) {
			const state = { ...mockState(), sessionId: active, liveThinking: estimate(owner) } as ActiveSessionState;
			deps = createMockDeps({ getState: vi.fn(() => state), update: vi.fn((fn) => Object.assign(state, fn(state))) });
			handlers = createMessageHandlers(deps);
			return state;
		}
		const ending: [string, Record<string, unknown>][] = [
			['done', { type: 'done', metadata: {} }],
			['stopped', { type: 'stopped' }],
			['interrupted', { type: 'interrupted' }],
			['start', { type: 'start' }],
			['tool_use', { type: 'tool_use', id: 'tool-1', name: 'Read' }],
			['error', { type: 'error', message: 'boom' }],
		];

		it.each(ending)('%s of the open chat clears its estimate', (_name, frame) => {
			const state = withEstimate('session-a', 'session-a');
			handlers.handleMessage({ ...frame, session_id: 'session-a' });
			expect(state.liveThinking).toBeNull();
		});

		it.each(ending)('%s of another chat leaves the open chat\'s estimate alone', (_name, frame) => {
			const state = withEstimate('session-a', 'session-a');
			handlers.handleMessage({ ...frame, session_id: 'session-b' });
			expect(state.liveThinking).toEqual(estimate('session-a'));
		});

		it('a chat finishing in the background drops its own left-behind estimate', () => {
			const state = withEstimate('session-b', 'session-a');
			handlers.handleMessage({ type: 'done', session_id: 'session-a', metadata: {} });
			expect(state.liveThinking).toBeNull();
		});

		it('takes an estimate only from the open chat', () => {
			const state = withEstimate('session-a', 'session-a');
			handlers.handleMessage({ type: 'thinking_progress', session_id: 'session-b', estimated_tokens: 9000 });
			expect(state.liveThinking).toEqual(estimate('session-a'));
			handlers.handleMessage({ type: 'thinking_progress', session_id: 'session-a', estimated_tokens: 9000 });
			expect(state.liveThinking).toMatchObject({ sessionId: 'session-a', tokens: 9000 });
		});
	});

	describe('permission handling', () => {
		it('should add permission request to pending list', () => {
			const state = mockState();
			state.sessionId = 'session-1';
			state.pendingPermissions = [];

			let updatedPermissions: unknown[] = [];
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => {
					const result = fn(state);
					if (result.pendingPermissions) {
						updatedPermissions = result.pendingPermissions as unknown[];
					}
				}),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'permission_request',
				session_id: 'session-1',
				request_id: 'perm-1',
				tool_name: 'Bash',
				tool_input: { command: 'ls' },
			});

			expect(deps.update).toHaveBeenCalled();
			expect(updatedPermissions.length).toBe(1);
		});

		it('should keep permission requests for inactive sessions out of the active modal', () => {
			const state = mockState();
			state.sessionId = 'session-2';
			state.pendingPermissions = [];

			deps = createMockDeps({
				getState: vi.fn(() => state),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'permission_request',
				session_id: 'session-1',
				request_id: 'perm-1',
				tool_name: 'Bash',
				tool_input: { command: 'ls' },
			});

			expect(deps.update).not.toHaveBeenCalled();
			expect(deps.backgroundPermissions.update).toHaveBeenCalled();
		});

		it('ignores the duplicate that arrives on the user-wide fan-out leg', () => {
			// The server now delivers every prompt twice by design: once on the
			// origin socket and once on the user-wide device fan-out (both legs are
			// best-effort, so neither can be dropped). The echo must not double the
			// modal queue or fire a second "waiting for response" notification.
			const state = mockState();
			state.sessionId = 'session-1';
			state.pendingPermissions = [];

			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => {
					const result = fn(state);
					state.pendingPermissions = result.pendingPermissions ?? state.pendingPermissions;
				}),
			});
			handlers = createMessageHandlers(deps);

			const frame = {
				type: 'permission_request',
				session_id: 'session-1',
				request_id: 'perm-dup',
				tool_name: 'Bash',
				tool_input: { command: 'ls' },
			};
			handlers.handleMessage({ ...frame });
			handlers.handleMessage({ ...frame });

			expect(state.pendingPermissions.length).toBe(1);
			expect(deps.update).toHaveBeenCalledTimes(1);
			expect(deps.onNotifyWaitingForResponse).toHaveBeenCalledTimes(1);
		});

		it('still queues a genuinely different request for the same session', () => {
			const state = mockState();
			state.sessionId = 'session-1';
			state.pendingPermissions = [];

			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => {
					const result = fn(state);
					state.pendingPermissions = result.pendingPermissions ?? state.pendingPermissions;
				}),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'permission_request', session_id: 'session-1',
				request_id: 'perm-a', tool_name: 'Bash', tool_input: { command: 'ls' },
			});
			handlers.handleMessage({
				type: 'permission_request', session_id: 'session-1',
				request_id: 'perm-b', tool_name: 'Write', tool_input: { file_path: '/tmp/x' },
			});

			expect(state.pendingPermissions.map(p => p.request_id)).toEqual(['perm-a', 'perm-b']);
		});
	});

	describe('pending_permissions handler (reconnect replay)', () => {
		// On WS reconnect, active-session re-requests get_pending_permissions so a
		// permission modal that was emitted while disconnected pops up without a
		// session switch. The server replies with `pending_permissions`. This must
		// REPLACE the active queue (idempotent) so re-requesting never double-shows
		// an already-visible modal.
		it('replaces the active permission queue with the server set', () => {
			const state = mockState();
			state.sessionId = 'session-1';
			state.pendingPermissions = [
				{
					session_id: 'session-1',
					request_id: 'perm-1',
					tool_name: 'Bash',
					tool_input: { command: 'ls' },
				} as never,
			];

			let updated: unknown[] | undefined;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => {
					const result = fn(state);
					updated = result.pendingPermissions as unknown[];
				}),
			});
			handlers = createMessageHandlers(deps);

			// Re-broadcast of the SAME request_id (as happens on reconnect replay).
			handlers.handleMessage({
				type: 'pending_permissions',
				session_id: 'session-1',
				requests: [
					{ request_id: 'perm-1', tool_name: 'Bash', tool_input: { command: 'ls' } },
				],
			});

			// Replaced (length 1), not appended (would be 2 → duplicate modal).
			expect(updated?.length).toBe(1);
		});

		it('leaves the open permission modal untouched on a stale reply (cluster relay failed)', () => {
			// Cross-install bug: on every reconnect/session-switch the client resyncs
			// via get_pending_permissions. If the relay to the owning install fails, the
			// backend replies `stale: true` with a non-authoritative (empty) list.
			// Replacing pendingPermissions with it would wipe a locally-open permission
			// modal. The handler must skip the replace.
			const state = mockState();
			state.sessionId = 'session-1';
			state.pendingPermissions = [
				{
					session_id: 'session-1',
					request_id: 'perm-open',
					tool_name: 'Bash',
					tool_input: { command: 'rm -rf /' },
				} as never,
			];

			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'pending_permissions',
				session_id: 'session-1',
				pending: [], // non-authoritative fallback
				deferred: [],
				stale: true,
			});

			// No state write at all — the modal survives.
			expect(deps.update).not.toHaveBeenCalled();
		});

		it('an authoritative empty reply (no marker) STILL clears the permission modal', () => {
			// The deliberate stale-modal-clearing path: a SUCCESSFUL relay with zero
			// items omits the marker and must replace (empty out) pendingPermissions.
			const state = mockState();
			state.sessionId = 'session-1';
			state.pendingPermissions = [
				{
					session_id: 'session-1',
					request_id: 'perm-open',
					tool_name: 'Bash',
					tool_input: { command: 'rm -rf /' },
				} as never,
			];

			let updatedPerms: unknown[] | undefined;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => {
					const result = fn(state);
					updatedPerms = result.pendingPermissions as unknown[];
				}),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'pending_permissions',
				session_id: 'session-1',
				pending: [], // authoritative empty — no `stale` marker
				deferred: [],
			});

			expect(updatedPerms?.length).toBe(0);
		});
	});

	describe('pending_questions handler (reconnect replay)', () => {
		it('leaves the open modal untouched on a stale reply (cluster relay failed)', () => {
			// Cross-install bug: on every reconnect/session-switch the client resyncs
			// via get_pending_questions. If the relay to the owning install fails, the
			// backend replies `stale: true` with a non-authoritative (empty) list.
			// Replacing pendingQuestions with it would wipe a locally-open question
			// modal and its in-progress answer. The handler must skip the replace.
			const state = mockState();
			state.sessionId = 'session-1';
			state.pendingQuestions = [
				{
					session_id: 'session-1',
					request_id: 'q-open',
					tool_use_id: 'tool-1',
					questions: [],
				} as never,
			];

			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'pending_questions',
				session_id: 'session-1',
				questions: [], // non-authoritative fallback
				stale: true,
			});

			// No state write at all — the modal (and its in-progress answer) survives.
			expect(deps.update).not.toHaveBeenCalled();
		});
	});

	describe('user_question_response_ack handler (relay success/failure)', () => {
		beforeEach(() => {
			(notify.error as ReturnType<typeof vi.fn>).mockClear();
		});

		function stateWithOpenQuestion() {
			const state = mockState();
			state.sessionId = 'session-1';
			state.pendingQuestions = [
				{ session_id: 'session-1', request_id: 'q-1', tool_use_id: 'tool-1', questions: [] } as never,
			];
			return state;
		}

		it('removes the question on a successful ack', () => {
			const state = stateWithOpenQuestion();
			let updated: unknown[] | undefined;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { updated = fn(state).pendingQuestions as unknown[]; }),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'user_question_response_ack',
				session_id: 'session-1',
				request_id: 'q-1',
				success: true,
			});

			expect(updated).toEqual([]);
			expect(notify.error).not.toHaveBeenCalled();
		});

		it('drops the sent mark even when the ack is for another chat (#891)', () => {
			const state = stateWithOpenQuestion();
			deps = createMockDeps({ getState: vi.fn(() => ({ ...state, sessionId: 'session-2' })) });
			handlers = createMessageHandlers(deps);

			markQuestionSent('q-1');
			handlers.handleMessage({
				type: 'user_question_response_ack',
				session_id: 'session-1',
				request_id: 'q-1',
				success: false,
				reason: 'relay_offline',
			});

			expect(get(sentQuestions).has('q-1')).toBe(false);
			expect(deps.update).not.toHaveBeenCalled();
		});

		it('keeps the question AND toasts an error on a retryable relay failure (reason: relay_offline)', () => {
			// Cross-install bug: a failed answer relay (owner install offline) was acked
			// with success:false, but the handler removed the question anyway — dismissing
			// the modal as if answered while the owning waiter kept blocking (answer lost).
			// The fix keeps the modal up (removal is ONLY here) and surfaces the failure so
			// the user can retry.
			const state = stateWithOpenQuestion();
			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);

			markQuestionSent('q-1');
			handlers.handleMessage({
				type: 'user_question_response_ack',
				session_id: 'session-1',
				request_id: 'q-1',
				success: false,
				reason: 'relay_offline',
			});

			// Modal preserved: NO removal write happened.
			expect(deps.update).not.toHaveBeenCalled();
			// The tray, closed on the tap (#891), comes back.
			expect(get(sentQuestions).has('q-1')).toBe(false);
			// User is told the delivery failed.
			expect(notify.error).toHaveBeenCalledTimes(1);
			expect((notify.error as ReturnType<typeof vi.fn>).mock.calls[0][0]).toMatch(/deliver your answer/i);
		});

		it('dismisses the question on a not_pending failure (owner has no such question)', () => {
			// Regression: an ack with success:false but reason:'not_pending' means the
			// owner authoritatively has no pending question (already answered elsewhere
			// or timed out). Keeping the modal would strand the user on a question
			// nothing is waiting for — it must be removed, without a relay-error toast.
			const state = stateWithOpenQuestion();
			let updated: unknown[] | undefined;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { updated = fn(state).pendingQuestions as unknown[]; }),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'user_question_response_ack',
				session_id: 'session-1',
				request_id: 'q-1',
				success: false,
				reason: 'not_pending',
			});

			expect(updated).toEqual([]);
			expect(notify.error).not.toHaveBeenCalled();
		});

		it('dismisses the question on a legacy failed ack without a reason', () => {
			// A reason-less failure must behave like pre-relay code (dismiss), not
			// latch the modal open forever.
			const state = stateWithOpenQuestion();
			let updated: unknown[] | undefined;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { updated = fn(state).pendingQuestions as unknown[]; }),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'user_question_response_ack',
				session_id: 'session-1',
				request_id: 'q-1',
				success: false,
			});

			expect(updated).toEqual([]);
			expect(notify.error).not.toHaveBeenCalled();
		});

		it('user_question_timeout still removes unconditionally (no success field)', () => {
			// The timeout type SHARES this handler and carries no success field. It must
			// keep removing the question (the turn ended) and must NOT toast a relay error.
			const state = stateWithOpenQuestion();
			let updated: unknown[] | undefined;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { updated = fn(state).pendingQuestions as unknown[]; }),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'user_question_timeout',
				session_id: 'session-1',
				request_id: 'q-1',
			});

			expect(updated).toEqual([]);
			expect(notify.error).not.toHaveBeenCalled();
		});
	});

	describe('question handling', () => {
		it('preserves nonblocking on a live question without changing streaming state', () => {
			const state = mockState(); state.sessionId = 'session-1'; state.isStreaming = true;
			let applied: ActiveSessionState | undefined;
			deps = createMockDeps({ getState: vi.fn(() => state), update: vi.fn(fn => { applied = fn(state); return applied; }) });
			handlers = createMessageHandlers(deps);
			handlers.handleMessage({ type: 'user_question', session_id: 'session-1', request_id: 'posted-1', tool_use_id: 'tool-1', nonblocking: true, questions: [{ question: 'Proceed?', header: 'Confirm' }] });
			expect(applied?.pendingQuestions[0].nonblocking).toBe(true);
			expect(applied?.isStreaming).toBe(true);
		});

		it('keeps the model picker on a live question and on a reconnect resync (#1827)', () => {
			const state = mockState(); state.sessionId = 'session-1';
			const applied: ActiveSessionState[] = [];
			deps = createMockDeps({ getState: vi.fn(() => state), update: vi.fn(fn => { const next = fn(state); applied.push(next); return next; }) });
			handlers = createMessageHandlers(deps);
			const question = { question: 'Which model should subagents use?', header: 'Subagent model', options: [], multiSelect: false, picker: 'model' };
			handlers.handleMessage({ type: 'user_question', session_id: 'session-1', request_id: 'subagent-default-1', tool_use_id: 'subagent-default-1', questions: [question, { question: 'Other?', header: 'Other', picker: 'colour' }] });
			const live = applied.at(-1)!.pendingQuestions[0].questions;
			expect(live[0].picker).toBe('model');
			// Only a picker the card knows is passed on.
			expect(live[1].picker).toBeUndefined();
			handlers.handleMessage({ type: 'pending_questions', session_id: 'session-1', questions: [{ request_id: 'subagent-default-2', tool_use_id: 'subagent-default-2', questions: [question] }] });
			expect(applied.at(-1)!.pendingQuestions.find(q => q.request_id === 'subagent-default-2')?.questions[0].picker).toBe('model');
		});

		it('hydrates durable nonblocking questions after the originating turn ended', () => {
			const state = mockState(); state.sessionId = 'session-1'; state.isStreaming = false;
			let applied: ActiveSessionState | undefined;
			deps = createMockDeps({ getState: vi.fn(() => state), update: vi.fn(fn => { applied = fn(state); return applied; }) });
			handlers = createMessageHandlers(deps);
			handlers.handleMessage({ type: 'pending_questions', session_id: 'session-1', questions: [{ request_id: 'posted-1', tool_use_id: 'tool-1', nonblocking: true, questions: [{ question: 'Proceed?', header: 'Confirm' }] }] });
			expect(applied?.pendingQuestions[0].nonblocking).toBe(true);
			expect(applied?.isStreaming).toBe(false);
		});
	});

	describe('session_attention handler', () => {
		// Applies the function passed to backgroundPermissions.update against a
		// starting Map so we can assert the resulting attention state. Values are
		// SessionAttention records — the kind drives the sidebar card's label.
		function applyAttention(start: AttentionMap): AttentionMap {
			const fn = (deps.backgroundPermissions.update as ReturnType<typeof vi.fn>).mock.calls.at(-1)?.[0];
			return fn(start);
		}

		it('carries the question kind through to the attention entry', () => {
			const state = mockState();
			state.sessionId = 'session-active';
			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'session_attention',
				session_id: 'session-bg',
				count: 1,
				kind: 'question',
			});

			expect(applyAttention(new Map()).get('session-bg')).toEqual({ count: 1, kind: 'question', questions: 1 });
		});

		it('keeps an existing count when a different-kind prompt arrives', () => {
			// A session blocked on a permission AND a question holds TWO prompts;
			// the broadcast carries the total count with the latest kind — it must
			// replace (not increment) so the count stays server-authoritative.
			const state = mockState();
			state.sessionId = 'session-active';
			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'user_question', session_id: 'session-bg', request_id: 'q-1', tool_use_id: 't-1', questions: [{ question: '?', header: 'H' }] });
			handlers.handleMessage({ type: 'session_attention', session_id: 'session-bg', count: 2, kind: 'permission', questions: 1 });

			expect(applyAttention(new Map([['session-bg', { count: 1, kind: 'permission', questions: 0 }]])).get('session-bg'))
				.toEqual({ count: 2, kind: 'permission', questions: 1 });
		});

		it('resyncs pending queues for the active session instead of raising a dot', () => {
			// session_attention for the ACTIVE session must NOT raise a background
			// dot (the modal owns the surface) but MUST trigger a resync: it is the
			// one signal that survives a dead origin socket / headless / other-device
			// question, where the per-socket user_question event never arrived.
			const state = mockState();
			state.sessionId = 'session-1';
			state.pendingPermissions = [];
			state.pendingQuestions = [];
			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'session_attention', session_id: 'session-1', count: 1 });

			expect(deps.backgroundPermissions.update).not.toHaveBeenCalled();
			expect(deps.wsSend).toHaveBeenCalledWith(
				expect.objectContaining({ type: 'get_pending_questions' })
			);
			expect(deps.wsSend).toHaveBeenCalledWith(
				expect.objectContaining({ type: 'get_pending_permissions' })
			);
		});

		it.each(['question', 'permission'] as const)('keeps a cached chat’s %s until its own queue arrives', (kind) => {
			let state = mockState(); // cached transcript: isLoadingSession is already false
			let attention = new Map([['session-1', { count: 1, kind, questions: kind === 'question' ? 1 : 0 }]]);
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { state = fn(state); }),
				backgroundPermissions: { update: vi.fn((fn) => { attention = fn(attention); }) },
			});
			handlers = createMessageHandlers(deps);
			const permissions = { type: 'pending_permissions', session_id: 'session-1' };
			const questions = { type: 'pending_questions', session_id: 'session-1' };
			handlers.handleMessage(kind === 'question' ? permissions : questions);
			expect(attention.get('session-1')).toMatchObject({ count: 1, kind });

			if (kind === 'question') {
				handlers.handleMessage({ ...questions, questions: [{ request_id: 'q1', questions: [] }] });
				expect(state.pendingQuestions).toHaveLength(1);
				handlers.handleMessage({ type: 'user_question_response_ack', session_id: 'session-1', request_id: 'q1', success: true });
				expect(state.pendingQuestions).toHaveLength(0);
			} else {
				handlers.handleMessage({ ...permissions, requests: [{ request_id: 'p1', tool_name: 'Edit' }] });
				expect(state.pendingPermissions).toHaveLength(1);
			}
			expect(attention.has('session-1')).toBe(false);
		});

		it('resync + pending_questions reply populates the active modal', () => {
			// End-to-end recovery: attention → resync request → server reply lands a
			// question into pendingQuestions so the modal (pendingQuestions.length>0)
			// renders even though the live user_question event was lost.
			const state = mockState();
			state.sessionId = 'session-1';
			state.pendingPermissions = [];
			state.pendingQuestions = [];

			let applied: ActiveSessionState | undefined;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { applied = fn(state); return applied; }),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'session_attention', session_id: 'session-1', count: 1 });
			expect(deps.wsSend).toHaveBeenCalledWith(
				expect.objectContaining({ type: 'get_pending_questions' })
			);

			handlers.handleMessage({
				type: 'pending_questions',
				session_id: 'session-1',
				questions: [{ request_id: 'q-1', tool_use_id: 'tool-1', questions: [] }],
			});

			expect(applied?.pendingQuestions).toHaveLength(1);
			expect(applied?.pendingQuestions[0].request_id).toBe('q-1');
		});

		it('clears attention on count 0 even for the active session', () => {
			const state = mockState();
			state.sessionId = 'session-1';
			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'session_attention', session_id: 'session-1', count: 0 });

			expect(deps.backgroundPermissions.update).toHaveBeenCalled();
			expect(applyAttention(new Map([['session-1', { count: 1, kind: 'permission', questions: 0 }]])).has('session-1')).toBe(false);
		});
	});

	describe('heartbeat handler', () => {
		it('should request pending permissions when heartbeat reports missed ones', () => {
			const state = mockState();
			state.sessionId = 'session-1';
			state.isStreaming = true;
			state.pendingPermissions = [];

			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'heartbeat',
				pending_permissions: 2,
				pending_questions: 0,
			});

			expect(deps.wsSend).toHaveBeenCalledWith(
				expect.objectContaining({ type: 'get_pending_permissions' })
			);
		});
	});

	describe('session_attention_snapshot handler', () => {
		it('replaces the attention map with the durable snapshot', () => {
			handlers.handleMessage({
				type: 'session_attention_snapshot',
				sessions: [
					{ session_id: 'session-q', count: 1, kind: 'question' },
					{ session_id: 'session-p', count: 2, kind: 'permission', questions: 1 },
					{ session_id: 'session-zero', count: 0, kind: 'question' },
				],
			});

			const fn = (deps.backgroundPermissions.update as ReturnType<typeof vi.fn>).mock.calls.at(-1)?.[0];
			expect(fn).toBeDefined();
			// A dot missed while disconnected is dropped, not kept.
			const stale = new Map([['session-stale', { count: 1, kind: 'permission' as const }]]);
			const next = fn(stale);
			expect([...next.keys()].sort()).toEqual(['session-p', 'session-q']);
			expect(next.get('session-q')).toEqual({ count: 1, kind: 'question', questions: 1 });
			expect(next.get('session-p')).toEqual({ count: 2, kind: 'permission', questions: 1 });
		});
	});

	describe('compacting chats (a background row says Compacting)', () => {
		const compacting = () => [...compactingSessions.current].sort();

		beforeEach(() => {
			compactingSessions.set([]);
			deps = createMockDeps({ compactingSessions });
			handlers = createMessageHandlers(deps);
		});

		it('follows user_compaction_changed for any chat, not just the open one', () => {
			handlers.handleMessage({ type: 'user_compaction_changed', session_id: 'other', compacting: true });
			handlers.handleMessage({ type: 'user_compaction_changed', session_id: 'session-1', compacting: true });
			expect(compacting()).toEqual(['other', 'session-1']);
			handlers.handleMessage({ type: 'user_compaction_changed', session_id: 'other', compacting: false });
			expect(compacting()).toEqual(['session-1']);
			handlers.handleMessage({ type: 'user_compaction_changed', compacting: true });
			expect(compacting()).toEqual(['session-1']);
		});

		it('takes the reconnect snapshot as the whole truth', () => {
			handlers.handleMessage({ type: 'user_compaction_changed', session_id: 'stale', compacting: true });
			handlers.handleMessage({
				type: 'user_streaming_sessions',
				sessions: [
					{ session_id: 'a', project_id: null, compacting: true },
					{ session_id: 'b', project_id: null, compacting: false },
					{ session_id: 'c', project_id: null },
				],
				session_ids: ['a', 'b', 'c'],
			});
			expect(compacting()).toEqual(['a']);
		});

		it('clears when the chat stops working or is deleted, even without an "ended" frame', () => {
			handlers.handleMessage({ type: 'user_compaction_changed', session_id: 'a', compacting: true });
			handlers.handleMessage({ type: 'user_compaction_changed', session_id: 'b', compacting: true });
			handlers.handleMessage({ type: 'user_streaming_changed', session_id: 'a', is_streaming: true });
			expect(compacting()).toEqual(['a', 'b']);
			handlers.handleMessage({ type: 'user_streaming_changed', session_id: 'a', is_streaming: false });
			handlers.handleMessage({ type: 'user_session_deleted', session_id: 'b' });
			expect(compacting()).toEqual([]);
		});
	});

	describe('session_updated handler (context-window pick, #1895)', () => {
		function announce(sessionId: string, contextWindow: number) {
			let state = mockState();
			state.contextWindowChoice = '1m';
			state.contextWindowPin = 1_000_000;
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { state = fn(state); }),
			});
			handlers = createMessageHandlers(deps);
			handlers.handleMessage({
				event_type: 'session_updated',
				session_id: sessionId,
				data: { updates: { context_window: contextWindow } },
			});
			return state;
		}

		it('adopts a pick made on another tab or device without a reload', () => {
			const state = announce('session-1', 200_000);
			expect(state.contextWindowChoice).toBe('standard');
			expect(state.contextWindowPin).toBe(200_000);
			expect(deps.onPersistSession).toHaveBeenCalled();
			expect(deps.mergeSessionPatch).toHaveBeenCalledWith('session-1', { context_window: 200_000 });
		});
	});

	describe('session_updated handler (effort pick or Auto from another device, #1579)', () => {
		afterEach(() => sessionEphemeralCache.clear());

		function openAtMedium() {
			let state = mockState();
			state.effortLevelOverride = 'medium';
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { state = fn(state); }),
			});
			handlers = createMessageHandlers(deps);
			return {
				announce(sessionId: string, effort: string | null) {
					handlers.handleMessage({ event_type: 'session_updated', session_id: sessionId, data: { updates: { effort } } });
				},
				get state() { return state; },
			};
		}

		it('device B drops its Medium when device A picks Auto, so its next send pins nothing', () => {
			const b = openAtMedium();
			b.announce('session-1', null);
			// message-sender sends overrides.effort only when this is set.
			expect(b.state.effortLevelOverride).toBeNull();
			// And the saved effort its next send states as its base (#1609).
			expect(b.state.effortPin).toBeNull();
			expect(deps.onPersistSession).toHaveBeenCalled();
			// The row a later switch falls back to says Auto too.
			expect(deps.mergeSessionPatch).toHaveBeenCalledWith('session-1', { effort: null });
		});

		it('adopts a level picked elsewhere, and the cached copy of a chat not on screen', () => {
			const b = openAtMedium();
			b.announce('session-1', 'high');
			expect(b.state.effortLevelOverride).toBe('high');

			sessionEphemeralCache.save('elsewhere', { ...b.state, sessionId: 'elsewhere', effortLevelOverride: 'low' } as never);
			b.announce('elsewhere', null);
			expect(sessionEphemeralCache.restore('elsewhere')?.effortLevelOverride).toBeNull();
			expect(b.state.effortLevelOverride).toBe('high');
		});

		it('puts back the pin a refused send moved, unless a newer one replaced it (#1609)', () => {
			const b = openAtMedium();
			// The send carried a remembered Low: its dispatch moved the pin to Low.
			b.state.effortPin = 'low';
			noteSentEffortPin('client-low', { sessionId: 'session-1', before: 'medium', after: 'low' });
			handlers.handleMessage({ type: 'error', session_id: 'session-1', client_message_id: 'client-low', message: 'Attachment missing' });
			// The worker saved nothing: a retry states Medium, which it still has.
			expect(b.state.effortPin).toBe('medium');

			b.state.effortPin = 'high';
			noteSentEffortPin('client-low-2', { sessionId: 'session-1', before: 'medium', after: 'low' });
			handlers.handleMessage({ type: 'error', session_id: 'session-1', client_message_id: 'client-low-2', message: 'Attachment missing' });
			expect(b.state.effortPin).toBe('high');
		});
	});

	describe('session_updated handler (agent changed by a send elsewhere)', () => {
		afterEach(() => sessionEphemeralCache.clear());

		function openOnEngineer(extra: Partial<ReturnType<typeof mockState>> = {}) {
			let state = { ...mockState(), profile: 'engineer', bindingPicks: {}, ...extra };
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { state = fn(state) as typeof state; }),
			});
			handlers = createMessageHandlers(deps);
			return {
				announce(sessionId: string, profile_id: string, more: Record<string, unknown> = {}) {
					handlers.handleMessage({ event_type: 'session_updated', session_id: sessionId, data: { updates: { profile_id, ...more } } });
				},
				get state() { return state; },
			};
		}

		it('shows the new agent, so its next send does not put the earlier one back', () => {
			const b = openOnEngineer();
			b.announce('session-1', 'overseer');
			expect(b.state.profile).toBe('overseer');
			expect(b.state.bindingPicks).toEqual({});
			expect(deps.onPersistSession).toHaveBeenCalled();
			expect(deps.mergeSessionPatch).toHaveBeenCalledWith('session-1', { profile_id: 'overseer' });
		});

		it('keeps an unsent pick made here', () => {
			const b = openOnEngineer({ profile: 'reviewer', bindingPicks: { profile: true } });
			b.announce('session-1', 'overseer');
			expect(b.state.profile).toBe('reviewer');
		});

		it('updates the cached copy of a chat not on screen, except an unsent pick', () => {
			const b = openOnEngineer();
			sessionEphemeralCache.save('elsewhere', { ...b.state, sessionId: 'elsewhere' } as never);
			sessionEphemeralCache.save('picked', { ...b.state, sessionId: 'picked', profile: 'reviewer', bindingPicks: { profile: true } } as never);
			b.announce('elsewhere', 'overseer');
			b.announce('picked', 'overseer');
			expect(sessionEphemeralCache.restore('elsewhere')?.profile).toBe('overseer');
			expect(sessionEphemeralCache.restore('picked')?.profile).toBe('reviewer');
			expect(b.state.profile).toBe('engineer');
		});

		it('locks a subagent on the agent a send fixed there, over an unsent pick', () => {
			const b = openOnEngineer({ profile: 'reviewer', bindingPicks: { profile: true, fast: true } });
			sessionEphemeralCache.save('elsewhere', { ...b.state, sessionId: 'elsewhere' } as never);
			expect(get(fixedAgentChats).has('session-1')).toBe(false);
			b.announce('session-1', 'overseer', { agent_fixed: true });
			b.announce('elsewhere', 'overseer', { agent_fixed: true });
			expect(b.state.profile).toBe('overseer');
			expect(b.state.bindingPicks).toEqual({ fast: true });
			expect(sessionEphemeralCache.restore('elsewhere')?.profile).toBe('overseer');
			expect([...get(fixedAgentChats)]).toEqual(expect.arrayContaining(['session-1', 'elsewhere']));
			b.announce('session-1', 'overseer');
			expect(get(fixedAgentChats).has('session-1')).toBe(true);
		});
	});

	describe('user_session_updated handler (project attached elsewhere, #371)', () => {
		const attached = { project_id: 'proj-1', project_v2_id: 'v2-1', mode: null, permission_mode: 'default' };
		const chatState = () => ({ ...mockState(), mode: 'chat' as const, project: '', permissionModeOverride: 'bypassPermissions' });

		afterEach(() => sessionEphemeralCache.clear());

		it('shows the open session as a project session on Ask, so its next send is not Bypass', () => {
			let state = chatState();
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { state = fn(state); }),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'user_session_updated', session_id: 'session-1', updates: attached });

			expect(state.mode).toBe('code');
			expect(state.project).toBe('proj-1');
			expect(state.projectV2Id).toBe('v2-1');
			expect(state.permissionModeOverride).toBe('default');
		});

		it('resets the cached copy of a session that is not on screen, and leaves the open one alone', () => {
			let state = chatState();
			sessionEphemeralCache.save('elsewhere', { ...state, sessionId: 'elsewhere' } as never);
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { state = fn(state); }),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'user_session_updated', session_id: 'elsewhere', updates: attached });

			expect(sessionEphemeralCache.restore('elsewhere')?.permissionModeOverride).toBe('default');
			expect(state.permissionModeOverride).toBe('bypassPermissions');
			expect(state.mode).toBe('chat');
		});
	});

	describe('user_session_updated handler (user-message revision, #2249)', () => {
		// The question was rendered from event seq 5 of log `evt-1`.
		const asked = [
			{ id: 'u1', role: 'user' as const, content: 'Deploy it', seq: 4, epoch: 'evt-1' },
			{ id: 'a1', role: 'assistant' as const, type: 'text' as const, content: 'Staging too, or prod only?', seq: 5, epoch: 'evt-1' },
		];
		const at = (seq: number | null, epoch: string | null = 'evt-1') => ({
			last_user_message_at: '2026-10-11T10:05:00.000001+00:00',
			last_user_message_seq: seq,
			last_user_message_epoch: epoch,
		});
		const remembered = () => get(proseQuestionSessions).has('elsewhere');

		it('clears a remembered prose question when another device answers: patches the row, then refreshes the list', async () => {
			vi.useFakeTimers();
			try {
				rememberLeavingProseQuestion('elsewhere', asked, at(4));
				deps = createMockDeps();
				handlers = createMessageHandlers(deps);

				const updates = at(6);
				handlers.handleMessage({ type: 'user_session_updated', session_id: 'elsewhere', updates });

				// The mark clears and the row is patched at once, before any reload…
				expect(remembered()).toBe(false);
				expect(deps.mergeSessionPatch).toHaveBeenCalledWith('elsewhere', updates);
				expect(deps.appLoadSessions).not.toHaveBeenCalled();
				// …and the server's companion updated_at bump arrives by the reload.
				await vi.advanceTimersByTimeAsync(SESSION_LIST_RELOAD_DEBOUNCE_MS + 10);
				expect(deps.appLoadSessions).toHaveBeenCalledTimes(1);
			} finally {
				_resetProseQuestions();
				vi.useRealTimers();
			}
		});

		it('keeps it for a pre-question seq, another epoch, a null position or a working-time-only update', () => {
			try {
				rememberLeavingProseQuestion('elsewhere', asked, at(4));
				// Same transaction as the question (voice): seq at or below it.
				handlers.handleMessage({ type: 'user_session_updated', session_id: 'elsewhere', updates: at(5) });
				handlers.handleMessage({ type: 'user_session_updated', session_id: 'elsewhere', updates: at(20, 'evt-0') });
				handlers.handleMessage({ type: 'user_session_updated', session_id: 'elsewhere', updates: at(null, null) });
				handlers.handleMessage({ type: 'user_session_updated', session_id: 'elsewhere', updates: { work_ms: 5000, work_started_at: '2026-10-11T11:00:00+00:00' } });
				handlers.handleMessage({ event_type: 'session_updated', session_id: 'elsewhere', data: { updates: { is_active: true } } });
				expect(remembered()).toBe(true);
			} finally {
				_resetProseQuestions();
			}
		});
	});

	it('patches the working-time fields, the chat timer baseline included, without a list reload', () => {
		vi.useFakeTimers();
		try {
			const updates = { work_ms: 5000, work_started_at: '2026-12-26T11:00:00+00:00', work_baseline_ms: 5000 };
			handlers.handleMessage({ type: 'user_session_updated', session_id: 'elsewhere', updates });
			vi.advanceTimersByTime(10_000);
			expect(deps.mergeSessionPatch).toHaveBeenCalledWith('elsewhere', updates);
			expect(deps.appLoadSessions).not.toHaveBeenCalled();
		} finally {
			vi.useRealTimers();
		}
	});

	describe('user_session_updated handler (assistant-question revision, #2263)', () => {
		const question = (seq: number | null) => ({
			last_assistant_question_seq: seq,
			last_assistant_question_epoch: 'evt-1',
			last_user_message_seq: 9,
			last_user_message_epoch: 'evt-1',
		});
		const marked = () => get(proseQuestionSessions).has('never-opened');

		it('the clear\'s client timestamp never orders revisions: new-epoch row → frame → refetch', () => {
			vi.useFakeTimers();
			try {
				// This tab's clock runs an hour ahead of the server.
				vi.setSystemTime(new Date('2026-10-11T11:00:00Z'));
				let rowA: Record<string, unknown> = {
					id: 'never-opened', updated_at: '2026-10-11T10:00:00.000000+00:00', ...question(12),
				};
				deps = createMockDeps({
					mergeSessionPatch: vi.fn((_id: string, patch: Record<string, unknown>) => {
						rowA = { ...rowA, ...patch };
						return true;
					}),
				});
				handlers = createMessageHandlers(deps);
				observeSessionRows([rowA as never]);
				handlers.handleMessage({ type: 'user_session_cleared', session_id: 'never-opened' });
				// AppPage observes the patched row (client 11:00 stamp).
				observeSessionRows([rowA as never]);
				expect(marked()).toBe(false);
				const newLog = (seq: number | null, at: string) => ({
					id: 'never-opened', updated_at: at,
					last_assistant_question_seq: seq, last_assistant_question_epoch: 'evt-2',
					last_user_message_seq: null, last_user_message_epoch: null,
				});
				// A new-epoch question row at 10:01 server time is applied…
				observeSessionRows([newLog(2, '2026-10-11T10:01:00.000000+00:00')]);
				expect(marked()).toBe(true);
				// …a frame keeps it…
				handlers.handleMessage({ type: 'user_session_updated', session_id: 'never-opened', updates: {
					last_assistant_question_seq: 2, last_assistant_question_epoch: 'evt-2',
					last_user_message_seq: null, last_user_message_epoch: null,
				} });
				expect(marked()).toBe(true);
				// …and a later authoritative refetch at 10:02 still clears it.
				observeSessionRows([newLog(null, '2026-10-11T10:02:00.000000+00:00')]);
				expect(marked()).toBe(false);
			} finally {
				_resetProseQuestions();
				vi.useRealTimers();
			}
		});

		it('a clear nulls both pairs on the row and a delayed pre-clear frame does not re-mark', () => {
			try {
				handlers.handleMessage({ type: 'user_session_updated', session_id: 'never-opened', updates: question(12) });
				handlers.handleMessage({ type: 'user_session_cleared', session_id: 'never-opened' });
				expect(marked()).toBe(false);
				expect(deps.mergeSessionPatch).toHaveBeenLastCalledWith('never-opened', expect.objectContaining({
					last_user_message_seq: null,
					last_user_message_epoch: null,
					last_assistant_question_seq: null,
					last_assistant_question_epoch: null,
				}));
				handlers.handleMessage({ type: 'user_session_updated', session_id: 'never-opened', updates: question(12) });
				expect(marked()).toBe(false);
			} finally {
				_resetProseQuestions();
			}
		});
	});

	// #2324: settling dismisses the session's waits server-side, so the local
	// attention entry and the open session's prompt cards go too. Unsettle
	// starts fresh and clears nothing.
	describe.each(['session_updated', 'user_session_updated'])('%s settle dismisses local prompts', (type) => {
				let attention: AttentionMap;
		let state: ActiveSessionState;

		function frame(sessionId: string, updates: Record<string, unknown>) {
			return type === 'session_updated'
				? { event_type: type, session_id: sessionId, data: { updates } }
				: { type, session_id: sessionId, updates };
		}

		beforeEach(() => {
			attention = new Map([
				['session-1', { count: 1, kind: 'permission', questions: 0 }],
				['other', { count: 2, kind: 'question', questions: 2 }],
			]);
			state = {
				...mockState(),
				sessionId: 'session-1',
				pendingPermissions: [{ request_id: 'p1', tool_name: 'Bash' } as never],
				deferredPermissions: [{ request_id: 'p0', tool_name: 'Edit' } as never],
				pendingQuestions: [{ request_id: 'q1' } as never],
			};
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { state = fn(state); }),
				backgroundPermissions: { update: vi.fn((fn) => { attention = fn(attention); }) },
			});
			handlers = createMessageHandlers(deps);
		});

		it('clears the settled open session\'s attention entry and prompt cards', () => {
			handlers.handleMessage(frame('session-1', { is_active: false }));
			expect(attention.has('session-1')).toBe(false);
			expect(attention.get('other')).toEqual({ count: 2, kind: 'question', questions: 2 });
			expect(state.pendingPermissions).toEqual([]);
			expect(state.deferredPermissions).toEqual([]);
			expect(state.pendingQuestions).toEqual([]);
		});

		it('clears only the attention entry when a background session is settled', () => {
			handlers.handleMessage(frame('other', { is_active: false }));
			expect(attention.has('other')).toBe(false);
			expect(attention.get('session-1')).toEqual({ count: 1, kind: 'permission', questions: 0 });
			expect(state.pendingPermissions).toHaveLength(1);
			expect(state.pendingQuestions).toHaveLength(1);
		});

		it('keeps the waits on a snooze, since a wait is what wakes it early', () => {
			handlers.handleMessage(frame('session-1', { is_active: false, snoozed_until: '2030-01-01T09:00:00Z' }));
			expect(attention.get('session-1')).toEqual({ count: 1, kind: 'permission', questions: 0 });
			expect(state.pendingPermissions).toHaveLength(1);
			expect(state.pendingQuestions).toHaveLength(1);
		});

		it('clears nothing on unsettle', () => {
			handlers.handleMessage(frame('session-1', { is_active: true }));
			expect(attention.get('session-1')).toEqual({ count: 1, kind: 'permission', questions: 0 });
			expect(state.pendingPermissions).toHaveLength(1);
			expect(state.deferredPermissions).toHaveLength(1);
			expect(state.pendingQuestions).toHaveLength(1);
		});
	});

	describe('user_session_updated handler (is_active flip)', () => {
		// Settle/unsettle from any device fans out as user_session_updated with
		// { is_active }. Merging the row in place (no refetch) is what keeps a
		// stale paginated response from re-flipping the card the user just
		// settled — the regression this pins.
		it('merges the is_active patch without a refetch', () => {
			handlers.handleMessage({
				type: 'user_session_updated',
				session_id: 'session-1',
				updates: { is_active: false },
			});

			expect(deps.mergeSessionPatch).toHaveBeenCalledWith('session-1', { is_active: false });
			expect(deps.appLoadSessions).not.toHaveBeenCalled();
		});
	});

	describe('user_session_cleared handler (in-place transcript wipe)', () => {
		// POST /sessions/{id}/clear rewrites the event log WITHOUT appending
		// anything a resume cursor could see. Pre-fix, a tab with the session
		// open kept rendering the deleted transcript — even across a switch
		// away and back, because the transcript cache served the stale copy.
		beforeEach(() => {
			(feedController.invalidate as ReturnType<typeof vi.fn>).mockClear();
			(feedController.restart as ReturnType<typeof vi.fn>).mockClear();
		});

		it('drops the cached transcript and patches the row counters (R3, no refetch)', () => {
			handlers.handleMessage({ type: 'user_session_cleared', session_id: 'background-session' });

			expect(feedController.invalidate).toHaveBeenCalledWith('background-session');
			// Not being fed → nothing on screen to reset, so no feed restart.
			expect(feedController.restart).not.toHaveBeenCalled();
			expect(deps.mergeSessionPatch).toHaveBeenCalledWith(
				'background-session',
				expect.objectContaining({ turn_count: 0, total_cost_usd: 0 })
			);
			expect(deps.appLoadSessions).not.toHaveBeenCalled();
		});

		it('re-hydrates from seq 0 when the cleared session is the one being fed', () => {
			(feedController.isFeeding as ReturnType<typeof vi.fn>).mockReturnValue(true);

			handlers.handleMessage({ type: 'user_session_cleared', session_id: 'session-1' });

			// The emptied log folds to zero messages, collapsing the open view to
			// the "Conversation cleared" hero instead of the stale transcript.
			expect(feedController.invalidate).toHaveBeenCalledWith('session-1');
			expect(feedController.restart).toHaveBeenCalledWith('session-1');
		});
	});

	describe('user_session_deleted handler', () => {
		beforeEach(() => {
			(feedController.invalidate as ReturnType<typeof vi.fn>).mockClear();
		});

		it('drops the cache, reloads the list (debounced), and leaves the open session', async () => {
			vi.useFakeTimers();
			try {
				deps = createMockDeps(); // mockState().sessionId === 'session-1'
				handlers = createMessageHandlers(deps);

				handlers.handleMessage({ type: 'user_session_deleted', session_id: 'session-1' });

				expect(feedController.invalidate).toHaveBeenCalledWith('session-1');
				// The open view must not keep rendering a deleted transcript —
				// mirror of the session_not_found escape hatch.
				expect(deps.onNewChat).toHaveBeenCalledTimes(1);
				// A row disappeared: list shape changed, so an authoritative
				// (debounced) reload follows.
				expect(deps.appLoadSessions).not.toHaveBeenCalled();
				await vi.advanceTimersByTimeAsync(SESSION_LIST_RELOAD_DEBOUNCE_MS + 10);
				expect(deps.appLoadSessions).toHaveBeenCalledTimes(1);
			} finally {
				vi.useRealTimers();
			}
		});

		it('drops which of its thoughts were open', () => {
			thoughtChoices.of('other-session').views.set('thought', 'pill');
			handlers.handleMessage({ type: 'user_session_deleted', session_id: 'other-session' });
			expect(thoughtChoices.of('other-session').views.size).toBe(0);
		});

		it('records the chat as deleted, so its watches are listed in every chat at once', () => {
			__resetWatchChats();
			handlers.handleMessage({ type: 'user_session_deleted', session_id: 'other-session' });
			expect(chatAnswer(get(watchChats), 'other-session')).toBe(false);
			__resetWatchChats();
		});

		it('clears the attachments of a send queued in the deleted chat', () => {
			pendingQueue.noteSendUploads('other-session', 'client-gone', ['/uploads/gone.pdf']);

			handlers.handleMessage({ type: 'user_session_deleted', session_id: 'other-session' });

			expect(pendingQueue.hasSendUploads('client-gone')).toBe(false);
		});

		it('stays put when a different session was deleted', () => {
			handlers.handleMessage({ type: 'user_session_deleted', session_id: 'other-session' });

			expect(feedController.invalidate).toHaveBeenCalledWith('other-session');
			expect(deps.onNewChat).not.toHaveBeenCalled();
		});
	});

	describe('user_session_updated handler (rename)', () => {
		it('retitles the open chat, not only its row', () => {
			let state = mockState();
			state.sessionId = 'session-1';
			state.title = 'Old title';
			deps = createMockDeps({
				getState: vi.fn(() => state),
				update: vi.fn((fn) => { state = fn(state); }),
			});
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'user_session_updated', session_id: 'session-1', updates: { title: 'Renamed' } });

			expect(state.title).toBe('Renamed');
			expect(deps.onPersistSession).toHaveBeenCalled();
			expect(deps.mergeSessionPatch).toHaveBeenCalledWith('session-1', { title: 'Renamed' });
		});
	});

	describe('session_not_found handler', () => {
		it('should trigger new chat when current session is not found', () => {
			const state = mockState();
			state.sessionId = 'missing-session';

			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({
				type: 'session_not_found',
				session_id: 'missing-session',
			});

			expect(deps.onNewChat).toHaveBeenCalled();
		});
	});

	// Queue processing is now server-side — no frontend tests needed

	describe('query_queued handler (a send that landed in the queue)', () => {
		// Sending while a turn is live is a plain `query` now: the backend queues it
		// and acks with `query_queued` while the turn keeps streaming. The handler
		// must therefore leave isStreaming and the streaming map alone — the `turn.*`
		// sync events own that state, and clearing it here killed the spinner
		// mid-turn. The pending bubble itself rides on `queue_updated`.

		function streamingState() {
			const state = mockState();
			state.sessionId = 'session-1';
			state.isStreaming = true;
			return state;
		}

		it('leaves the live turn streaming and the streaming map untouched', () => {
			const state = streamingState();
			deps = createMockDeps({ getState: vi.fn(() => state) });
			handlers = createMessageHandlers(deps);

			handlers.handleMessage({ type: 'query_queued', session_id: 'session-1' });

			expect(deps.update).not.toHaveBeenCalled();
			expect(deps.streamingSessions.update).not.toHaveBeenCalled();
			expect(deps.clearStopTimeout).not.toHaveBeenCalled();
		});
	});
});

describe('queue_updated (the pending "not seen yet" bubbles)', () => {
	// The snapshot is authoritative about what EXISTS, but the backend emits it
	// from two unordered places (the socket that handled the frame, and the turn
	// pump when a steer is absorbed), so a pre-absorption snapshot can land last.
	// Replace-all alone then resurrects an answered bubble for good.

	let state: ActiveSessionState;
	let deps: MessageHandlerDeps;
	let handlers: ReturnType<typeof createMessageHandlers>;

	function frame(rows: Array<{ id: string; content: string; client_message_id?: string; recorded?: boolean }>): Record<string, unknown> {
		return {
			type: 'sync',
			event_type: 'queue_updated',
			session_id: 'session-1',
			data: {
				queued_messages: rows.map((r) => ({
					...r,
					created_at: '2026-08-23T12:00:00.000Z',
				})),
			},
		};
	}

	it('retires a retry id when the authoritative queue confirms its command', () => {
		const id = 'client-' + 'a'.repeat(32);
		sessionStorage.setItem('compact-first-retry:session-1', JSON.stringify({id, fingerprint:'continue', createdAt:Date.now()}));
		const row = {id:'queued', content:'continue', client_message_id:id};
		handlers.handleMessage(frame([row]));
		expect(sessionStorage.getItem('compact-first-retry:session-1')).toBeNull();
	});

	function pendingIds(): string[] {
		return state.queuedMessages.map((m) => m.id);
	}

	beforeEach(() => {
		pendingQueue.reset('session-1', true);
		state = mockState();
		deps = createMockDeps({
			update: vi.fn((fn) => { state = fn(state); }),
			getState: vi.fn(() => state),
		});
		handlers = createMessageHandlers(deps);
	});

	it('holds a row taken to run until its message shows, but not one already in the transcript', () => {
		handlers.handleMessage(frame([{ id: 'turn-a', content: 'queued a' }]));
		handlers.handleMessage(frame([]));
		expect(pendingIds()).toEqual(['turn-a']);
		pendingQueue.noteDelivered('session-1', 'queued a', 'turn-a');
		// A row the worker marks as already in the transcript, with no command id
		// (a voice hand-off): its run records no message, so nothing is waited for.
		handlers.handleMessage(frame([{ id: 'turn-b', content: 'steer b', recorded: true }]));
		expect(pendingIds()).toEqual(['turn-b']);
		handlers.handleMessage(frame([]));
		expect(pendingIds()).toEqual([]);
	});

	it('keeps attributed peer rows separate, replaces them on delivery, and ignores other sessions', () => {
		const peerFrame = {
			type: 'sync', event_type: 'queue_updated', session_id: 'session-1',
			data: { queued_messages: [], pending_peer_messages: [{ id: 'peer-turn', content: 'coordinate',
				sender_label: 'Reviewer', sender_session_id: 'sender', created_at: '2026-08-23T12:00:00.000Z' }] }
		};
		handlers.handleMessage(peerFrame);
		handlers.handleMessage(peerFrame);
		expect(state.pendingPeerMessages).toEqual([{ id: 'peer-turn', content: 'coordinate',
			senderLabel: 'Reviewer', senderSessionId: 'sender', queuedAt: Date.parse('2026-08-23T12:00:00.000Z') }]);
		expect(state.queuedMessages).toEqual([]);
		expect(deps.wsSend).not.toHaveBeenCalled();
		handlers.handleMessage({ ...peerFrame, session_id: 'other', data: { pending_peer_messages: [] } });
		expect(state.pendingPeerMessages).toHaveLength(1);
		state.messages = [{ id: 'delivered', role: 'user', content: 'wrapped peer content', turnId: 'peer-turn' }];
		handlers.handleMessage(frame([]));
		expect(state.pendingPeerMessages).toEqual([]);
		handlers.handleMessage(peerFrame); // A stale pre-delivery snapshot must not resurrect it.
		expect(state.pendingPeerMessages).toEqual([]);
	});

	it('retains cancellation across feed teardown and a delayed verdict for another session', () => {
		const entry = { id: 'client-switch', clientMessageId: 'client-switch', content: 'restore only A', queuedAt: 1 };
		pendingQueue.requestRemoval('session-1', entry);
		pendingQueue.reset(); // A's feed is torn down
		state = { ...state, sessionId: 'session-2', draft: 'B draft', queuedMessages: [] };
		pendingQueue.reset('session-2');
		expect(pendingQueue.reconcile('session-1', [])).toEqual([{ ...entry, status: 'cancelling' }]);
		handlers.handleMessage({ type: 'queued_message_removal', session_id: 'session-1',
			client_message_id: entry.id, message_id: 'turn-q', verdict: 'withdrawn' });
		expect(state.sessionId).toBe('session-2');
		expect(state.draft).toBe('B draft');
		expect(state.pendingRestorePrompt).toBeNull();
		expect(pendingQueue.takeWithdrawnDraft('session-2')).toBeNull();
		pendingQueue.reset();
		pendingQueue.reset('session-1');
		expect(pendingQueue.reconcile('session-1', [])).toHaveLength(0);
		expect(pendingQueue.takeWithdrawnDraft('session-1')).toBe(entry.content);
		handlers.handleMessage({ type: 'queued_message_removal', session_id: 'session-1',
			client_message_id: entry.id, verdict: 'withdrawn' });
		expect(pendingQueue.takeWithdrawnDraft('session-1')).toBeNull();
	});

	it('retires a delivered chip without restoring its text when delivery wins', () => {
		const entry = { id: 'turn-q', clientMessageId: 'client-a', content: 'sent', queuedAt: 1 };
		pendingQueue.requestRemoval('session-1', entry);
		handlers.handleMessage(frame([]));
		handlers.handleMessage({ type: 'queued_message_removal', session_id: 'session-1',
			message_id: 'turn-q', client_message_id: 'client-a', verdict: 'already_delivered' });
		expect(state.queuedMessages).toEqual([]);
		expect(state.pendingRestorePrompt).toBeNull();
		expect(notify.warning).toHaveBeenCalledTimes(1);
		expect(state.error).toBeNull();
		handlers.handleMessage(frame([]));
		expect(state.queuedMessages).toHaveLength(0);
	});

	it.each(['Agent missing', 'Too many messages'])('recovers an idle optimistic send refused with %s', (message) => {
		const refused = { id: 'user-123', role: 'user' as const, content: 'recover idle words', commandId: 'client-idle' };
		const saved = { id: 'saved', role: 'user' as const, content: 'older exchange' };
		state = { ...state, messages: [saved, refused], queuedMessages: [],
			isStreaming: true, optimisticStreaming: true, liveTurnId: null,
			streamStartTime: 123, pendingRestorePrompt: 'earlier restore' };
		handlers.handleMessage({ type: 'error', session_id: 'session-1', client_message_id: 'client-idle', message });
		expect(state.messages).toEqual([saved]);
		expect(state.pendingRestorePrompt).toBe('earlier restore\n\nrecover idle words');
		expect(state.isStreaming).toBe(false);
		expect(state.optimisticStreaming).toBe(false);
		expect(state.streamStartTime).toBeNull();
		expect(state.error).toContain(message);
	});

	it('recovers a refused transcript echo without clearing a concurrently started real turn', () => {
		state = { ...state, messages: [{ id: 'user-123', role: 'user', content: 'recover', commandId: 'client-idle' }],
			isStreaming: true, optimisticStreaming: false, liveTurnId: 'real-live', streamStartTime: 123 };
		handlers.handleMessage({ type: 'error', session_id: 'session-1', client_message_id: 'client-idle', message: 'Agent missing' });
		expect(state.messages).toEqual([]);
		expect(state.pendingRestorePrompt).toBe('recover');
		expect(state.isStreaming).toBe(true);
		expect(state.liveTurnId).toBe('real-live');
		expect(state.streamStartTime).toBe(123);
	});

	// Review round 5 S5: an error marked `maybe_applied` (the owner took the send, its
	// answer lost) is not a refusal anywhere: the chip stays, unconfirmed, nothing is
	// restored for resending, no "not sent" banner, and the owner's late queue
	// snapshot for it still applies.
	it('keeps a queued send the owner may have taken, unconfirmed, and lets its late snapshot through', () => {
		vi.useFakeTimers();
		vi.mocked(feedController.retractOptimisticSend).mockClear();
		const b = 'client-' + 'b'.repeat(32);
		const echo = { id: b, clientMessageId: b, content: 'B words', queuedAt: 1 };
		const unconfirmed = vi.fn(() => {
			state = { ...state, queuedMessages: state.queuedMessages.map(m => m.clientMessageId === b ? { ...m, unconfirmed: true } : m) };
		});
		pendingQueue.trackSend('session-1', echo, unconfirmed);
		state = { ...state, queuedMessages: [echo], localSendIntent: { sessionId: 'session-1', revision: 1, commandIds: [b] } };

		handlers.handleMessage({ type: 'error', session_id: 'session-1', client_message_id: b, maybe_applied: true,
			offer_fork: true, message: 'The worker that runs this session is offline (no answer in time).' });
		expect(unconfirmed).toHaveBeenCalledTimes(1);
		expect(state.queuedMessages).toEqual([{ ...echo, unconfirmed: true }]);
		expect(pendingQueue.reconcile('session-1', state.queuedMessages)).toEqual([{ ...echo, unconfirmed: true }]);
		expect(feedController.retractOptimisticSend).not.toHaveBeenCalled();
		expect(state.pendingRestorePrompt).toBeNull();
		expect(pendingQueue.takeWithdrawnDraft('session-1')).toBeNull();
		expect(state.error ?? '').not.toContain('Message not sent');
		expect(state.localSendIntent?.commandIds).toEqual([b]);

		// The owner's snapshot shows it queued: it applies, and confirms the send.
		handlers.handleMessage(frame([{ id: 'turn-b', content: 'B words', client_message_id: b }]));
		expect(pendingIds()).toEqual(['turn-b']);
		expect(state.queuedMessages[0].unconfirmed).toBeFalsy();
		vi.advanceTimersByTime(10_000);
		expect(unconfirmed).toHaveBeenCalledTimes(1);
		vi.useRealTimers();
	});

	it('keeps an idle send the owner may have taken on the transcript, without restoring it', () => {
		vi.mocked(feedController.retractOptimisticSend).mockClear();
		const sent = { id: 'user-123', role: 'user' as const, content: 'maybe running', commandId: 'client-idle' };
		pendingQueue.trackSend('session-1', { id: sent.id, clientMessageId: 'client-idle', content: sent.content, queuedAt: 1 });
		state = { ...state, messages: [sent], queuedMessages: [], isStreaming: true, optimisticStreaming: true,
			liveTurnId: null, streamStartTime: 123 };
		handlers.handleMessage({ type: 'error', session_id: 'session-1', client_message_id: 'client-idle', maybe_applied: true,
			offer_fork: true, message: 'The worker that runs this session is offline (no answer in time).' });
		expect(state.messages).toEqual([sent]);
		expect(state.isStreaming).toBe(true);
		expect(state.optimisticStreaming).toBe(true);
		expect(state.pendingRestorePrompt).toBeNull();
		expect(pendingQueue.takeWithdrawnDraft('session-1')).toBeNull();
		expect(state.error).toBe(SEND_MAYBE_APPLIED_MESSAGE);
		expect(feedController.retractOptimisticSend).not.toHaveBeenCalled();
	});

	it('uses the removal verdict durable id to suppress a delayed pre-receipt snapshot', () => {
		const entry = { id: 'client-a', clientMessageId: 'client-a', content: 'sent', queuedAt: 1 };
		pendingQueue.requestRemoval('session-1', entry);
		handlers.handleMessage({ type: 'queued_message_removal', session_id: 'session-1',
			message_id: 'turn-q', client_message_id: 'client-a', verdict: 'already_delivered' });
		handlers.handleMessage(frame([{ id: 'turn-q', content: 'sent', client_message_id: 'client-a' }]));
		expect(state.queuedMessages).toEqual([]);
	});

	it.each(['session_created', 'start'])('keeps draft ownership after authenticated %s adoption', type => {
		const entry = { id: 'user-b', clientMessageId: 'client-b', content: 'adopted B', queuedAt: 1 };
		state = { ...state, sessionId: null, messages: [{ id: entry.id, role: 'user', content: entry.content, commandId: entry.clientMessageId }] };
		pendingQueue.trackSend(null, entry);
		// Another New Chat command must not be adopted with this request.
		pendingQueue.trackSend(null, { id: 'user-c', clientMessageId: 'client-c', content: 'still New Chat C', queuedAt: 2 });
		deps.internal.awaitingNewSession = true;
		deps.internal.pendingRequestId = 'request-b';
		handlers.handleMessage({ type, session_id: 'session-1', request_id: 'foreign-request' });
		expect(state.sessionId).toBeNull();
		handlers.handleMessage({ type, session_id: 'session-1', request_id: 'request-b' });
		expect(state.sessionId).toBe('session-1');
		state = { ...state, sessionId: 'session-2', messages: [], pendingRestorePrompt: 's2 recovery' };
		handlers.handleMessage({ type: 'error', session_id: null, client_message_id: entry.clientMessageId, message: 'Missing agent' });
		expect(state.pendingRestorePrompt).toBe('s2 recovery');
		expect(pendingQueue.takeWithdrawnDraft('session-1')).toBe('adopted B');
		expect(pendingQueue.takeWithdrawnDraft('session-2')).toBeNull();
		handlers.handleMessage({ type: 'error', session_id: 'session-1', client_message_id: 'client-c', message: 'Missing agent' });
		expect(pendingQueue.takeKeptWords()[0]?.doc).toContain('still New Chat C');
		expect(pendingQueue.takeWithdrawnDraft('session-1')).toBeNull();
	});

	it('a legacy unknown verdict clears the orphan with an honest recovery notice', () => {
		const entry = { id: 'client-a', clientMessageId: 'client-a', content: 'recover', queuedAt: 1 };
		state = { ...state, queuedMessages: [entry] };
		pendingQueue.requestRemoval('session-1', entry);
		handlers.handleMessage({ type: 'queued_message_removal', session_id: 'session-1', client_message_id: 'client-a', verdict: 'not_found' });
		expect(state.queuedMessages).toEqual([]);
		expect(state.pendingRestorePrompt).toBe('recover');
		expect(state.error).toContain('check the conversation');
	});

	it('an unreachable executor retains the message with actionable controls', () => {
		const entry = { id: 'client-a', clientMessageId: 'client-a', content: 'recover', queuedAt: 1 };
		pendingQueue.requestRemoval('session-1', entry);
		state = { ...state, queuedMessages: [{ ...entry, status: 'cancelling' }] };
		handlers.handleMessage({ type: 'queued_message_removal', session_id: 'session-1', client_message_id: 'client-a', verdict: 'unavailable', message: "Can't reach the worker running this chat." });
		expect(state.queuedMessages[0].status).toBeUndefined();
		expect(state.error).toContain("Can't reach");
		expect(state.pendingRestorePrompt).toBeNull();
	});

	it('does not resurrect a bubble the transcript already answered', () => {
		handlers.handleMessage(frame([{ id: 'turn-q', content: 'steer me' }]));
		// The steer is absorbed: the SSE feed reports the user message on the LIVE
		// turn's id, and the pump broadcasts the cleared queue.
		pendingQueue.noteDelivered('session-1', 'steer me', 'turn-live');
		handlers.handleMessage(frame([]));
		expect(pendingIds()).toEqual([]);
		// A snapshot taken BEFORE the absorb arrives last — this is the stuck bubble.
		handlers.handleMessage(frame([{ id: 'turn-q', content: 'steer me' }]));
		expect(pendingIds()).toEqual([]);
	});

	it('shows a row the server put back after an interrupt', () => {
		handlers.handleMessage(frame([{ id: 'turn-q', content: 'steer me' }]));
		pendingQueue.noteDelivered('session-1', 'steer me', 'turn-live');
		handlers.handleMessage(frame([]));
		// Re-queued as a fresh turn row because the turn that swallowed it was
		// interrupted. Same text, new row — it must render.
		handlers.handleMessage(frame([{ id: 'turn-q2', content: 'steer me' }]));
		expect(pendingIds()).toEqual(['turn-q2']);
	});

	it('keeps a cancelling chip until the server withdrawal verdict, then restores the draft', () => {
		const entry = { id: 'client-a', clientMessageId: 'client-a', content: 'nope', queuedAt: 1 };
		pendingQueue.noteOptimistic('session-1', entry.id);
		pendingQueue.requestRemoval('session-1', entry);
		handlers.handleMessage(frame([])); // queue clearing must not hide a pending verdict
		expect(pendingIds()).toEqual(['client-a']);
		expect(state.queuedMessages[0].status).toBe('cancelling');
		expect(state.pendingRestorePrompt).toBeNull();
		handlers.handleMessage({
			type: 'queued_message_removal', session_id: 'session-1',
			message_id: 'turn-q', client_message_id: 'client-a', verdict: 'withdrawn',
		});
		expect(pendingIds()).toHaveLength(0);
		expect(state.pendingRestorePrompt).toBe('nope');
		expect(deps.wsSend).not.toHaveBeenCalled();
	});

	// Review round 6 S3: a withdrawn send leaves the run, so the feed re-checks
	// whether anything this page sent may still start a turn ("working").
	it('has the feed settle the page once a withdrawal verdict retires a send', () => {
		const entry = { id: 'client-a', clientMessageId: 'client-a', content: 'nope', queuedAt: 1 };
		state = { ...state, localSendIntent: { sessionId: 'session-1', revision: 1, commandIds: ['client-a'] } };
		pendingQueue.noteOptimistic('session-1', entry.id);
		pendingQueue.requestRemoval('session-1', entry);
		(feedController.settleRetiredSends as ReturnType<typeof vi.fn>).mockClear();
		handlers.handleMessage({ type: 'queued_message_removal', session_id: 'session-1',
			message_id: 'turn-q', client_message_id: 'client-a', verdict: 'withdrawn' });
		expect(state.localSendIntent?.commandIds).toEqual([]);
		expect(feedController.settleRetiredSends).toHaveBeenCalledWith('session-1');
	});
});
