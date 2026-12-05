import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { createMessageSender, pendingSendReason, type MessageSenderDeps } from './message-sender';
import { reloadBlockers } from '$lib/services/app-update';
import type { ActiveSessionState } from '../active-session';
import { createMessageHandlers, type InternalMutableState, type MessageHandlerDeps } from './ws-message-handlers';
import { reopenWorktree } from '$lib/api/git';
import { api } from '$lib/api/client';
import { ATTACHMENTS_NEED_RUNS_ON } from '$lib/components/chat/attach-disable';
import { pendingQueue } from './pending-queue';
import { STOP_TURN_NOT_NAMED, createNotSentHold, stopRecoveryAppliesToTurn } from '$lib/utils/not-sent-hold';
import { feedController } from './v2/feed-controller';
import { createSessionSwitcher } from './session-switcher';
import { restoreMessageDocument } from '$lib/components/chat/tiptap/serialization';

const feed = vi.hoisted(() => ({ onEvent: null as ((event: Record<string, unknown>) => void) | null }));
// Navigation reads session-list metadata, not the real active-session singleton.
vi.mock('../app-data.svelte', () => ({ appData: { current: { sessions: [] } } }));
vi.mock('./v2/sse-feed', () => ({
	createSseFeed: (_sessionId: string, opts: { onEvent: (event: Record<string, unknown>) => void }) => {
		feed.onEvent = opts.onEvent;
		return { running: true, lastSeq: 0, epoch: null, revive: vi.fn(), stop: vi.fn() };
	},
}));
import { getPersistedDeviceIntent, setPersistedDeviceIntent } from '../worker-selection';
import { composerPreferences } from '../composer-preferences';
import { takeSentEffortPin } from './sent-effort-pin';
const voice = vi.hoisted(() => ({
	isCallActiveFor: vi.fn((_sessionId: string) => false),
	sendVoiceText: vi.fn((_owner: string, _text: string, _uploads?: unknown): boolean | Promise<boolean> => true),
}));
vi.mock('$lib/services/voiceCall', () => voice);
const context = vi.hoisted(() => ({ persistVoiceContext: vi.fn(async () => {}), voiceContextFor: vi.fn(() => ({})) }));
vi.mock('$lib/services/voiceExecutionContext', () => context);

// message-sender pulls these from $lib/api/git at module load. Only reopenWorktree
// is exercised here (the best-effort reopen for cleaned-up worktree sessions); the
// rest are stubbed so the import binding resolves.
vi.mock('$lib/api/git', () => ({
	reopenWorktree: vi.fn(async () => {}),
	generateBranchName: vi.fn(async () => ({ branch_name: 'auto/x' })),
	generateBranchNameLocal: vi.fn(() => 'auto/x'),
}));

const apiMocks = vi.hoisted(() => ({
	post: vi.fn(),
}));

vi.mock('$lib/api/client', () => ({
	api: {
		post: apiMocks.post,
		get: vi.fn(),
		put: vi.fn(),
		delete: vi.fn(),
	},
}));

/**
 * Regression tests for the "work in main" worktree bug.
 *
 * A worktree-intended NEW session (worktreeIntent 'worktree', no sessionId yet)
 * must never fall through to the plain WS query path — that path carries no
 * worktree_id, so the backend would create the session in the project's MAIN
 * checkout. This happens if a second send slips in while autoCreateWorktree is
 * still running (e.g. the user presses Enter during the multi-second auto-name
 * step).
 */

function baseState(overrides: Partial<ActiveSessionState> = {}): ActiveSessionState {
	return {
		sessionId: null,
		title: 'New Chat',
		profile: 'claude-code',
		project: 'proj-1',
		projectV2Id: null,
		messages: [],
		queuedMessages: [],
		pendingPeerMessages: [],
		isStreaming: false,
		worktreeIntent: 'local',
		worktreeId: null,
		worktreeBranch: '',
		worktreeBaseBranch: 'main',
		worktreeMode: 'new',
		worktreeCreateNewBranch: false,
		selectedWorktreeBranch: null,
		isCreatingWorktree: false,
		worktreeDeleted: false,
		worktreeError: null,
		error: null,
		// Anything the tested paths don't read can stay loose.
		...overrides,
	} as unknown as ActiveSessionState;
}

function makeDeps(initial: ActiveSessionState) {
	let state = initial;
	const update = (fn: (s: ActiveSessionState) => ActiveSessionState) => { state = fn(state); };
	const getState = () => state;

	const internal: InternalMutableState = {
		pendingTools: new Set<string>(),
		awaitingNewSession: false,
		pendingRequestId: null,
		stopRequestedBeforeSession: false,
		worktreeCreationGeneration: 0,
		worktreeCreateAbort: null,
	};

	const wsConn = {
		isConnected: vi.fn(() => true),
		connect: vi.fn(),
		send: vi.fn((_data: Record<string, unknown>) => true),
		resetReconnectAttempts: vi.fn(),
	};

	const autoCreateWorktree = vi.fn(async () => true);
	const createWorktree = vi.fn(async (): Promise<string | null> => null);
	const innerSendMessage = vi.fn(async () => true);

	let stopTimer: ReturnType<typeof setTimeout> | null = null;
	const deps: MessageSenderDeps = {
		update,
		getState,
		internal,
		wsConn,
		sessionEphemeralCache: { remove: vi.fn() },
		appData: { loadSessions: vi.fn(), loadApiUserSessions: vi.fn() },
		persistSession: vi.fn(),
		stopTimeout: { get: () => stopTimer, set: vi.fn(timer => { stopTimer = timer; }) },
		getActiveSession: () => ({
			sendMessage: innerSendMessage,
			createWorktree,
			autoCreateWorktree,
		}),
	};

	return { deps, wsConn, getState, internal, autoCreateWorktree, createWorktree };
}

describe('compact first send', () => {
	beforeEach(() => sessionStorage.clear());

	it('keeps the draft and rejects an older server response without queued_turn_id', async () => {
		const { deps, getState } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
		apiMocks.post.mockResolvedValueOnce({ turn_id: 'only-compact', session_id: 's1' });
		await expect(createMessageSender(deps).sendMessage('must not disappear', { compactFirst: true }))
			.rejects.toThrow('needs an update');
		expect(getState().queuedMessages).toEqual([]);
		expect(getState().messages).toEqual([]);
	});

	it('reuses an ambiguous request id on retry, including a new sender after reload', async () => {
		const state = baseState({ sessionId: 'retry-chat', title: 'Old chat' });
		apiMocks.post.mockRejectedValueOnce(new Error('Timeout after the worker may have accepted it'));
		const first = makeDeps(state);
		// Ambiguous, not refused: it stays an unconfirmed chip (review round 6 S5).
		expect(await createMessageSender(first.deps).sendMessage('send once', { compactFirst: true })).toBe(true);
		expect(first.getState().queuedMessages).toEqual([expect.objectContaining({ content: 'send once', unconfirmed: true })]);
		const firstId = apiMocks.post.mock.calls.at(-1)![1].then_send.client_message_id;
		const retry = makeDeps(state);
		apiMocks.post.mockResolvedValueOnce({ turn_id: 'c', queued_turn_id: 'q', session_id: 'retry-chat' });
		const sender = createMessageSender(retry.deps);
		await sender.sendMessage('send once', { compactFirst: true });
		expect(apiMocks.post.mock.calls.at(-1)![1].then_send.client_message_id).toBe(firstId);
		apiMocks.post.mockResolvedValueOnce({ turn_id: 'new-c', queued_turn_id: 'new-q', session_id: 'retry-chat' });
		await sender.sendMessage('send once', { compactFirst: true });
		expect(apiMocks.post.mock.calls.at(-1)![1].then_send.client_message_id).not.toBe(firstId);
	});

	it('clears an ambiguous compact id after a successful normal send', async () => {
		const { deps } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
		const sender = createMessageSender(deps);
		apiMocks.post.mockRejectedValueOnce(new Error('offline'));
		expect(await sender.sendMessage('continue', { compactFirst: true })).toBe(true);
		expect(sessionStorage.getItem('compact-first-retry:s1')).not.toBeNull();
		expect(await sender.sendMessage('normal message')).toBe(true);
		expect(sessionStorage.getItem('compact-first-retry:s1')).toBeNull();
	});

	it('a new remote-only chat sends its chips only to a picked worker', async () => {
		// Chips staged before the project was picked travel to the worker that
		// runs the chat; with no worker picked there is nowhere to send them.
		const picked = makeDeps(baseState({ sessionId: null, project: '', projectV2Id: 'pv2-remote', deviceIntent: { id: 'runner-1', name: 'Runner' } }));
		await createMessageSender(picked.deps).sendMessage('look', { pendingUploadPaths: ['/workspace/chat-uploads/a.png'] });
		expect(picked.wsConn.send.mock.calls[0][0]).toMatchObject({ upload_paths: ['/workspace/chat-uploads/a.png'], target_instance_id: 'runner-1' });
		// With no worker picked, the send is refused before anything goes out or
		// is spent: never sent without its attachment (review round 2 S3).
		const unpicked = makeDeps(baseState({ sessionId: null, project: '', projectV2Id: 'pv2-remote', messages: [] }));
		expect(await createMessageSender(unpicked.deps).sendMessage('look', { pendingUploadPaths: ['/workspace/chat-uploads/a.png'] })).toBe(false);
		expect(unpicked.wsConn.send).not.toHaveBeenCalled();
		expect(unpicked.getState().error).toBe(ATTACHMENTS_NEED_RUNS_ON);
		expect(unpicked.getState().messages).toEqual([]);
		// The owner then picks the worker: the same draft goes, chips and all.
		unpicked.getState().deviceIntent = { id: 'runner-1', name: 'Runner' } as any;
		expect(await createMessageSender(unpicked.deps).sendMessage('look', { pendingUploadPaths: ['/workspace/chat-uploads/a.png'] })).toBe(true);
		expect(unpicked.wsConn.send.mock.calls[0][0]).toMatchObject({ upload_paths: ['/workspace/chat-uploads/a.png'], target_instance_id: 'runner-1' });
	});

	it('a draft naming only the shared id of a project this worker has sends its chips here', async () => {
		// "Set up & send" put the project here and reloaded the catalog; the
		// draft still names only the shared id. Nothing to refuse.
		const after = makeDeps(baseState({ sessionId: null, project: '', projectV2Id: 'pv2-setup', messages: [] }));
		const catalog = [{ project_v2_id: 'pv2-setup', local_project_id: 'setup-here' }];
		(after.deps.appData as any).current = { sessions: [], clusterProjects: catalog };
		expect(await createMessageSender(after.deps).sendMessage('look', { pendingUploadPaths: ['/workspace/chat-uploads/a.png'] })).toBe(true);
		expect(after.wsConn.send.mock.calls[0][0]).toMatchObject({ project_v2_id: 'pv2-setup', upload_paths: ['/workspace/chat-uploads/a.png'] });
		expect(after.getState().error).toBeNull();
		// The catalog says no checkout here: refused.
		const remote = makeDeps(baseState({ sessionId: null, project: '', projectV2Id: 'pv2-setup', messages: [] }));
		(remote.deps.appData as any).current = { sessions: [], clusterProjects: [{ project_v2_id: 'pv2-setup', local_project_id: null }] };
		expect(await createMessageSender(remote.deps).sendMessage('look', { pendingUploadPaths: ['/workspace/chat-uploads/a.png'] })).toBe(false);
		expect(remote.wsConn.send).not.toHaveBeenCalled();
		expect(remote.getState().error).toBe(ATTACHMENTS_NEED_RUNS_ON);
	});

	it('does not reuse a refused draft id after its text or attachments change', async () => {
		const { deps } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
		const sender = createMessageSender(deps);
		apiMocks.post.mockRejectedValueOnce(new Error('offline'));
		expect(await sender.sendMessage('old text', { compactFirst: true })).toBe(true);
		const oldId = apiMocks.post.mock.calls.at(-1)![1].then_send.client_message_id;
		apiMocks.post.mockResolvedValueOnce({ turn_id: null, queued_turn_id: 'held-1', held: true, session_id: 's1' });
		expect(await sender.sendMessage('new text', { compactFirst: true, pendingUploadPaths: ['/uploads/new.png'] })).toBe(true);
		expect(apiMocks.post.mock.calls.at(-1)![1].then_send.client_message_id).not.toBe(oldId);
	});

	it('carries explicit restored chip identities through normal and compact-first sends', async () => {
        const refs = [{ owner_id: 'owner', event_id: 'sent-event', index: 0, path: '/project/uploads/photo.png' }];
        const normal = makeDeps(baseState({ sessionId: 'existing', title: 'Existing' }));
        await createMessageSender(normal.deps).sendMessage('read the restored file', { pendingUploadReferences: refs });
        expect(normal.wsConn.send.mock.calls[0][0].upload_references).toEqual(refs);
        expect(normal.wsConn.send.mock.calls[0][0].upload_paths).toBeUndefined();
        const compact = makeDeps(baseState({ sessionId: 'existing', title: 'Existing' }));
        apiMocks.post.mockResolvedValueOnce({ turn_id: 'c', queued_turn_id: 'q', session_id: 'existing' });
        await createMessageSender(compact.deps).sendMessage('read the restored file', { compactFirst: true, pendingUploadReferences: refs });
        expect(apiMocks.post.mock.calls.at(-1)![1].then_send.upload_references).toEqual(refs);
    });

	it('shows a resent chip that only has a restored reference in the optimistic bubble', async () => {
		const path = '/uploads/staged/report.pdf';
		const reference = { owner_id: 'worker-1', event_id: 'evt-1', index: 0, path };
		const test = makeDeps(baseState({ sessionId: 'sess-1' }));
		expect(await createMessageSender(test.deps).sendMessage(`Read @${path}`, { pendingUploadReferences: [reference] })).toBe(true);
		expect(test.getState().messages.at(-1)!.metadata).toEqual({ upload_paths: [path] });
	});

	it('posts the exact normal query payload and uses only a queued optimistic echo', async () => {
		const settings = { sessionId: 'compact-chat', title: 'Old chat', modelOverride: 'sonnet',
			effortLevelOverride: 'high', permissionModeOverride: 'default', fastMode: false };
		const normal = makeDeps(baseState(settings));
		await createMessageSender(normal.deps).sendMessage('read my file', { pendingUploadPaths: ['/uploads/a.png'] });
		const expected = normal.wsConn.send.mock.calls[0][0];
		const compact = makeDeps(baseState(settings));
		apiMocks.post.mockResolvedValueOnce({ turn_id: 'c', queued_turn_id: 'q', session_id: 'compact-chat' });
		expect(await createMessageSender(compact.deps).sendMessage('read my file', {
			compactFirst: true, pendingUploadPaths: ['/uploads/a.png'],
		})).toBe(true);
		expect(compact.wsConn.send).not.toHaveBeenCalled();
		const [path, body] = apiMocks.post.mock.calls.at(-1)!;
		expect(path).toBe('/sessions/compact-chat/compact');
		expect(body.then_send).toEqual({ ...expected, client_message_id: expect.stringMatching(/^client-/) });
		expect(compact.getState().messages).toHaveLength(0);
		expect(compact.getState().queuedMessages).toEqual([expect.objectContaining({ content: 'read my file' })]);
	});

	it('rejects and removes its echo on an HTTP refusal so the composer restores the draft', async () => {
		const { deps, getState, wsConn } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
		// The API client's refusal: an HTTP status with the worker's reason.
		apiMocks.post.mockRejectedValueOnce({ detail: 'No capable device online', status: 409, body: null });
		await expect(createMessageSender(deps).sendMessage('keep this', { compactFirst: true }))
			.rejects.toMatchObject({ detail: 'No capable device online', status: 409 });
		expect(getState().queuedMessages).toEqual([]);
		expect(getState().messages).toEqual([]);
		expect(wsConn.send).not.toHaveBeenCalled();
	});
});

describe('a send in flight holds off an update reload (#711)', () => {
	// The guard lives here, not in a composer: nothing is mounted in this file,
	// which is what a composer that unmounted mid-send leaves behind.
	it('blocks a reload until the send settles', async () => {
		const { deps } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
		let settle!: (value: unknown) => void;
		apiMocks.post.mockImplementationOnce(() => new Promise((resolve) => { settle = resolve; }));
		expect(reloadBlockers()).not.toContain('message-sending');
		const sending = createMessageSender(deps).sendMessage('hold on', { compactFirst: true });
		expect(reloadBlockers()).toContain('message-sending');
		settle({ turn_id: 'c', queued_turn_id: 'q', session_id: 's1' });
		expect(await sending).toBe(true);
		expect(reloadBlockers()).not.toContain('message-sending');
	});

	it('a refused send releases the guard too', async () => {
		const { deps } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
		apiMocks.post.mockRejectedValueOnce({ detail: 'No capable device online', status: 409, body: null });
		const sending = createMessageSender(deps).sendMessage('refused', { compactFirst: true });
		expect(reloadBlockers()).toContain('message-sending');
		await expect(sending).rejects.toMatchObject({ status: 409 });
		expect(reloadBlockers()).not.toContain('message-sending');
	});

	it('counts overlapping sends until the last one settles', async () => {
		const { deps } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
		const sender = createMessageSender(deps);
		const settles: Array<(value: unknown) => void> = [];
		apiMocks.post.mockImplementation(() => new Promise((resolve) => { settles.push(resolve); }));
		try {
			const first = sender.sendMessage('one', { compactFirst: true });
			const second = sender.sendMessage('two', { compactFirst: true });
			// The second waits for the first's admission (#1444), and still counts.
			await vi.waitFor(() => expect(settles).toHaveLength(1));
			settles[0]({ turn_id: 'c1', queued_turn_id: 'q1', session_id: 's1' });
			await first;
			expect(reloadBlockers()).toContain('message-sending');
			await vi.waitFor(() => expect(settles).toHaveLength(2));
			settles[1]({ turn_id: 'c2', queued_turn_id: 'q2', session_id: 's1' });
			await second;
			expect(reloadBlockers()).not.toContain('message-sending');
		} finally {
			apiMocks.post.mockReset();
		}
	});
});

describe('remembered permission on first send', () => {
	it.each([
		{}, { deviceIntent: { id: 'runner-1', name: 'Runner' } },
		{ worktreeIntent: 'worktree' as const, worktreeMode: 'existing' as const, worktreeId: 'wt-1' },
	])('carries the explicit preference through session creation (%j)', async (selection) => {
		composerPreferences.set('permissionMode', 'bypassPermissions');
		const { deps, wsConn } = makeDeps(baseState({ ...selection, permissionModeOverride: composerPreferences.current.permissionMode }));
		const originalActive = deps.getActiveSession();
		let sender: ReturnType<typeof createMessageSender>;
		deps.getActiveSession = () => ({ ...originalActive, sendMessage: (...args) => sender.sendMessage(...args) });
		sender = createMessageSender(deps);
		expect(await sender.sendMessage('hello')).toBe(true);
		expect(wsConn.send).toHaveBeenCalledWith(expect.objectContaining({
			type: 'query', overrides: expect.objectContaining({ permission_mode: 'bypassPermissions' }),
		}));
	});
});

describe('new-chat recovery isolation', () => {
	beforeEach(() => pendingQueue.reset(null, true));
	it.each([
		{ origin: null, destination: null },
		{ origin: null, destination: 's2' },
		{ origin: null, destination: 'unadopted-session' },
		{ origin: 's1', destination: null },
		{ origin: 's1', destination: 's2' },
	])('keeps a delayed $destination refusal for $origin in its own composer', async ({ origin, destination }) => {
		const test = makeDeps(baseState({ sessionId: origin, title: origin ? 'Old chat' : 'New Chat' }));
		feedController.attach({ update: test.deps.update, getState: test.getState,
			requestPendingQuestions: vi.fn(), requestPendingPermissions: vi.fn(), resolveInteractionByRequestId: vi.fn() });
		const switcher = createSessionSwitcher({ update: test.deps.update, getState: test.getState,
			internal: test.internal, wsSend: test.wsConn.send,
			sessionEphemeralCache: { save: vi.fn(), restore: () => null }, onPersistTimerChanged: vi.fn() });
		try {
			expect(await createMessageSender(test.deps).sendMessage('recover B in its own composer')).toBe(true);
			const query = test.wsConn.send.mock.calls.find(([m]) => m.type === 'query')![0];
			await switcher.switchSession('s2');
			test.deps.update(s => ({ ...s, draft: 's2 draft', pendingRestorePrompt: 's2 recovery' }));
			createMessageHandlers(test.deps as unknown as MessageHandlerDeps).handleMessage({ type: 'error',
				session_id: destination, client_message_id: query.client_message_id, message: 'Missing agent' });
			expect(test.getState().sessionId).toBe('s2');
			expect(test.getState().draft).toBe('s2 draft');
			expect(test.getState().pendingRestorePrompt).toBe('s2 recovery');
			expect(pendingQueue.takeWithdrawnDraft('s2')).toBeNull();
			if (origin) await switcher.switchSession(origin);
			else switcher.newChat();
			expect(test.getState().pendingRestorePrompt).toBe('recover B in its own composer');
			expect(pendingQueue.takeWithdrawnDraft(origin)).toBeNull();
		} finally { feedController.stop(); feedController.invalidate(); pendingQueue.reset(null, true); }
	});
	it('does not carry a delivered first send through a later refusal and retry', async () => {
		const first = makeDeps(baseState());
		expect(await createMessageSender(first.deps).sendMessage('already delivered A')).toBe(true);
		const a = first.wsConn.send.mock.calls.find(([m]) => m.type === 'query')![0];
		// The first command was sent before s1 existed; admission/receipt name s1.
		first.deps.update(s => ({ ...s, sessionId: 's1' }));
		pendingQueue.acknowledgeSend('s1', a.client_message_id as string);
		pendingQueue.noteDelivered('s1', 'already delivered A', 'turn-a', true, a.client_message_id as string);
		const second = makeDeps(baseState());
		const sender = createMessageSender(second.deps);
		expect(await sender.sendMessage('recover B')).toBe(true);
		const b = second.wsConn.send.mock.calls.find(([m]) => m.type === 'query')![0];
		createMessageHandlers(second.deps as unknown as MessageHandlerDeps).handleMessage({ type: 'error',
			client_message_id: b.client_message_id, message: 'Missing agent' });
		expect(second.getState().pendingRestorePrompt).toBe('recover B');
		expect(second.getState().queuedMessages).toEqual([]);
		expect(second.getState().messages).toEqual([]);
		second.deps.update(s => ({ ...s, pendingRestorePrompt: null }));
		expect(await sender.sendMessage('recover B')).toBe(true);
		second.deps.update(s => ({ ...s, sessionId: 's2' }));
		expect(pendingQueue.reconcile('s2', second.getState().queuedMessages)).toEqual([]);
		expect(pendingQueue.reconcile(null, [])).toEqual([]);
	});
});

describe('background idle send refusals', () => {
	it('keeps the command draft without a feed/cache and restores only its owning composer', async () => {
		const { deps, wsConn, getState } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
		expect(await createMessageSender(deps).sendMessage('recover while away')).toBe(true);
		const query = wsConn.send.mock.calls.find(([m]) => (m as any)?.type === 'query')![0] as any;
		deps.update(s => ({ ...s, sessionId: 's2', messages: [], pendingRestorePrompt: 's2 draft' }));
		createMessageHandlers(deps as unknown as MessageHandlerDeps).handleMessage({ type: 'error', session_id: 's1',
			client_message_id: query.client_message_id, message: 'Missing agent' });
		expect(getState().pendingRestorePrompt).toBe('s2 draft');
		expect(pendingQueue.takeWithdrawnDraft('s2')).toBeNull();
		expect(pendingQueue.takeWithdrawnDraft('s1')).toBe('recover while away');
	});
});

describe('transport rollback through the real feed controller', () => {
	beforeEach(() => {
		vi.useFakeTimers();
		pendingQueue.reset(null, true);
	});
	afterEach(() => {
		feedController.stop();
		feedController.invalidate();
		pendingQueue.reset(null, true);
		vi.clearAllTimers();
		vi.useRealTimers();
	});

	it.each([false, true])('does not re-adopt a failed idle send on a scheduled fold (seeded before failure: %s)', async (seedBeforeFailure) => {
		const test = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
		feedController.attach({ update: test.deps.update, getState: test.getState,
			requestPendingQuestions: vi.fn(), requestPendingPermissions: vi.fn(), resolveInteractionByRequestId: vi.fn() });
		feedController.start('s1');
		feed.onEvent!({ type: 'caught_up', seq: 0 });
		feed.onEvent!({ type: 'interaction.expired', id: 'expiry', seq: 1, session_id: 's1', request_id: 'absent' });
		test.wsConn.send.mockImplementation(data => {
			if (data.type === 'query') {
				if (seedBeforeFailure) feed.onEvent!({ type: 'caught_up', seq: 1 });
				return false;
			}
			return true;
		});
		expect(await createMessageSender(test.deps).sendMessage('keep this draft')).toBe(false);
		expect(test.getState().error).toBe('Connection lost before the message was sent. Please try again.');
		expect(test.getState().isStreaming).toBe(false);
		expect(test.getState().optimisticStreaming).toBe(false);
		vi.advanceTimersByTime(250);
		expect(test.getState().isStreaming).toBe(false);
		expect(test.getState().optimisticStreaming).toBe(false);
		expect(test.getState().messages).toEqual([]);
		feed.onEvent!({ type: 'caught_up', seq: 1 });
		feedController.stop();
		feedController.start('s1');
		expect(test.getState().messages).toEqual([]);
		expect(test.getState().isStreaming).toBe(false);
	});
});

describe('remembered worker on send', () => {
	it('sends to the remembered worker, consumes the active intent but keeps the default', async () => {
		const pick = { id: 'runner-1', name: 'ServerWorker' };
		setPersistedDeviceIntent(pick);
		const { deps, wsConn, getState } = makeDeps(baseState({ deviceIntent: getPersistedDeviceIntent() }));
		try {
			expect(await createMessageSender(deps).sendMessage('hello worker')).toBe(true);
			expect(wsConn.send).toHaveBeenCalledWith(expect.objectContaining({ type: 'query', target_instance_id: pick.id }));
			expect(deps.sessionEphemeralCache.remove).toHaveBeenCalledWith('__new_chat__');
			expect(getState().deviceIntent).toBeNull();
			expect(getPersistedDeviceIntent()).toEqual(pick);
		} finally {
			setPersistedDeviceIntent(null);
		}
	});
});

describe('message-sender voice ownership', () => {
	it('releases a never-settling context save after ten seconds without sending', async () => {
		vi.useFakeTimers();
		try {
			voice.isCallActiveFor.mockReturnValueOnce(true);
			context.persistVoiceContext.mockReturnValueOnce(new Promise<void>(() => {}));
			const { deps, wsConn, getState } = makeDeps(baseState({ sessionId: 'owner' }));
			const priorCalls = voice.sendVoiceText.mock.calls.length;
			const settled = vi.fn();
			const attempt = createMessageSender(deps).sendMessage('Keep this');
			void attempt.then(settled);
			expect(pendingSendReason()).toBe('message-sending');
			await vi.advanceTimersByTimeAsync(9_999);
			expect(settled).not.toHaveBeenCalled();
			await vi.advanceTimersByTimeAsync(1);
			expect(settled).toHaveBeenCalledExactlyOnceWith(false);
			expect(await attempt).toBe(false);
			expect(getState().error).toBe('Could not save voice execution settings. Your message has been kept.');
			expect(pendingSendReason()).toBeNull();
			expect(voice.sendVoiceText.mock.calls).toHaveLength(priorCalls);
			expect(wsConn.send).not.toHaveBeenCalled();
		} finally { vi.useRealTimers(); }
	});
	it.each(['resolve', 'reject'] as const)('does not send after a timed-out context save later %ss', async (lateResult) => {
		vi.useFakeTimers();
		try {
			let resolve!: () => void;
			let reject!: (error: Error) => void;
			voice.isCallActiveFor.mockReturnValueOnce(true);
			context.persistVoiceContext.mockReturnValueOnce(new Promise<void>((ok, fail) => { resolve = ok; reject = fail; }));
			const { deps, wsConn, getState } = makeDeps(baseState({ sessionId: 'owner' }));
			const priorCalls = voice.sendVoiceText.mock.calls.length;
			const settled = vi.fn();
			const attempt = createMessageSender(deps).sendMessage('Do not send late');
			void attempt.then(settled);
			await vi.advanceTimersByTimeAsync(10_000);
			expect(settled).toHaveBeenCalledExactlyOnceWith(false);
			if (lateResult === 'resolve') resolve(); else reject(new Error('late failure'));
			await vi.advanceTimersByTimeAsync(0);
			expect(voice.sendVoiceText.mock.calls).toHaveLength(priorCalls);
			expect(wsConn.send).not.toHaveBeenCalled();
			expect(getState().error).toContain('Could not save voice execution settings');
		} finally { vi.useRealTimers(); }
	});
	it('admits a normal voice send and clears the context deadline', async () => {
		vi.useFakeTimers();
		try {
			voice.isCallActiveFor.mockReturnValueOnce(true);
			const { deps, getState } = makeDeps(baseState({ sessionId: 'owner' }));
			expect(await createMessageSender(deps).sendMessage('Send normally')).toBe(true);
			expect(voice.sendVoiceText).toHaveBeenLastCalledWith('owner', 'Send normally');
			expect(vi.getTimerCount()).toBe(0);
			await vi.advanceTimersByTimeAsync(10_000);
			expect(getState().error).toBeNull();
		} finally { vi.useRealTimers(); }
	});
	it('awaits streaming admission and retains the draft on an explicit rejection', async () => {
		voice.isCallActiveFor.mockReturnValueOnce(true);
		voice.sendVoiceText.mockRejectedValueOnce(new Error('This voice engine does not support text or attachments.'));
		const { deps, wsConn, getState } = makeDeps(baseState({ sessionId: 'owner' }));
		expect(await createMessageSender(deps).sendMessage('Read this', { pendingUploadPaths: ['/workspace/uploads/file.txt'] })).toBe(false);
		expect(getState().error).toContain('does not support');
		expect(wsConn.send).not.toHaveBeenCalled();
	});
	it('preserves attachment paths in the owning voice conversation', async () => {
		voice.isCallActiveFor.mockReturnValueOnce(true);
		const { deps, wsConn } = makeDeps(baseState({ sessionId: 'owner' }));
		expect(await createMessageSender(deps).sendMessage('Read @report.pdf', {
			pendingUploadPaths: ['/workspace/uploads/report.pdf'],
		})).toBe(true);
		// Structured, so the server can check them; the words stay the words.
		expect(voice.sendVoiceText).toHaveBeenLastCalledWith('owner', 'Read @report.pdf', { paths: ['/workspace/uploads/report.pdf'], references: undefined });
		expect(wsConn.send).not.toHaveBeenCalled();
	});
	it('keeps the draft when context persistence fails', async () => {
		voice.isCallActiveFor.mockReturnValueOnce(true);
		context.persistVoiceContext.mockRejectedValueOnce(new Error('offline'));
		const { deps, getState } = makeDeps(baseState({ sessionId: 'owner' }));
		const priorCalls = voice.sendVoiceText.mock.calls.length;
		expect(await createMessageSender(deps).sendMessage('Keep this')).toBe(false);
		expect(voice.sendVoiceText.mock.calls).toHaveLength(priorCalls);
		expect(getState().error).toContain('Could not save voice execution settings');
	});
	it('sends typed text to the call without a competing WS query', async () => {
		voice.isCallActiveFor.mockReturnValueOnce(true);
		const { deps, wsConn } = makeDeps(baseState({ sessionId: 'owner', mode: 'voice' }));
		expect(await createMessageSender(deps).sendMessage('Use this branch')).toBe(true);
		expect(voice.sendVoiceText).toHaveBeenCalledWith('owner', 'Use this branch');
		expect(wsConn.send).not.toHaveBeenCalled();
	});
	it('returns false while connecting so the composer restores its draft', async () => {
		voice.isCallActiveFor.mockReturnValueOnce(true);
		voice.sendVoiceText.mockReturnValueOnce(false);
		const { deps, wsConn, getState } = makeDeps(baseState({ sessionId: 'owner' }));
		expect(await createMessageSender(deps).sendMessage('Keep my draft')).toBe(false);
		expect(getState().error).toContain('Voice call is not ready');
		expect(wsConn.send).not.toHaveBeenCalled();
	});
});

describe('message-sender worktree send backstop', () => {
	it('suppresses the send to main when worktree creation is still in flight', async () => {
		// worktreeIntent worktree, no sessionId, but an optimistic message is already
		// present → autoCreateWorktree is mid-flight.
		const { deps, wsConn, getState } = makeDeps(baseState({
			worktreeIntent: 'worktree',
			sessionId: null,
			isCreatingWorktree: true,
			messages: [{ id: 'user-1', role: 'user', content: 'first' } as any],
		}));
		const sender = createMessageSender(deps);

		const result = await sender.sendMessage('second message while creating');

		expect(result).toBe(false);
		// CRITICAL: no WS query may be sent (that would run in main).
		const querySends = wsConn.send.mock.calls.filter(([m]) => (m as any)?.type === 'query');
		expect(querySends).toHaveLength(0);
		expect(getState().worktreeError).toMatch(/setting up the worktree/i);
	});

	it('routes a fresh worktree+auto first message to autoCreateWorktree (not main)', async () => {
		const { deps, wsConn, autoCreateWorktree } = makeDeps(baseState({
			worktreeIntent: 'worktree',
			sessionId: null,
			worktreeBranch: '',
			messages: [],
		}));
		const sender = createMessageSender(deps);

		const result = await sender.sendMessage('build me a thing');

		expect(result).toBe(true);
		expect(autoCreateWorktree).toHaveBeenCalledTimes(1);
		const querySends = wsConn.send.mock.calls.filter(([m]) => (m as any)?.type === 'query');
		expect(querySends).toHaveLength(0);
	});

	// #1636: a refused first worktree send must hand the text back to the
	// composer (false), never report it as sent.
	it.each([
		['the existing-worktree send', { worktreeMode: 'existing' as const, worktreeId: 'wt-1' }],
		['the staged-branch create', { worktreeBranch: 'live/1528-explicit' }],
		['the auto-named create', { worktreeBranch: '' }],
	])('reports a refusal of %s as not sent', async (_label, selection) => {
		const { deps, autoCreateWorktree, createWorktree } = makeDeps(baseState({
			worktreeIntent: 'worktree', sessionId: null, messages: [], ...selection,
		}));
		autoCreateWorktree.mockResolvedValueOnce(false);
		createWorktree.mockResolvedValueOnce(null);
		deps.getActiveSession = () => ({ sendMessage: vi.fn(async () => false), createWorktree, autoCreateWorktree });
		expect(await createMessageSender(deps).sendMessage('keep me')).toBe(false);
	});

	it('reports an existing-worktree send without a profile as refused, with the reason in the composer banner', async () => {
		const { deps, getState } = makeDeps(baseState({
			worktreeIntent: 'worktree', sessionId: null, messages: [], profile: '',
			worktreeMode: 'existing', worktreeId: 'wt-1',
		}));
		expect(await createMessageSender(deps).sendMessage('keep me')).toBe(false);
		expect(getState().worktreeError).toBe('Please select a profile');
	});

	it('counts a staged-branch create as sent when the user navigated away during it', async () => {
		const { deps, internal, createWorktree } = makeDeps(baseState({
			worktreeIntent: 'worktree', sessionId: null, messages: [], worktreeBranch: 'live/1528-explicit',
		}));
		createWorktree.mockImplementationOnce(async () => { internal.worktreeCreationGeneration++; return null; });
		expect(await createMessageSender(deps).sendMessage('mine')).toBe(true);
	});

	it('still sends a normal local first message over WS', async () => {
		const { deps, wsConn } = makeDeps(baseState({
			worktreeIntent: 'local',
			sessionId: null,
			messages: [],
		}));
		const sender = createMessageSender(deps);

		const result = await sender.sendMessage('hello local');

		expect(result).toBe(true);
		const querySends = wsConn.send.mock.calls.filter(([m]) => (m as any)?.type === 'query');
		expect(querySends).toHaveLength(1);
		expect((querySends[0][0] as any).worktree_id).toBeUndefined();
	});
});

describe('message-sender session mode', () => {
	it('stamps the lane on the query that creates the session', async () => {
		const { deps, wsConn } = makeDeps(baseState({
			sessionId: null,
			worktreeIntent: 'local',
			project: '',
			mode: 'chat',
		}));
		const sender = createMessageSender(deps);

		await sender.sendMessage('what is the weather');

		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		expect(frame.mode).toBe('chat');
	});

	it('omits the lane once the session row exists — the row already owns it', async () => {
		const { deps, wsConn } = makeDeps(baseState({
			sessionId: 'ses-1',
			worktreeIntent: 'local',
			mode: 'chat',
		}));
		const sender = createMessageSender(deps);

		await sender.sendMessage('follow-up');

		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		expect(frame.mode).toBeUndefined();
	});
});

describe('message-sender workspace folders', () => {
	it.each([{ ids: ['docs', 'api'] }, { ids: [] }])('sends the current folder list, including removal of all folders ($ids)', async ({ ids }) => {
		const { deps, wsConn } = makeDeps(baseState({ worktreeIntent: 'local', workspaceProjectIds: ids }));
		await createMessageSender(deps).sendMessage('use these folders');
		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		expect(frame.overrides.workspace_project_ids).toEqual(ids);
	});
});

describe('message-sender fast-mode override', () => {
	it('sends both fast-mode changes on successive turns of an existing Astra session', async () => {
		const { deps, wsConn } = makeDeps(baseState({
			sessionId: 'astra-session',
			modelOverride: 'prov:codex:gpt-6-astra',
			fastMode: false,
		}));
		const sender = createMessageSender(deps);
		for (const fastMode of [false, true, false]) {
			deps.update(s => ({ ...s, isStreaming: false, fastMode }));
			expect(await sender.sendMessage(fastMode ? 'go fast' : 'normal speed')).toBe(true);
		}
		const queries = wsConn.send.mock.calls.map(([frame]) => frame).filter(frame => frame.type === 'query');
		expect(queries).toHaveLength(3);
		expect(queries.map(frame => frame.session_id)).toEqual(['astra-session', 'astra-session', 'astra-session']);
		expect(queries.map(frame => frame.overrides)).toEqual([false, true, false].map(fast =>
			expect.objectContaining({ model: 'prov:codex:gpt-6-astra', fast })
		));
	});

	it('sends fast: true when the session has fast mode on', async () => {
		const { deps, wsConn } = makeDeps(baseState({
			worktreeIntent: 'local',
			modelOverride: 'opus',
			fastMode: true,
		}));
		const sender = createMessageSender(deps);

		await sender.sendMessage('go fast');

		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		expect(frame.overrides).toMatchObject({ model: 'opus', fast: true });
	});

	it('sends fast: false when the session has fast mode off', async () => {
		const { deps, wsConn } = makeDeps(baseState({
			worktreeIntent: 'local',
			modelOverride: 'opus',
			fastMode: false,
		}));
		const sender = createMessageSender(deps);

		await sender.sendMessage('normal speed');

		// An absent key would let the backend fall back to the session row,
		// which still holds the earlier `true` — so "off" must be explicit.
		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		expect(frame.overrides).toMatchObject({ model: 'opus', fast: false });
	});
});

describe('message-sender effort', () => {
	async function sentOverrides(sessionId: string) {
		// effortPin: the chat's saved effort is known (#1609), else none is sent.
		const { deps, wsConn } = makeDeps(baseState({ sessionId, modelOverride: 'opus', effortLevelOverride: 'low', effortPin: null }));
		await createMessageSender(deps).sendMessage('hello');
		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		return frame.overrides;
	}

	it('carries the picked effort in every chat', async () => {
		expect(await sentOverrides('chat')).toMatchObject({ model: 'opus', effort: 'low' });
	});
});

describe('message-sender context-window override', () => {
	it('sends a numeric context_window that can force a 1M Claude model to normal 200k', async () => {
		const { deps, wsConn } = makeDeps(baseState({
			worktreeIntent: 'local',
			modelOverride: 'sonnet',
			contextWindowChoice: 'standard'
		}));
		const sender = createMessageSender(deps);

		await sender.sendMessage('use the normal window');

		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		expect(frame.overrides).toMatchObject({ model: 'sonnet', context_window: 200_000 });
	});

	it('uses the displayed registry default when context is selected before a model override', async () => {
		const { deps, wsConn } = makeDeps(baseState({
			worktreeIntent: 'local',
			modelOverride: null,
			contextWindowChoice: 'standard'
		}));
		const sender = createMessageSender(deps);

		await sender.sendMessage('use the default model at its normal window');

		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		// The backend still resolves its normal default model; context is explicitly
		// applied to that same frontend-visible registry default.
		expect(frame.overrides).toEqual({ context_window: 200_000, workspace_project_ids: [] });
	});

	it('omits context_window for a model without a 1M choice', async () => {
		const { deps, wsConn } = makeDeps(baseState({
			worktreeIntent: 'local',
			modelOverride: 'claude-haiku-4-5',
			contextWindowChoice: '1m'
		}));
		const sender = createMessageSender(deps);

		await sender.sendMessage('small and fast');

		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		expect(frame.overrides.model).toBe('claude-haiku-4-5');
		expect(frame.overrides.context_window).toBeUndefined();
	});

	// #1895: the worker keeps a newer pin when this tab's view of it is outdated.
	it.each([
		{ label: 'the acknowledged pin', pin: 1_000_000, base: 1_000_000 },
		{ label: '0 when no pin is saved', pin: null, base: 0 },
		{ label: 'nothing while the pin is unknown', pin: undefined, base: undefined },
	])('sends $label as context_window_base on an existing chat', async ({ pin, base }) => {
		const { deps, wsConn } = makeDeps(baseState({
			sessionId: 'ses-1',
			worktreeIntent: 'local',
			modelOverride: 'sonnet',
			contextWindowChoice: 'standard',
			contextWindowPin: pin,
		}));
		await createMessageSender(deps).sendMessage('follow-up');
		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		expect(frame.overrides.context_window).toBe(200_000);
		expect(frame.overrides.context_window_base).toBe(base);
	});

	it('sends no context_window_base when the send creates the chat', async () => {
		const { deps, wsConn } = makeDeps(baseState({
			worktreeIntent: 'local',
			modelOverride: 'sonnet',
			contextWindowChoice: 'standard',
			contextWindowPin: 1_000_000,
		}));
		await createMessageSender(deps).sendMessage('first');
		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		expect(frame.overrides.context_window).toBe(200_000);
		expect(frame.overrides).not.toHaveProperty('context_window_base');
	});

	// #1609: the worker keeps a newer effort when this tab's view of it is outdated.
	it.each([
		{ label: 'the acknowledged effort', pin: 'medium' },
		{ label: 'null when Auto was acknowledged', pin: null },
	])('sends $label as effort_base on an existing chat', async ({ pin }) => {
		const { deps, wsConn } = makeDeps(baseState({
			sessionId: 'ses-1', worktreeIntent: 'local', effortLevelOverride: 'medium', effortPin: pin,
		}));
		await createMessageSender(deps).sendMessage('follow-up');
		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		expect(frame.overrides.effort).toBe('medium');
		expect(frame.overrides.effort_base).toBe(pin);
	});

	it('sends no effort on an open chat whose saved effort is not known yet', async () => {
		// A composer restored from before pins existed: its Medium may be stale.
		const { deps, wsConn } = makeDeps(baseState({
			sessionId: 'ses-1', worktreeIntent: 'local', effortLevelOverride: 'medium', effortPin: undefined,
		}));
		await createMessageSender(deps).sendMessage('follow-up');
		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		expect(frame.overrides).not.toHaveProperty('effort');
		expect(frame.overrides).not.toHaveProperty('effort_base');
	});

	it('pins the effort a send carried, unless a newer pin arrived', async () => {
		// A model switch brought back Low; the worker saves it, so it is the base now.
		const { deps, getState, wsConn } = makeDeps(baseState({
			sessionId: 'ses-1', worktreeIntent: 'local', effortLevelOverride: 'low', effortPin: 'medium',
		}));
		await createMessageSender(deps).sendMessage('follow-up');
		expect(getState().effortPin).toBe('low');
		// Kept by command id, so a refusal of this send can put Medium back.
		const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
		expect(takeSentEffortPin(frame.client_message_id)).toEqual({ sessionId: 'ses-1', before: 'medium', after: 'low' });

		// A new chat is created with what it sent (none: Auto).
		for (const [effort, pin] of [['high', 'high'], [null, null]] as const) {
			const created = makeDeps(baseState({ worktreeIntent: 'local', effortLevelOverride: effort }));
			await createMessageSender(created.deps).sendMessage('hi');
			expect(created.getState().effortPin).toBe(pin);
		}
	});

	it('saves the moved pin to the restore snapshot', async () => {
		// Else a reload restores Low against Medium, reads Low as an unsent pick
		// and keeps it over a newer effort `/live` reports.
		const { deps, getState } = makeDeps(baseState({
			sessionId: 'ses-1', worktreeIntent: 'local', effortLevelOverride: 'low', effortPin: 'medium',
		}));
		const savedPins: Array<string | null | undefined> = [];
		(deps.persistSession as ReturnType<typeof vi.fn>).mockImplementation(() => { savedPins.push(getState().effortPin); });
		await createMessageSender(deps).sendMessage('follow-up');
		expect(getState().effortPin).toBe('low');
		expect(savedPins).toContain('low');
	});

	it('sends no effort_base on Auto or when the send creates the chat', async () => {
		for (const state of [
			{ sessionId: 'ses-1', effortLevelOverride: null, effortPin: 'high' },
			{ effortLevelOverride: 'high', effortPin: 'high' },
		]) {
			const { deps, wsConn } = makeDeps(baseState({ worktreeIntent: 'local', ...state }));
			await createMessageSender(deps).sendMessage('hi');
			const frame = wsConn.send.mock.calls.find(([message]) => (message as any).type === 'query')?.[0] as any;
			expect(frame.overrides ?? {}).not.toHaveProperty('effort_base');
		}
	});
});

describe('message-sender new-session adoption token (hijack fix)', () => {
	function querySends(wsConn: { send: ReturnType<typeof vi.fn> }) {
		return wsConn.send.mock.calls.filter(([m]) => (m as any)?.type === 'query');
	}

	it('attaches a request_id to a NEW-session query and records it on internal', async () => {
		const { deps, wsConn, internal } = makeDeps(baseState({
			worktreeIntent: 'local',
			sessionId: null,
			messages: [],
		}));
		const sender = createMessageSender(deps);

		await sender.sendMessage('hello new');

		const sends = querySends(wsConn);
		expect(sends).toHaveLength(1);
		const frame = sends[0][0] as any;
		// The outgoing query carries the adoption token so the backend can echo it.
		expect(typeof frame.request_id).toBe('string');
		expect(frame.request_id).toBeTruthy();
		// The same token is recorded so the session_created/start handlers can match it.
		expect(internal.pendingRequestId).toBe(frame.request_id);
		expect(internal.awaitingNewSession).toBe(true);
	});

	it('does NOT attach a request_id to an EXISTING-session query', async () => {
		const { deps, wsConn, internal } = makeDeps(baseState({
			worktreeIntent: 'local',
			sessionId: 'existing-session',
			title: 'Existing',
			messages: [{ id: 'user-1', role: 'user', content: 'earlier' } as any],
		}));
		const sender = createMessageSender(deps);

		await sender.sendMessage('follow up');

		const sends = querySends(wsConn);
		expect(sends).toHaveLength(1);
		const frame = sends[0][0] as any;
		// An existing session routes its start by the known id — no token needed, and
		// awaitingNewSession must NOT be set (it's gated on the absence of a sessionId).
		expect(frame.request_id).toBeUndefined();
		expect(internal.pendingRequestId).toBeNull();
		expect(internal.awaitingNewSession).toBe(false);
	});
});

/**
 * Sending while a turn is live: there is no interrupt handshake any more. The
 * prompt goes out as a plain `query` (the backend decides whether it steers the
 * live turn or starts the next one), and the optimistic echo lands on
 * `queuedMessages` — the pending bubble below the transcript — instead of on the
 * transcript itself. A failed send rolls that echo back.
 */
describe('message-sender send during a live turn', () => {
	function streamingState() {
		return baseState({
			worktreeIntent: 'local',
			sessionId: 'ses-1',
			isStreaming: true,
			title: 'Existing chat',
			messages: [{ id: 'u0', role: 'user', content: 'earlier' } as any],
		});
	}

	it('sends a plain query with no interrupt handshake or follow-up flag', async () => {
		const { deps, wsConn } = makeDeps(streamingState());
		const sender = createMessageSender(deps);

		const result = await sender.sendMessage('answer this too');

		expect(result).toBe(true);
		const interruptSends = wsConn.send.mock.calls.filter(([m]) => (m as any)?.type === 'interrupt_for_query');
		expect(interruptSends).toHaveLength(0);
		const querySends = wsConn.send.mock.calls.filter(([m]) => (m as any)?.type === 'query');
		expect(querySends).toHaveLength(1);
		expect((querySends[0][0] as any).interrupt_followup).toBeUndefined();
		expect((querySends[0][0] as any).prompt).toBe('answer this too');
	});

	it('echoes the prompt onto queuedMessages, not the transcript', async () => {
		const { deps, wsConn, getState } = makeDeps(streamingState());
		const sender = createMessageSender(deps);

		await sender.sendMessage('answer this too');

		const queued = getState().queuedMessages;
		expect(queued).toHaveLength(1);
		expect(queued[0].content).toBe('answer this too');
		expect(queued[0].id).toMatch(/^client-[0-9a-f]{32}$/);
		expect(wsConn.send).toHaveBeenCalledWith(expect.objectContaining({ client_message_id: queued[0].id }));
		// The transcript is untouched — the model hasn't seen the prompt yet.
		expect(getState().messages).toHaveLength(1);
	});

	it('keeps the echo\'s attachment chips when an unrelated queue snapshot rebuilds it', async () => {
		const { deps, getState } = makeDeps(streamingState());

		await createMessageSender(deps).sendMessage('read this', { pendingUploadPaths: ['/uploads/a.png'] });

		expect(getState().queuedMessages[0].uploadPaths).toEqual(['/uploads/a.png']);
		// A snapshot from before this send's admission lists nothing: the bubble is
		// rebuilt from the tracked send and must still carry its chips.
		pendingQueue.noteAuthoritative('ses-1', []);
		const rebuilt = pendingQueue.reconcile('ses-1', []).find(m => m.content === 'read this');
		expect(rebuilt?.uploadPaths).toEqual(['/uploads/a.png']);
	});

	it('rolls the pending echo back when the query never goes out', async () => {
		const { deps, wsConn, getState } = makeDeps(streamingState());
		wsConn.send.mockImplementation((data: Record<string, unknown>) => data?.type !== 'query');
		const sender = createMessageSender(deps);

		const result = await sender.sendMessage('answer this too');

		expect(result).toBe(false);
		expect(getState().queuedMessages).toHaveLength(0);
		// The live turn is NOT ours to end — only the send failed.
		expect(getState().isStreaming).toBe(true);
		expect(getState().error).toMatch(/connection lost/i);
	});

	it('appends to the transcript when nothing is streaming', async () => {
		const { deps, wsConn, getState } = makeDeps(baseState({
			worktreeIntent: 'local',
			sessionId: 'ses-1',
			isStreaming: false,
			title: 'Existing chat',
			messages: [{ id: 'u0', role: 'user', content: 'earlier' } as any],
		}));
		const sender = createMessageSender(deps);

		const result = await sender.sendMessage('no rush');

		expect(result).toBe(true);
		expect(getState().queuedMessages).toHaveLength(0);
		expect(getState().messages).toHaveLength(2);
		const querySends = wsConn.send.mock.calls.filter(([m]) => (m as any)?.type === 'query');
		expect(querySends).toHaveLength(1);
		// Nothing parked: the send opens its own turn.
		expect(getState().messages[1].turnId).toBeUndefined();
	});

	it('carries the parked turn id on a send while background work runs', async () => {
		const { deps, getState } = makeDeps(baseState({
			worktreeIntent: 'local',
			sessionId: 'ses-1',
			isStreaming: false,
			liveTurnId: null,
			turnParked: true,
			activeTasks: [{ id: 'task-1', status: 'running', toolUseId: 'monitor-1' }],
			title: 'Existing chat',
			messages: [
				{ id: 'u0', role: 'user', content: 'watch the deploy', turnId: 'turn-1' } as any,
				{ id: 'a0', role: 'assistant', type: 'tool_use', toolName: 'Monitor', toolId: 'monitor-1', content: '' } as any,
			],
		} as Partial<ActiveSessionState>));
		const sender = createMessageSender(deps);

		expect(await sender.sendMessage('ping me when done')).toBe(true);

		const appended = getState().messages.at(-1)!;
		expect(appended.content).toBe('ping me when done');
		expect(appended.turnId).toBe('turn-1');
	});

	it('does not attach a send to a completed turn because an earlier turn still has work running', async () => {
		const { deps, getState } = makeDeps(baseState({
			worktreeIntent: 'local',
			sessionId: 'ses-1',
			isStreaming: false,
			liveTurnId: null,
			turnParked: false,
			activeTasks: [{ id: 'task-1', status: 'running', toolUseId: 'monitor-1' }],
			title: 'Existing chat',
			messages: [
				{ id: 'u0', role: 'user', content: 'watch the deploy', turnId: 'turn-1' } as any,
				{ id: 'a0', role: 'assistant', type: 'tool_use', toolName: 'Monitor', toolId: 'monitor-1', content: '' } as any,
				{ id: 'u1', role: 'user', content: 'now the docs', turnId: 'turn-2' } as any,
				{ id: 'a1', role: 'assistant', type: 'text', content: 'Docs done.' } as any,
			],
		} as Partial<ActiveSessionState>));
		const sender = createMessageSender(deps);

		expect(await sender.sendMessage('next thing')).toBe(true);

		expect(getState().messages.at(-1)!.turnId).toBeUndefined();
	});
});

describe('message-sender local-send presentation intent', () => {
	it.each([
		{ name: 'transcript append', streaming: false, skip: false, authoritative: false },
		{ name: 'optimistic queue', streaming: true, skip: false, authoritative: false },
		{ name: 'authoritative queue without local echo', streaming: true, skip: false, authoritative: true },
		{ name: 'pre-appended message', streaming: false, skip: true, authoritative: false },
	])('publishes one atomic intent for $name', async ({ streaming, skip, authoritative }) => {
		const initial = baseState({
			sessionId: 'intent-session', title: 'Existing chat', isStreaming: streaming,
			messages: [{ id: 'earlier', role: 'user', content: 'earlier' } as any],
			error: 'previous held error',
			localSendIntent: { sessionId: 'intent-session', revision: 7 },
		});
		const { deps, getState } = makeDeps(initial);
		const snapshots: ActiveSessionState[] = [];
		const update = deps.update;
		deps.update = fn => update(s => {
			const next = fn(s);
			snapshots.push(next);
			return next;
		});
		const authority = vi.spyOn(pendingQueue, 'authoritySpokeSince').mockReturnValue(authoritative);
		try {
			const sender = createMessageSender(deps);
			for (const revision of [8, 9]) {
				const start = snapshots.length;
				expect(await sender.sendMessage('fresh local send', { skipMessageAppend: skip })).toBe(true);
				expect(getState().localSendIntent).toEqual({ sessionId: 'intent-session', revision, commandIds: Array(revision - 7).fill(expect.any(String)) });
				const cleared = snapshots.slice(start).filter(s => s.error === null);
				expect(cleared.length).toBeGreaterThan(0);
				for (const snapshot of cleared) {
					expect(snapshot.localSendIntent).toEqual({ sessionId: 'intent-session', revision, commandIds: Array(revision - 7).fill(expect.any(String)) });
				}
			}
			if (streaming || skip) expect(getState().messages).toBe(initial.messages);
		} finally {
			authority.mockRestore();
		}
	});

	it('does not publish an intent for a refused preflight', async () => {
		const intent = { sessionId: 'previous-session', revision: 7 };
		const { deps, getState, wsConn } = makeDeps(baseState({
			sessionId: null, title: 'Existing chat',
			messages: [{ id: 'earlier', role: 'user', content: 'earlier' } as any],
			localSendIntent: intent,
		}));
		expect(await createMessageSender(deps).sendMessage('must not create another session')).toBe(false);
		expect(getState().localSendIntent).toBe(intent);
		expect(wsConn.send).not.toHaveBeenCalled();
	});
});

/**
 * Worktree sessions resume like local sessions: they only need their initial
 * working directory to still exist on disk (enforced backend-side on the query
 * path). The frontend must NOT try to reopen/recreate the worktree before
 * sending. `worktreeDeleted` is now a purely informational "dir missing on disk"
 * badge and no longer gates the send — the message goes out (carrying
 * worktree_id) untouched, and no reopen call is made.
 */
describe('message-sender worktreeDeleted no longer triggers a pre-send reopen', () => {
	beforeEach(() => {
		vi.mocked(reopenWorktree).mockReset();
		vi.mocked(reopenWorktree).mockResolvedValue(undefined as never);
	});

	function deletedWorktreeState() {
		return baseState({
			worktreeIntent: 'worktree',
			sessionId: 'ses-1', // existing session → reaches the WS query path
			worktreeId: 'wt-1',
			worktreeBranch: 'feat/login',
			worktreeDeleted: true,
			title: 'Existing chat',
			messages: [{ id: 'u0', role: 'user', content: 'earlier' } as any],
		});
	}

	it('sends the query without any reopen/recreate call', async () => {
		const { deps, wsConn, getState } = makeDeps(deletedWorktreeState());
		const sender = createMessageSender(deps);

		const result = await sender.sendMessage('keep going');

		expect(result).toBe(true);
		// CRITICAL regression: the removed status-driven recreate machinery must
		// never fire on send.
		expect(reopenWorktree).not.toHaveBeenCalled();
		expect(getState().error).toBeNull();
		// The query went out carrying worktree_id; the backend resolves the cwd.
		const querySends = wsConn.send.mock.calls.filter(([m]) => (m as any)?.type === 'query');
		expect(querySends).toHaveLength(1);
		expect((querySends[0][0] as any).worktree_id).toBe('wt-1');
	});
});

/**
 * stopGeneration: a Stop clicked on a brand-new session before the backend has
 * minted its id can't be addressed yet (no session_id). It must be DEFERRED —
 * recorded so the session_created/start handler can send it once the id arrives
 * — instead of being silently dropped (the original "message saved even though I
 * stopped before output" bug). Once a sessionId exists, the stop goes out
 * immediately.
 */
describe('message-sender pending-message Interrupt', () => {
	it.each([true, false])('preserves the queue when streaming=%s', (isStreaming) => {
		const queuedMessages = [{ id: 'turn-q', content: 'answer this', queuedAt: 1 }];
		const { deps, wsConn, getState } = makeDeps(baseState({
			sessionId: 'ses-1', isStreaming, liveTurnId: 'turn-parked', queuedMessages,
		}));
		createMessageSender(deps).interruptForQueuedMessages();
		expect(wsConn.send).toHaveBeenCalledExactlyOnceWith({
			type: 'interrupt_for_query', session_id: 'ses-1', turn_id: 'turn-parked',
		});
		expect(getState().queuedMessages).toEqual(queuedMessages);
		expect(getState().isStreaming).toBe(isStreaming);
	});

	it('does nothing when the pending message has already been delivered', () => {
		const { deps, wsConn } = makeDeps(baseState({ sessionId: 'ses-1' }));
		createMessageSender(deps).interruptForQueuedMessages();
		expect(wsConn.send).not.toHaveBeenCalled();
	});
});

describe('message-sender stopGeneration deferral', () => {
	function stopSends(wsConn: { send: { mock: { calls: unknown[][] } } }) {
		return wsConn.send.mock.calls.filter(([m]) => (m as any)?.type === 'stop');
	}

	it('sends the stop immediately when a sessionId already exists', () => {
		const { deps, wsConn } = makeDeps(baseState({ sessionId: 'sess-1', isStreaming: true }));
		const sender = createMessageSender(deps);

		sender.stopGeneration();

		const sends = stopSends(wsConn);
		expect(sends).toHaveLength(1);
		expect((sends[0][0] as any).session_id).toBe('sess-1');
		expect(deps.internal.stopRequestedBeforeSession).toBe(false);
	});

	it('carries the live turn id when one is known (#585)', () => {
		const { deps, wsConn } = makeDeps(
			baseState({ sessionId: 'sess-1', isStreaming: true, liveTurnId: 'turn-9' })
		);
		const sender = createMessageSender(deps);

		sender.stopGeneration();

		const sends = stopSends(wsConn);
		expect(sends).toHaveLength(1);
		expect((sends[0][0] as any).turn_id).toBe('turn-9');
	});

	it('marks the turn only when the stop left this page', () => {
		const live = baseState({ sessionId: 'sess-1', isStreaming: true, liveTurnId: 'turn-9' });
		const sent = makeDeps(live);
		createMessageSender(sent.deps).stopGeneration();
		expect(sent.getState().stopRequestedTurnId).toBe('turn-9');

		const failed = makeDeps(live);
		failed.wsConn.send.mockImplementation(() => false);
		createMessageSender(failed.deps).stopGeneration();
		expect(failed.getState().stopRequestedTurnId ?? null).toBeNull();
	});

	it('still records a stop sent before the feed named the turn', () => {
		const { deps, getState } = makeDeps(baseState({ sessionId: 'sess-1', isStreaming: true, liveTurnId: null }));
		createMessageSender(deps).stopGeneration();
		expect(getState().stopRequestedTurnId).toBe(STOP_TURN_NOT_NAMED);
	});

	it('omits turn_id when no live turn id is known (legacy session-scoped, #585)', () => {
		const { deps, wsConn } = makeDeps(
			baseState({ sessionId: 'sess-1', isStreaming: true, liveTurnId: null })
		);
		const sender = createMessageSender(deps);

		sender.stopGeneration();

		const sends = stopSends(wsConn);
		expect(sends).toHaveLength(1);
		expect('turn_id' in (sends[0][0] as any)).toBe(false);
	});

	it('defers the stop when no sessionId yet but a new session is awaited', () => {
		const { deps, wsConn } = makeDeps(baseState({ sessionId: null, isStreaming: true }));
		deps.internal.awaitingNewSession = true;
		const sender = createMessageSender(deps);

		sender.stopGeneration();

		// Nothing addressable yet → must NOT send, but MUST record the intent.
		expect(stopSends(wsConn)).toHaveLength(0);
		expect(deps.internal.stopRequestedBeforeSession).toBe(true);
	});

	it('does nothing when there is no session and none is being created', () => {
		const { deps, wsConn } = makeDeps(baseState({ sessionId: null }));
		// awaitingNewSession stays false (no send in flight).
		const sender = createMessageSender(deps);

		sender.stopGeneration();

		expect(stopSends(wsConn)).toHaveLength(0);
		expect(deps.internal.stopRequestedBeforeSession).toBe(false);
	});
});

describe('Stop timeout recovery', () => {
	beforeEach(() => {
		vi.useFakeTimers();
		vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({}) })));
	});
	afterEach(() => {
		feedController.stop();
		feedController.invalidate();
		vi.clearAllTimers();
		vi.useRealTimers();
		vi.unstubAllGlobals();
	});

	function stopping(liveTurnId: string | null = 'turn-1') {
		const test = makeDeps(baseState({ sessionId: 'sess-1', liveTurnId, isStreaming: true }));
		feedController.attach({
			update: test.deps.update,
			getState: test.getState,
			requestPendingQuestions: vi.fn(),
			requestPendingPermissions: vi.fn(),
			resolveInteractionByRequestId: vi.fn(),
		});
		return { ...test, sender: createMessageSender(test.deps) };
	}

	function navigator(test: ReturnType<typeof stopping>) {
		return createSessionSwitcher({
			update: test.deps.update,
			getState: test.getState,
			internal: test.internal,
			wsSend: test.wsConn.send,
			sessionEphemeralCache: { save: vi.fn(), restore: () => null },
			onPersistTimerChanged: vi.fn(),
		});
	}

	it('does not revive an unacknowledged local send after Stop timeout on a later fold', async () => {
		const test = stopping(null);
		test.deps.update(s => ({ ...s, isStreaming: false, title: 'Old chat' }));
		feedController.start('sess-1');
		feed.onEvent!({ type: 'caught_up', seq: 0 });
		expect(await test.sender.sendMessage('stop before receipt')).toBe(true);
		test.sender.stopGeneration();
		vi.advanceTimersByTime(10000);
		expect(test.getState().isStreaming).toBe(false);
		const commandId = test.getState().messages[0].commandId;
		expect(test.getState().stopTimedOutCommandId).toBe(commandId);
		feed.onEvent!({ type: 'interaction.expired', id: 'expiry', seq: 1, session_id: 'sess-1', request_id: 'absent' });
		vi.advanceTimersByTime(250);
		expect(test.getState().isStreaming).toBe(false);
		expect(test.getState().optimisticStreaming).toBe(false);
		// Keep the pending row and its identity for a delayed receipt/recovery.
		expect(test.getState().messages).toHaveLength(1);
		expect(test.getState().messages[0].commandId).toBe(commandId);
	});

	it('times out an unnamed Stop then releases Not-sent rows from the delayed feed without a terminal event', () => {
		const test = stopping(null);
		test.sender.stopGeneration();
		vi.advanceTimersByTime(10000);
		expect(test.getState().isStreaming).toBe(false);
		expect(test.getState().stopTimedOutTurnId).toBe(STOP_TURN_NOT_NAMED);

		// Start with an empty/quiet replay, then drive the producing reducer path:
		// turn.started supplies the id and message.user produces not_sent_during_turn.
		feedController.start('sess-1');
		expect(test.getState().stopTimedOutTurnId).toBe(STOP_TURN_NOT_NAMED);
		feed.onEvent!({ type: 'turn.started', id: 'start', seq: 1, session_id: 'sess-1', turn_id: 'turn-1', created_at: '2026-11-04T00:00:00Z' });
		feed.onEvent!({ type: 'message.user', id: 'not-sent', seq: 2, session_id: 'sess-1', turn_id: 'queued-1', content: 'keep these words', not_sent: true, created_at: '2026-11-04T00:00:01Z' });
		feed.onEvent!({ type: 'caught_up', seq: 2 });
		vi.advanceTimersByTime(300);

		const state = test.getState();
		expect(state.isStreaming).toBe(true);
		expect(state.liveTurnId).toBe('turn-1');
		expect(state.stopTimedOutTurnId).toBe('turn-1');
		expect(state.messages.find(m => m.id === 'not-sent')?.metadata?.not_sent_during_turn).toBe('turn-1');
		const recovering = stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId);
		expect(recovering).toBe(true);
		const rendered = createNotSentHold()(state.messages, recovering ? null : state.liveTurnId, recovering ? [] : state.queuedMessages);
		expect(rendered.messages).toBe(state.messages);
		expect(rendered.bubbles).toEqual([]);

		feed.onEvent!({ type: 'turn.completed', id: 'end', seq: 3, session_id: 'sess-1', turn_id: 'turn-1', created_at: '2026-11-04T00:00:02Z' });
		feed.onEvent!({ type: 'turn.started', id: 'successor', seq: 4, session_id: 'sess-1', turn_id: 'turn-2', created_at: '2026-11-04T00:00:03Z' });
		vi.advanceTimersByTime(300);
		expect(test.getState().liveTurnId).toBe('turn-2');
		expect(test.getState().stopTimedOutTurnId).toBeNull();
	});

	it('clears the previous timeout when a later Stop leaves the page', () => {
		const test = stopping();
		test.sender.stopGeneration();
		vi.advanceTimersByTime(10000);
		expect(test.getState().stopTimedOutTurnId).toBe('turn-1');
		test.deps.update(s => ({ ...s, liveTurnId: 'turn-2', isStreaming: true }));
		test.sender.stopGeneration();
		expect(test.getState().stopRequestedTurnId).toBe('turn-2');
		expect(test.getState().stopTimedOutTurnId).toBeNull();
	});

	it('keeps the recovery when Stop is pressed again on the same turn', () => {
		const test = stopping();
		test.sender.stopGeneration();
		vi.advanceTimersByTime(10000);
		expect(test.getState().stopTimedOutTurnId).toBe('turn-1');

		// A late event raises the Stop button again on a turn already given up on.
		test.deps.update(s => ({ ...s, isStreaming: true }));
		test.sender.stopGeneration();
		const state = test.getState();
		expect(state.stopTimedOutTurnId).toBe('turn-1');
		expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);
	});

	it('does not carry an unnamed recovery into a Stop on a new send', () => {
		const test = stopping(null);
		test.sender.stopGeneration();
		vi.advanceTimersByTime(10000);
		expect(test.getState().stopTimedOutTurnId).toBe(STOP_TURN_NOT_NAMED);

		test.deps.update(s => ({ ...s, isStreaming: true }));
		test.sender.stopGeneration();
		expect(test.getState().stopTimedOutTurnId).toBeNull();
	});

	it.each(['turn.completed', 'turn.aborted', 'turn.parked'])(
		'ends an unnamed recovery with the turn when a replay delivers %s before any fold',
		terminal => {
			const test = stopping(null);
			test.sender.stopGeneration();
			vi.advanceTimersByTime(10000);

			feedController.start('sess-1');
			feed.onEvent!({ type: 'turn.started', id: 'start', seq: 1, session_id: 'sess-1', turn_id: 'turn-1', created_at: '2026-11-04T00:00:00Z' });
			feed.onEvent!({ type: terminal, id: 'end', seq: 2, session_id: 'sess-1', turn_id: 'turn-1', created_at: '2026-11-04T00:00:01Z' });
			feed.onEvent!({ type: 'caught_up', seq: 2 });
			vi.advanceTimersByTime(300);
			expect(test.getState().stopTimedOutTurnId).toBe('turn-1');

			feed.onEvent!({ type: 'turn.started', id: 'next', seq: 3, session_id: 'sess-1', turn_id: 'turn-2', created_at: '2026-11-04T00:00:02Z' });
			vi.advanceTimersByTime(300);
			expect(test.getState().liveTurnId).toBe('turn-2');
			expect(test.getState().stopTimedOutTurnId).toBeNull();
		}
	);

	describe('when a stalled history replay ends an older turn first', () => {
		function replaying() {
			const test = stopping(null);
			const optimistic = { id: 'optimistic-1', role: 'user', content: 'go', commandId: 'cmd-1' } as ActiveSessionState['messages'][number];
			test.deps.update(s => ({ ...s, messages: [optimistic] }));
			test.sender.stopGeneration();
			vi.advanceTimersByTime(10000);
			expect(test.getState().stopTimedOutTurnId).toBe(STOP_TURN_NOT_NAMED);
			feedController.start('sess-1');
			const event = (type: string, turn_id: string, seq: number, extra: Record<string, unknown> = {}) =>
				feed.onEvent!({ type, id: `${type}-${seq}`, seq, session_id: 'sess-1', turn_id, created_at: '2026-11-04T00:00:00Z', ...extra });
			return { test, event };
		}

		it('keeps the recovery for the stopped send, not the older turn', () => {
			const { test, event } = replaying();
			event('turn.completed', 'older', 1);
			event('turn.started', 'turn-1', 2);
			feed.onEvent!({ type: 'caught_up', seq: 2 });
			vi.advanceTimersByTime(300);
			let state = test.getState();
			expect(state.liveTurnId).toBe('turn-1');
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);

			event('message.user', 'turn-1', 3, { command_id: 'cmd-1', content: 'go' });
			vi.advanceTimersByTime(300);
			state = test.getState();
			expect(state.stopTimedOutTurnId).toBe('turn-1');
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);
		});

		it('still ends the recovery with the stopped send once the feed has confirmed it', () => {
			const { test, event } = replaying();
			event('turn.completed', 'older', 1);
			event('turn.started', 'turn-1', 2);
			event('message.user', 'turn-1', 3, { command_id: 'cmd-1', content: 'go' });
			event('turn.completed', 'turn-1', 4);
			feed.onEvent!({ type: 'caught_up', seq: 4 });
			vi.advanceTimersByTime(300);
			expect(test.getState().stopTimedOutTurnId).toBe('turn-1');

			event('turn.started', 'turn-2', 5);
			vi.advanceTimersByTime(300);
			expect(test.getState().liveTurnId).toBe('turn-2');
			expect(test.getState().stopTimedOutTurnId).toBeNull();
		});
	});

	describe('naming an unnamed Stop from the stopped send, not from what else is on the page', () => {
		const event = (type: string, turn_id: string, seq: number, extra: Record<string, unknown> = {}) =>
			feed.onEvent!({ type, id: `${type}-${seq}`, seq, session_id: 'sess-1', turn_id, created_at: '2026-11-04T00:00:00Z', ...extra });

		function timedOutWith(...rows: Array<[string, string]>) {
			const test = stopping(null);
			const messages = rows.map(([content, commandId]) => ({ id: `optimistic-${commandId}`, role: 'user', content, commandId })) as ActiveSessionState['messages'];
			test.deps.update(s => ({ ...s, messages }));
			test.sender.stopGeneration();
			vi.advanceTimersByTime(10000);
			feedController.start('sess-1');
			return test;
		}

		it('is not fooled by an older message with the same text claiming the optimistic row', () => {
			const test = timedOutWith(['go', 'cmd-1']);
			event('message.user', 'older', 1, { command_id: 'old', content: 'go' });
			event('turn.completed', 'older', 2);
			event('turn.started', 'turn-1', 3);
			feed.onEvent!({ type: 'caught_up', seq: 3 });
			vi.advanceTimersByTime(300);
			let state = test.getState();
			expect(state.liveTurnId).toBe('turn-1');
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);

			event('message.user', 'turn-1', 4, { command_id: 'cmd-1', content: 'go' });
			vi.advanceTimersByTime(300);
			state = test.getState();
			expect(state.stopTimedOutTurnId).toBe('turn-1');
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);
		});

		it('is not held open by an earlier failed send that never gets a receipt', () => {
			const test = timedOutWith(['failed earlier', 'cmd-orphan'], ['go', 'cmd-1']);
			event('turn.started', 'turn-1', 1);
			event('message.user', 'turn-1', 2, { command_id: 'cmd-1', content: 'go' });
			event('turn.completed', 'turn-1', 3);
			feed.onEvent!({ type: 'caught_up', seq: 3 });
			vi.advanceTimersByTime(300);
			expect(test.getState().stopTimedOutTurnId).toBe('turn-1');

			event('turn.started', 'turn-2', 4);
			vi.advanceTimersByTime(300);
			const state = test.getState();
			expect(state.liveTurnId).toBe('turn-2');
			expect(state.stopTimedOutTurnId).toBeNull();
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(false);
		});

		// #1114: a steered send's row carries the parked turn's id, and a queued
		// or pre-appended send has no row at all. Both are named by their receipt.
		it.each([
			['steered into a parked turn', [{ id: 'optimistic-1', role: 'user', content: 'go', commandId: 'cmd-1', turnId: 'parked' }]],
			['with no row of its own', []],
		])('names a send %s from its receipt, not from a replayed older turn', (_label, rows) => {
			const test = stopping(null);
			test.deps.update(s => ({ ...s, messages: rows as ActiveSessionState['messages'],
				localSendIntent: { sessionId: 'sess-1', revision: 1, commandIds: ['cmd-1'] } }));
			test.sender.stopGeneration();
			vi.advanceTimersByTime(10000);
			expect(test.getState().stopTimedOutCommandId).toBe('cmd-1');
			feedController.start('sess-1');
			event('turn.completed', 'parked', 1);
			event('turn.started', 'wake', 2);
			feed.onEvent!({ type: 'caught_up', seq: 2 });
			vi.advanceTimersByTime(300);
			let state = test.getState();
			expect(state.liveTurnId).toBe('wake');
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);

			event('message.user', 'wake', 3, { command_id: 'cmd-1', content: 'go' });
			vi.advanceTimersByTime(300);
			state = test.getState();
			expect(state.stopTimedOutTurnId).toBe('wake');
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);
		});

		// #1114 / review S3: the stopped send never reached the worker, so no receipt
		// comes. Another device's turn is not this Stop's, even while it is live.
		it('ends a recovery whose send never gets a receipt as soon as an unrelated turn is live', async () => {
			const test = stopping(null);
			test.deps.update(s => ({ ...s, isStreaming: false }));
			feedController.start('sess-1');
			feed.onEvent!({ type: 'caught_up', seq: 0 });
			expect(await test.sender.sendMessage('lost on the way')).toBe(true);
			test.sender.stopGeneration();
			vi.advanceTimersByTime(10000);
			expect(test.getState().stopTimedOutTurnId).toBe(STOP_TURN_NOT_NAMED);

			// Another device starts U with its own message, and stops it with
			// messages queued: U keeps its normal hold while it is still live.
			event('turn.started', 'elsewhere', 1);
			event('message.user', 'elsewhere', 2, { command_id: 'other-device', content: 'hi' });
			vi.advanceTimersByTime(300);
			let state = test.getState();
			expect(state.liveTurnId).toBe('elsewhere');
			expect(state.stopTimedOutTurnId).toBeNull();
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(false);
			const queued = [{ id: 'q', content: 'queued', queuedAt: 0 }];
			const notSent = { id: 'ns', role: 'user', type: 'text', content: 'queued', metadata: { not_sent: true, not_sent_during_turn: 'elsewhere' } } as ActiveSessionState['messages'][number];
			expect(createNotSentHold()([...state.messages, notSent], state.liveTurnId, queued).bubbles).toHaveLength(1);

			event('turn.completed', 'elsewhere', 3);
			event('turn.started', 'later', 4);
			vi.advanceTimersByTime(300);
			state = test.getState();
			expect(state.liveTurnId).toBe('later');
			expect(state.stopTimedOutTurnId).toBeNull();
		});

		// Review S3: a Stop pressed before the feed caught up has no "after" yet. It
		// is pinned when the feed catches up, so a later turn still retires it.
		it('retires a receipt-less recovery pressed before catch-up once a later turn ends', () => {
			const test = stopping(null);
			test.deps.update(s => ({ ...s, localSendIntent: { sessionId: 'sess-1', revision: 1, commandIds: ['cmd-lost'] } }));
			test.sender.stopGeneration();
			vi.advanceTimersByTime(10000);
			expect(test.getState().stopTimedOutAfterSeq).toBeNull();
			feedController.start('sess-1');
			event('turn.completed', 'older', 1);
			feed.onEvent!({ type: 'caught_up', seq: 1 });
			vi.advanceTimersByTime(300);
			expect(test.getState().stopTimedOutTurnId).toBe(STOP_TURN_NOT_NAMED);
			expect(test.getState().stopTimedOutAfterSeq).toBe(1);

			// U starts and ends between two folds: never seen live, still not this Stop's.
			event('turn.started', 'u', 2);
			event('message.user', 'u', 3, { command_id: 'other-device', content: 'hi' });
			event('turn.completed', 'u', 4);
			vi.advanceTimersByTime(300);
			expect(test.getState().stopTimedOutTurnId).toBeNull();
		});

		// A message queued behind the live turn did not start it: the turn's own
		// send still names the Stop once the delayed feed shows its receipt.
		it('names the turn from the send that started it, not from a message queued behind it', async () => {
			const test = stopping(null);
			test.deps.update(s => ({ ...s, isStreaming: false }));
			expect(await test.sender.sendMessage('go')).toBe(true);
			const [started] = test.getState().localSendIntent?.commandIds ?? [];
			expect(started).toEqual(expect.any(String));
			test.deps.update(s => ({ ...s, isStreaming: true }));
			expect(await test.sender.sendMessage('queued behind it')).toBe(true);
			expect(test.getState().localSendIntent?.commandIds).toEqual([started, expect.any(String)]);

			test.sender.stopGeneration();
			vi.advanceTimersByTime(10000);
			expect(test.getState().stopTimedOutCommandId).toBe(started);
			feedController.start('sess-1');
			event('turn.started', 'turn-1', 1);
			event('message.user', 'turn-1', 2, { command_id: started, content: 'go' });
			feed.onEvent!({ type: 'caught_up', seq: 2 });
			vi.advanceTimersByTime(300);
			const state = test.getState();
			expect(state.stopTimedOutTurnId).toBe('turn-1');
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);
		});

		// A new chat's first send is made before its session exists; messages queued
		// once the session is adopted still sit behind that send (running app, W8-E c).
		it('keeps a new chat\'s first send as the turn\'s send after the session is adopted', async () => {
			const test = stopping(null);
			test.deps.update(s => ({ ...s, sessionId: null, isStreaming: false }));
			expect(await test.sender.sendMessage('go')).toBe(true);
			const [started] = test.getState().localSendIntent?.commandIds ?? [];
			expect(test.getState().localSendIntent?.sessionId).toBeNull();
			expect(test.getState().messages.some(m => m.commandId === started)).toBe(true);
			test.deps.update(s => ({ ...s, sessionId: 'sess-1', isStreaming: true }));
			expect(await test.sender.sendMessage('queued behind it')).toBe(true);
			expect(test.getState().localSendIntent?.commandIds).toEqual([started, expect.any(String)]);

			test.sender.stopGeneration();
			vi.advanceTimersByTime(10000);
			expect(test.getState().stopTimedOutCommandId).toBe(started);
		});

		// Review S2: once A has run, the message queued behind it is what runs next.
		// A Stop pressed as B starts (its WS start ahead of its feed) is B's.
		it('names a queued message that has taken over from the finished send', async () => {
			const test = stopping(null);
			test.deps.update(s => ({ ...s, isStreaming: false }));
			feedController.start('sess-1');
			feed.onEvent!({ type: 'caught_up', seq: 0 });
			expect(await test.sender.sendMessage('A')).toBe(true);
			const [a] = test.getState().localSendIntent?.commandIds ?? [];
			event('turn.started', 'turn-a', 1);
			event('message.user', 'turn-a', 2, { command_id: a, content: 'A' });
			vi.advanceTimersByTime(300);
			expect(test.getState().liveTurnId).toBe('turn-a');
			expect(await test.sender.sendMessage('B')).toBe(true);
			// A has run, so it leaves the run as B joins it (send-run.ts: confirmed).
			const [b] = test.getState().localSendIntent?.commandIds ?? [];
			expect(test.getState().localSendIntent?.commandIds).toEqual([b]);
			expect(b).not.toBe(a);
			event('turn.completed', 'turn-a', 3);
			vi.advanceTimersByTime(300);
			expect(test.getState().liveTurnId).toBeNull();

			// B's WS start: streaming again, with no turn id until its feed arrives.
			test.deps.update(s => ({ ...s, isStreaming: true }));
			test.sender.stopGeneration();
			vi.advanceTimersByTime(10000);
			expect(test.getState().stopTimedOutTurnId).toBe(STOP_TURN_NOT_NAMED);
			expect(test.getState().stopTimedOutCommandId).toBe(b);

			event('turn.started', 'turn-b', 4);
			event('message.user', 'turn-b', 5, { command_id: b, content: 'B' });
			vi.advanceTimersByTime(300);
			let state = test.getState();
			expect(state.liveTurnId).toBe('turn-b');
			expect(state.stopTimedOutTurnId).toBe('turn-b');
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);
			// And it stays B's on the next fold: the Not-sent rows stay restorable.
			event('assistant.text_delta', 'turn-b', 6, { text: 'x' });
			vi.advanceTimersByTime(300);
			state = test.getState();
			expect(state.stopTimedOutTurnId).toBe('turn-b');
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);
		});

		// Review round 2 S2: a queued message that will never run leaves the run, so
		// it cannot take the Stop from the one that runs next. One that delivery won
		// the race for stays.
		it.each([
			['withdrawn', 'c'],
			['refused', 'c'],
			['failed to send', 'c'],
			['already delivered when withdrawn', 'b'],
			// Round 4 S5: the owner may have run it, its answer lost: not a refusal.
			['answered "may still have been applied"', 'b'],
		] as const)('hands a Stop past a queued message that was %s', async (outcome, expected) => {
			const test = stopping(null);
			const handlers = createMessageHandlers(test.deps as unknown as MessageHandlerDeps);
			test.deps.update(s => ({ ...s, isStreaming: false }));
			feedController.start('sess-1');
			feed.onEvent!({ type: 'caught_up', seq: 0 });
			expect(await test.sender.sendMessage('A')).toBe(true);
			const [a] = test.getState().localSendIntent?.commandIds ?? [];
			event('turn.started', 'turn-a', 1);
			event('message.user', 'turn-a', 2, { command_id: a, content: 'A' });
			vi.advanceTimersByTime(300);
			if (outcome === 'failed to send') test.wsConn.send.mockReturnValueOnce(false);
			expect(await test.sender.sendMessage('B')).toBe(outcome !== 'failed to send');
			const b = test.wsConn.send.mock.calls.findLast(([m]) => m.type === 'query')![0].client_message_id as string;
			expect(await test.sender.sendMessage('C')).toBe(true);
			expect(await test.sender.sendMessage('D')).toBe(true);
			const [c, d] = test.getState().localSendIntent!.commandIds!.slice(-2);
			if (outcome === 'refused') handlers.handleMessage({ type: 'error', session_id: 'sess-1', client_message_id: b, message: 'Queue is full' });
			if (outcome === 'answered "may still have been applied"') {
				handlers.handleMessage({ type: 'error', session_id: 'sess-1', client_message_id: b, maybe_applied: true,
					offer_fork: true, message: 'The worker that runs this session is offline (no answer in time).' });
			}
			if (outcome === 'withdrawn' || outcome === 'already delivered when withdrawn') {
				handlers.handleMessage({ type: 'queued_message_removal', session_id: 'sess-1', client_message_id: b,
					verdict: outcome === 'withdrawn' ? 'withdrawn' : 'already_delivered' });
			}
			expect.soft(test.getState().localSendIntent?.commandIds).toEqual(expected === 'c' ? [c, d] : [b, c, d]);
			event('turn.completed', 'turn-a', 3);
			vi.advanceTimersByTime(300);

			// The next message's WS start arrives ahead of its feed.
			test.deps.update(s => ({ ...s, isStreaming: true }));
			test.sender.stopGeneration();
			vi.advanceTimersByTime(10000);
			expect(test.getState().stopTimedOutCommandId).toBe(expected === 'c' ? c : b);

			const next = expected === 'c' ? c : b;
			event('turn.started', 'turn-next', 4);
			event('message.user', 'turn-next', 5, { command_id: next, content: 'next' });
			vi.advanceTimersByTime(300);
			const state = test.getState();
			expect(state.stopTimedOutTurnId).toBe('turn-next');
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);
		});

		// Review round 3 S2: another tab or phone withdraws B. The worker's durable
		// `queued_message.withdrawn` receipt reaches this page's feed (live, or on a
		// reconnect's replay), so B leaves the run here too: whether it lands before
		// the Stop, while the Stop waits, or after it timed out against B.
		it.each(['before the Stop', 'while the Stop waits', 'after the Stop timed out'] as const)(
			'hands a Stop past a queued message withdrawn on another page %s', async when => {
				const test = stopping(null);
				test.deps.update(s => ({ ...s, isStreaming: false }));
				feedController.start('sess-1');
				feed.onEvent!({ type: 'caught_up', seq: 0 });
				expect(await test.sender.sendMessage('A')).toBe(true);
				const [a] = test.getState().localSendIntent?.commandIds ?? [];
				event('turn.started', 'turn-a', 1);
				event('message.user', 'turn-a', 2, { command_id: a, content: 'A' });
				vi.advanceTimersByTime(300);
				expect(await test.sender.sendMessage('B')).toBe(true);
				expect(await test.sender.sendMessage('C')).toBe(true);
				expect(await test.sender.sendMessage('D')).toBe(true);
				const [b, c, d] = test.getState().localSendIntent!.commandIds!;
				// Written by the worker for the other page's ×: this page sent no frame.
				const withdrawn = (seq: number) => event('queued_message.withdrawn', 'turn-queued-b', seq,
					{ command_id: b, message_id: 'turn-queued-b' });
				if (when === 'before the Stop') withdrawn(3);
				event('turn.completed', 'turn-a', 4);
				vi.advanceTimersByTime(300);

				// C's WS start arrives ahead of its feed (as the `start` handler sets it).
				test.deps.update(s => ({ ...s, isStreaming: true, optimisticStreaming: true }));
				test.sender.stopGeneration();
				if (when === 'while the Stop waits') withdrawn(5);
				vi.advanceTimersByTime(10000);
				if (when === 'after the Stop timed out') withdrawn(5);
				expect(test.getState().localSendIntent?.commandIds).toEqual([c, d]);
				expect(test.getState().stopTimedOutCommandId).toBe(c);

				event('turn.started', 'turn-c', 6);
				event('message.user', 'turn-c', 7, { command_id: c, content: 'C' });
				vi.advanceTimersByTime(300);
				const state = test.getState();
				expect(state.stopTimedOutTurnId).toBe('turn-c');
				// So D, queued behind C, keeps its restorable Not-sent hold.
				expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);
			});

		// Review round 4 S3: a Stop pressed on A and B, both still waiting, times out
		// before the feed names a turn. Stop then withdraws both, so no send it was
		// pressed on will ever run: the recovery ends, and an unrelated turn U, started
		// elsewhere, keeps its own normal Not-sent hold.
		it.each(['after the Stop timed out', 'while the Stop waits'] as const)(
			'ends a timed-out Stop once every send it was pressed on is withdrawn %s', async when => {
				const test = stopping(null);
				test.deps.update(s => ({ ...s, isStreaming: false }));
				feedController.start('sess-1');
				feed.onEvent!({ type: 'caught_up', seq: 0 });
				expect(await test.sender.sendMessage('A')).toBe(true);
				expect(await test.sender.sendMessage('B')).toBe(true);
				const [a, b] = test.getState().localSendIntent!.commandIds!;
				expect(b).toBeDefined();
				test.sender.stopGeneration();
				const withdrawBoth = () => {
					event('queued_message.withdrawn', 'turn-queued-a', 1, { command_id: a, message_id: 'turn-queued-a' });
					event('queued_message.withdrawn', 'turn-queued-b', 2, { command_id: b, message_id: 'turn-queued-b' });
				};
				if (when === 'while the Stop waits') withdrawBoth();
				vi.advanceTimersByTime(10000);
				if (when === 'after the Stop timed out') {
					expect(test.getState().stopTimedOutTurnId).toBe(STOP_TURN_NOT_NAMED);
					expect(test.getState().stopTimedOutCommandId).toBe(a);
					withdrawBoth();
				}
				expect(test.getState().stopTimedOutTurnId).toBeNull();

				event('turn.started', 'turn-u', 3);
				event('message.user', 'turn-u', 4, { command_id: 'client-from-another-device', content: 'U' });
				event('assistant.text_delta', 'turn-u', 5, { text: 'x' });
				vi.advanceTimersByTime(300);
				const state = test.getState();
				expect(state.liveTurnId).toBe('turn-u');
				expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(false);
			});

		// Review round 5 S3: unrelated work arriving BEFORE the timeout. A Stop pressed
		// with no live turn is named only by the receipt of a send it was pressed on;
		// a turn U started on another device never claims it, while it waits or after.
		it.each(['withdrawn while the Stop waits', 'still queued'] as const)(
			'never lets a turn started elsewhere before the timeout claim a Stop pressed on sends %s', async when => {
				const test = stopping(null);
				test.deps.update(s => ({ ...s, isStreaming: false }));
				feedController.start('sess-1');
				feed.onEvent!({ type: 'caught_up', seq: 0 });
				expect(await test.sender.sendMessage('A')).toBe(true);
				expect(await test.sender.sendMessage('B')).toBe(true);
				const [a, b] = test.getState().localSendIntent!.commandIds!;
				test.sender.stopGeneration();
				expect(test.getState().stopRequestedTurnId).toBe(STOP_TURN_NOT_NAMED);
				let seq = 0;
				if (when === 'withdrawn while the Stop waits') {
					event('queued_message.withdrawn', 'turn-queued-a', ++seq, { command_id: a, message_id: 'turn-queued-a' });
					event('queued_message.withdrawn', 'turn-queued-b', ++seq, { command_id: b, message_id: 'turn-queued-b' });
					// Nothing it was pressed on will run: the Stop is over.
					expect(test.getState().stopRequestedTurnId).toBeNull();
				}
				// Another device starts U before the deadline.
				event('turn.started', 'turn-u', ++seq);
				event('message.user', 'turn-u', ++seq, { command_id: 'client-from-another-device', content: 'U' });
				event('assistant.text_delta', 'turn-u', ++seq, { text: 'x' });
				vi.advanceTimersByTime(300);
				expect(test.getState().liveTurnId).toBe('turn-u');
				expect(test.getState().stopRequestedTurnId).not.toBe('turn-u');

				vi.advanceTimersByTime(10000);
				let state = test.getState();
				// The timeout leaves U, still running, as it is, and never names it.
				expect(state.isStreaming).toBe(true);
				expect(state.stopTimedOutTurnId).not.toBe('turn-u');
				event('assistant.text_delta', 'turn-u', ++seq, { text: 'y' });
				vi.advanceTimersByTime(300);
				state = test.getState();
				expect(state.stopTimedOutTurnId).toBeNull();
				// So when U is stopped elsewhere, its rows keep their normal hold.
				expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(false);
			});

		// Review round 6 S3: a Stop that withdraws every send it was pressed on, in a
		// chat with nothing running, leaves no turn to wait for: the page stops
		// showing work at once instead of until a reload. A turn the worker has
		// already announced is genuine work and keeps showing.
		it.each(['nothing else running', 'a turn the worker already announced'] as const)(
			'settles the page once a Stop withdrew every send it was pressed on, with %s', async other => {
				const test = stopping(null);
				test.deps.update(s => ({ ...s, isStreaming: false }));
				feedController.start('sess-1');
				feed.onEvent!({ type: 'caught_up', seq: 0 });
				expect(await test.sender.sendMessage('A')).toBe(true);
				expect(await test.sender.sendMessage('B')).toBe(true);
				const [a, b] = test.getState().localSendIntent!.commandIds!;
				expect(test.getState().isStreaming).toBe(true);
				test.sender.stopGeneration();
				const announced = other === 'a turn the worker already announced';
				if (announced) {
					// The WS `start` of a turn none of these sends began, ahead of its feed.
					test.deps.update(s => ({ ...s, isStreaming: true, optimisticStreaming: true }));
					feedController.noteTurnStart('sess-1');
				}
				event('queued_message.withdrawn', 'turn-queued-a', 1, { command_id: a, message_id: 'turn-queued-a' });
				vi.advanceTimersByTime(300);
				// B may still run: the page keeps showing it is about to.
				expect(test.getState().isStreaming).toBe(true);
				event('queued_message.withdrawn', 'turn-queued-b', 2, { command_id: b, message_id: 'turn-queued-b' });
				vi.advanceTimersByTime(300);
				let state = test.getState();
				expect(state.stopRequestedTurnId).toBeNull();
				expect(state.isStreaming).toBe(announced);
				expect(state.optimisticStreaming).toBe(announced);
				vi.advanceTimersByTime(10000);
				state = test.getState();
				expect(state.isStreaming).toBe(announced);
				expect(state.stopTimedOutTurnId).toBeNull();
				expect(state.stopTimedOutCommandId ?? null).toBeNull();
				feed.onEvent!({ type: 'interaction.expired', id: 'expiry', seq: 3, session_id: 'sess-1', request_id: 'absent' });
				vi.advanceTimersByTime(300);
				expect(test.getState().isStreaming).toBe(announced);
			});

		it('names a Stop pressed on sends by their receipt even after a turn started elsewhere', async () => {
			const test = stopping(null);
			test.deps.update(s => ({ ...s, isStreaming: false }));
			feedController.start('sess-1');
			feed.onEvent!({ type: 'caught_up', seq: 0 });
			expect(await test.sender.sendMessage('A')).toBe(true);
			const [a] = test.getState().localSendIntent!.commandIds!;
			test.sender.stopGeneration();
			event('turn.started', 'turn-u', 1);
			event('message.user', 'turn-u', 2, { command_id: 'client-from-another-device', content: 'U' });
			vi.advanceTimersByTime(300);
			expect(test.getState().stopRequestedTurnId).toBe(STOP_TURN_NOT_NAMED);
			event('turn.completed', 'turn-u', 3);
			event('turn.started', 'turn-a', 4);
			event('message.user', 'turn-a', 5, { command_id: a, content: 'A' });
			vi.advanceTimersByTime(300);
			expect(test.getState().stopRequestedTurnId).toBe('turn-a');
		});

		// Review round 4 S3: after the timeout, a Stop hands off only within the sends it
		// was pressed on, never to one sent after it.
		it('never hands a timed-out Stop to a send made after it', async () => {
			const test = stopping(null);
			test.deps.update(s => ({ ...s, isStreaming: false }));
			feedController.start('sess-1');
			feed.onEvent!({ type: 'caught_up', seq: 0 });
			expect(await test.sender.sendMessage('A')).toBe(true);
			const [a] = test.getState().localSendIntent?.commandIds ?? [];
			event('turn.started', 'turn-a', 1);
			event('message.user', 'turn-a', 2, { command_id: a, content: 'A' });
			vi.advanceTimersByTime(300);
			expect(await test.sender.sendMessage('B')).toBe(true);
			const [b] = test.getState().localSendIntent!.commandIds!;
			event('turn.completed', 'turn-a', 3);
			vi.advanceTimersByTime(300);

			// B's WS start arrives ahead of its feed; the Stop times out against B.
			test.deps.update(s => ({ ...s, isStreaming: true, optimisticStreaming: true }));
			test.sender.stopGeneration();
			vi.advanceTimersByTime(10000);
			expect(test.getState().stopTimedOutCommandId).toBe(b);
			expect(await test.sender.sendMessage('E')).toBe(true);
			const e = test.getState().localSendIntent!.commandIds!.at(-1)!;
			expect(e).not.toBe(b);

			event('queued_message.withdrawn', 'turn-queued-b', 4, { command_id: b, message_id: 'turn-queued-b' });
			let state = test.getState();
			expect(state.stopTimedOutCommandId).toBeNull();
			expect(state.stopTimedOutTurnId).toBeNull();
			event('turn.started', 'turn-e', 5);
			event('message.user', 'turn-e', 6, { command_id: e, content: 'E' });
			vi.advanceTimersByTime(300);
			state = test.getState();
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(false);
		});

		// The socket verdict of a timed-out Unsend never came; the durable receipt did.
		it('hands the words and files of a timed-out Unsend back on its withdrawal receipt', async () => {
			const test = stopping(null);
			feedController.start('sess-1');
			feed.onEvent!({ type: 'caught_up', seq: 0 });
			expect(await test.sender.sendMessage('A')).toBe(true);
			const [a] = test.getState().localSendIntent?.commandIds ?? [];
			event('turn.started', 'turn-a', 1);
			event('message.user', 'turn-a', 2, { command_id: a, content: 'A' });
			vi.advanceTimersByTime(300);
			expect(await test.sender.sendMessage('B', { pendingUploadPaths: ['/uploads/b.pdf'] })).toBe(true);
			const b = test.getState().localSendIntent!.commandIds!.at(-1)!;
			vi.advanceTimersByTime(10000); // admission's own timeout, then the queue row is ours
			const row = test.getState().queuedMessages.find(m => m.clientMessageId === b)!;
			test.sender.removeQueuedMessage(row.id);
			vi.advanceTimersByTime(10000);
			expect(test.getState().error).toContain('has not been withdrawn');
			expect(pendingQueue.hasSendUploads(b)).toBe(true);

			event('queued_message.withdrawn', 'turn-queued-b', 3, { command_id: b, message_id: 'turn-queued-b' });
			const state = test.getState();
			expect(pendingQueue.hasSendUploads(b)).toBe(false);
			expect(state.pendingRestorePrompt).toBe('B');
			expect(state.pendingRestoreUploadPaths).toEqual(['/uploads/b.pdf']);
			expect(state.queuedMessages.some(m => m.clientMessageId === b)).toBe(false);
			expect(state.error).toBeNull();
		});

		// Review round 3 S5: a compact-and-send whose reply was lost may have been
		// accepted, so it stays the next send to run; only a refusal retires it.
		it.each([
			['its reply was lost', () => apiMocks.post.mockRejectedValueOnce(new TypeError('Failed to fetch')), 'b'],
			['its reply was unreadable', () => apiMocks.post.mockRejectedValueOnce(new SyntaxError('Unexpected end of JSON input')), 'b'],
			['the server failed after it', () => apiMocks.post.mockRejectedValueOnce({ detail: 'Bad gateway', status: 502, body: null }), 'b'],
			// Round 4 S5: the owning worker took it, then its answer was lost (MaybeApplied).
			['the owner may have taken it', () => apiMocks.post.mockRejectedValueOnce({ detail: 'did not answer in time', status: 504, body: null }), 'b'],
			['the worker refused it', () => apiMocks.post.mockRejectedValueOnce({ detail: 'No capable device online', status: 409, body: null }), 'c'],
			['the worker queued nothing', () => apiMocks.post.mockResolvedValueOnce({ turn_id: 'compact-only', session_id: 'sess-1' }), 'c'],
		] as const)('keeps a compact-and-send in the run unless refused: %s', async (_case, answer, expected) => {
			sessionStorage.clear();
			const test = stopping(null);
			test.deps.update(s => ({ ...s, isStreaming: false }));
			feedController.start('sess-1');
			feed.onEvent!({ type: 'caught_up', seq: 0 });
			expect(await test.sender.sendMessage('A')).toBe(true);
			const [a] = test.getState().localSendIntent?.commandIds ?? [];
			event('turn.started', 'turn-a', 1);
			event('message.user', 'turn-a', 2, { command_id: a, content: 'A' });
			vi.advanceTimersByTime(300);
			answer();
			// Round 6 S5: only a refusal fails into the composer's restore path.
			const sent = test.sender.sendMessage('B', { compactFirst: true });
			if (expected === 'b') expect(await sent).toBe(true);
			else await expect(sent).rejects.toBeDefined();
			const b = apiMocks.post.mock.calls.at(-1)![1].then_send.client_message_id as string;
			expect(await test.sender.sendMessage('C')).toBe(true);
			const c = test.getState().localSendIntent!.commandIds!.at(-1)!;
			expect(test.getState().localSendIntent?.commandIds).toEqual(expected === 'b' ? [b, c] : [c]);
			event('turn.completed', 'turn-a', 3);
			vi.advanceTimersByTime(300);

			// The next turn's WS start arrives ahead of its feed (as the `start` handler sets it).
			test.deps.update(s => ({ ...s, isStreaming: true, optimisticStreaming: true }));
			test.sender.stopGeneration();
			vi.advanceTimersByTime(10000);
			const next = expected === 'b' ? b : c;
			expect(test.getState().stopTimedOutCommandId).toBe(next);
			event('turn.started', 'turn-next', 4);
			event('message.user', 'turn-next', 5, { command_id: next, content: 'next' });
			vi.advanceTimersByTime(300);
			const state = test.getState();
			expect(state.stopTimedOutTurnId).toBe('turn-next');
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);
		});

		it('keeps a retried compact-and-send in its place in the run', async () => {
			sessionStorage.clear();
			const test = stopping(null);
			test.deps.update(s => ({ ...s, isStreaming: false }));
			feedController.start('sess-1');
			feed.onEvent!({ type: 'caught_up', seq: 0 });
			expect(await test.sender.sendMessage('A')).toBe(true);
			const [a] = test.getState().localSendIntent?.commandIds ?? [];
			event('turn.started', 'turn-a', 1);
			event('message.user', 'turn-a', 2, { command_id: a, content: 'A' });
			vi.advanceTimersByTime(300);
			apiMocks.post.mockRejectedValueOnce(new TypeError('Failed to fetch'));
			expect(await test.sender.sendMessage('B', { compactFirst: true })).toBe(true);
			const b = apiMocks.post.mock.calls.at(-1)![1].then_send.client_message_id as string;
			// The retry is the same command (the worker takes it once), not a second send.
			apiMocks.post.mockResolvedValueOnce({ turn_id: 'compact', queued_turn_id: 'q-b', session_id: 'sess-1' });
			expect(await test.sender.sendMessage('B', { compactFirst: true })).toBe(true);
			expect(apiMocks.post.mock.calls.at(-1)![1].then_send.client_message_id).toBe(b);
			// ...and one chip, not a second one beside the unconfirmed first.
			expect(test.getState().queuedMessages.filter(m => m.clientMessageId === b)).toHaveLength(1);
			expect(await test.sender.sendMessage('C')).toBe(true);
			const c = test.getState().localSendIntent!.commandIds!.at(-1)!;
			expect(test.getState().localSendIntent?.commandIds).toEqual([b, c]);
		});

		// Review round 6 S5: a compact-and-send the worker may have taken takes the
		// same unconfirmed path as an ordinary send whose answer was lost. Its chip
		// stays (Unsend recovers the words), nothing is handed back to resend under
		// a new command id the worker cannot dedupe, and it does not fail into the
		// composer's restore path, so it cannot run twice.
		it.each([
			['its reply was lost', () => apiMocks.post.mockRejectedValueOnce(new TypeError('Failed to fetch'))],
			['the owner may have taken it', () => apiMocks.post.mockRejectedValueOnce({ detail: 'did not answer in time', status: 504, body: null })],
		] as const)('keeps a compact-and-send unconfirmed, never handed back to resend, when %s', async (_case, answer) => {
			sessionStorage.clear();
			const test = stopping(null);
			test.deps.update(s => ({ ...s, isStreaming: false }));
			feedController.start('sess-1');
			feed.onEvent!({ type: 'caught_up', seq: 0 });
			expect(await test.sender.sendMessage('A')).toBe(true);
			const [a] = test.getState().localSendIntent?.commandIds ?? [];
			event('turn.started', 'turn-a', 1);
			event('message.user', 'turn-a', 2, { command_id: a, content: 'A' });
			vi.advanceTimersByTime(300);
			answer();
			// Resolves as sent: the composer restores words only on false or a throw.
			expect(await test.sender.sendMessage('B', { compactFirst: true })).toBe(true);
			const b = apiMocks.post.mock.calls.at(-1)![1].then_send.client_message_id as string;
			let state = test.getState();
			expect(state.queuedMessages.filter(m => m.clientMessageId === b))
				.toEqual([expect.objectContaining({ content: 'B', unconfirmed: true })]);
			expect(state.pendingRestorePrompt ?? null).toBeNull();
			expect(state.error).toMatch(/not confirmed/);

			// Recovery through an ordinary Send is a new message, and B is untouched.
			expect(await test.sender.sendMessage('C')).toBe(true);
			const c = test.getState().localSendIntent!.commandIds!.at(-1)!;
			expect(test.getState().queuedMessages.map(m => m.clientMessageId)).toEqual([b, c]);
			expect(test.getState().localSendIntent?.commandIds).toEqual([b, c]);

			// Past the compact retry window B is still shown, unconfirmed, and next to run.
			vi.advanceTimersByTime(5 * 60 * 1000 + 1000);
			state = test.getState();
			expect(state.queuedMessages.find(m => m.clientMessageId === b)?.unconfirmed).toBe(true);
			expect(state.pendingRestorePrompt ?? null).toBeNull();
			expect(state.localSendIntent?.commandIds).toEqual([b, c]);
			// B was sent to the worker once, under one command id.
			expect(apiMocks.post.mock.calls.filter(call => call[1]?.then_send?.client_message_id === b)).toHaveLength(1);
			// Its receipt settles it: a Stop pressed now is on C, the send still to run.
			event('turn.completed', 'turn-a', 3);
			event('turn.started', 'turn-b', 4);
			event('message.user', 'turn-b', 5, { command_id: b, content: 'B' });
			vi.advanceTimersByTime(300);
			test.sender.stopGeneration();
			expect(test.getState().stopRequestedTurnId).toBe('turn-b');
		});

		// Review round 7 S7: a queued send keeps its attachments until a confirmed
		// withdrawal hands them back, so the recovered resend still transfers the
		// file: a compact-and-send whose answer was lost, and an ordinary queued send.
		it.each(['a compact-and-send whose reply was lost', 'an ordinary queued send'] as const)(
			'hands back the file chips and upload fields of %s once its withdrawal is confirmed', async kind => {
				sessionStorage.clear();
				const test = stopping(null);
				const handlers = createMessageHandlers(test.deps as unknown as MessageHandlerDeps);
				test.deps.update(s => ({ ...s, isStreaming: false }));
				feedController.start('sess-1');
				feed.onEvent!({ type: 'caught_up', seq: 0 });
				expect(await test.sender.sendMessage('A')).toBe(true);
				const [a] = test.getState().localSendIntent?.commandIds ?? [];
				event('turn.started', 'turn-a', 1);
				event('message.user', 'turn-a', 2, { command_id: a, content: 'A' });
				vi.advanceTimersByTime(300);
				const path = '/uploads/staged/report.pdf';
				const reference = { owner_id: 'worker-1', event_id: 'evt-1', index: 0, path };
				const attachments = { pendingUploadPaths: [path], pendingUploadReferences: [reference] };
				const prompt = `Read @${path}`;
				if (kind === 'an ordinary queued send') {
					expect(await test.sender.sendMessage(prompt, attachments)).toBe(true);
				} else {
					apiMocks.post.mockRejectedValueOnce(new TypeError('Failed to fetch'));
					expect(await test.sender.sendMessage(prompt, { compactFirst: true, ...attachments })).toBe(true);
				}
				const b = test.getState().localSendIntent!.commandIds!.at(-1)!;
				const chip = test.getState().queuedMessages.find(m => m.clientMessageId === b)!;
				// Nothing is handed back while the send may still run.
				expect(test.getState().pendingRestoreUploadPaths ?? null).toBeNull();

				test.sender.removeQueuedMessage(chip.id);
				expect(test.getState().pendingRestoreUploadPaths ?? null).toBeNull();
				handlers.handleMessage({ type: 'queued_message_removal', session_id: 'sess-1', client_message_id: b, verdict: 'withdrawn' });
				const state = test.getState();
				expect(state.pendingRestorePrompt).toBe(prompt);
				expect(state.pendingRestoreUploadPaths).toEqual([path]);
				expect(state.pendingRestoreUploadReferences).toEqual([reference]);
				// The composer rebuilds the file chip, reference included...
				const doc = restoreMessageDocument(state.pendingRestorePrompt!, state.pendingRestoreUploadPaths, state.pendingRestoreUploadReferences);
				expect(doc.content![0].content).toContainEqual(expect.objectContaining({
					type: 'fileChip', attrs: expect.objectContaining({ path, uploadReference: reference }) }));
				// ...so the resend carries the upload fields the executing worker needs.
				expect(await test.sender.sendMessage(state.pendingRestorePrompt!, {
					pendingUploadPaths: state.pendingRestoreUploadPaths, pendingUploadReferences: state.pendingRestoreUploadReferences })).toBe(true);
				const resend = test.wsConn.send.mock.calls.findLast(([m]) => m.type === 'query')![0];
				expect(resend).toMatchObject({ prompt, upload_paths: [path], upload_references: [reference] });
			});

		// Review round 8 S7: a send still waiting to run never loses its attachments,
		// however many attachment sends queue behind a long turn.
		it('hands back the attachments of the oldest of 51 queued sends once it is withdrawn', async () => {
			const test = stopping(null);
			const handlers = createMessageHandlers(test.deps as unknown as MessageHandlerDeps);
			test.deps.update(s => ({ ...s, isStreaming: true }));
			const sent: { b: string; path: string }[] = [];
			for (let i = 0; i < 51; i++) {
				const path = `/uploads/staged/file-${i}.pdf`;
				expect(await test.sender.sendMessage(`Read @${path}`, { pendingUploadPaths: [path],
					pendingUploadReferences: [{ owner_id: 'worker-1', event_id: `evt-${i}`, index: 0, path }] })).toBe(true);
				sent.push({ b: test.getState().localSendIntent!.commandIds!.at(-1)!, path });
			}
			const [oldest] = sent;
			const chip = test.getState().queuedMessages.find(m => m.clientMessageId === oldest.b)!;
			test.sender.removeQueuedMessage(chip.id);
			handlers.handleMessage({ type: 'queued_message_removal', session_id: 'sess-1', client_message_id: oldest.b, verdict: 'withdrawn' });
			const state = test.getState();
			expect(state.pendingRestorePrompt).toBe(`Read @${oldest.path}`);
			expect(state.pendingRestoreUploadPaths).toEqual([oldest.path]);
			expect(state.pendingRestoreUploadReferences).toEqual([expect.objectContaining({ event_id: 'evt-0', path: oldest.path })]);
		});

		// Review round 2 S4: nothing still waiting to run is ever dropped from the
		// run, however many messages queue behind a turn whose feed is late.
		it('keeps the turn\'s send however many messages queue behind it', async () => {
			const test = stopping(null);
			test.deps.update(s => ({ ...s, isStreaming: false }));
			expect(await test.sender.sendMessage('A')).toBe(true);
			const [a] = test.getState().localSendIntent?.commandIds ?? [];
			test.deps.update(s => ({ ...s, isStreaming: true }));
			for (let i = 1; i <= 21; i++) expect(await test.sender.sendMessage(`Q${i}`)).toBe(true);
			expect.soft(test.getState().localSendIntent?.commandIds).toHaveLength(22);
			expect.soft(test.getState().localSendIntent?.commandIds?.[0]).toBe(a);

			test.sender.stopGeneration();
			vi.advanceTimersByTime(10000);
			expect(test.getState().stopTimedOutCommandId).toBe(a);
			feedController.start('sess-1');
			event('turn.started', 'turn-a', 1);
			event('message.user', 'turn-a', 2, { command_id: a, content: 'A' });
			feed.onEvent!({ type: 'caught_up', seq: 2 });
			vi.advanceTimersByTime(300);
			const state = test.getState();
			expect(state.stopTimedOutTurnId).toBe('turn-a');
			expect(stopRecoveryAppliesToTurn(state.stopTimedOutTurnId, state.liveTurnId)).toBe(true);
		});
	});

	it.each(['turn-1', null])('still recovers when a Stop on turn %s could not leave the page, without recording a Stop', liveTurnId => {
		const test = stopping(liveTurnId);
		test.wsConn.send.mockReturnValue(false);
		test.sender.stopGeneration();
		expect(test.getState().stopRequestedTurnId ?? null).toBeNull();
		vi.advanceTimersByTime(10000);
		expect(test.getState().isStreaming).toBe(false);
		expect(test.getState().stopTimedOutTurnId).toBe(liveTurnId ?? STOP_TURN_NOT_NAMED);
	});

	it.each(['turn-1', null])('does not let an unsent Stop on turn %s recover a turn the feed named later', liveTurnId => {
		const test = stopping(liveTurnId);
		test.wsConn.send.mockReturnValue(false);
		test.sender.stopGeneration();
		test.deps.update(s => ({ ...s, liveTurnId: 'turn-2', isStreaming: true }));
		vi.advanceTimersByTime(10000);
		expect(test.getState().isStreaming).toBe(true);
		expect(test.getState().stopTimedOutTurnId ?? null).toBeNull();
	});

	it.each(['switch', 'new'] as const)('clears timed-out recovery on %s navigation before another Stop', async mode => {
		const test = stopping();
		test.sender.stopGeneration();
		vi.advanceTimersByTime(10000);
		expect(test.getState().stopTimedOutTurnId).toBe('turn-1');
		const switcher = navigator(test);
		try {
			if (mode === 'switch') await switcher.switchSession('sess-2');
			else switcher.newChat();
			expect(test.getState().stopRequestedTurnId).toBeNull();
			expect(test.getState().stopTimedOutTurnId).toBeNull();
			test.deps.update(s => ({ ...s, sessionId: 'sess-2', liveTurnId: 'turn-2', isStreaming: true }));
			test.sender.stopGeneration();
			expect(test.getState().stopRequestedTurnId).toBe('turn-2');
			expect(test.getState().stopTimedOutTurnId).toBeNull();
		} finally {
			switcher.destroy();
		}
	});

	it('does not let the old timer recover a chat opened while Stop was pending', async () => {
		const test = stopping();
		test.sender.stopGeneration();
		const switcher = navigator(test);
		try {
			await switcher.switchSession('sess-2');
			test.deps.update(s => ({ ...s, liveTurnId: 'turn-2', isStreaming: true }));
			vi.advanceTimersByTime(10000);
			expect(test.getState().isStreaming).toBe(true);
			expect(test.getState().stopTimedOutTurnId).toBeNull();
		} finally {
			switcher.destroy();
		}
	});

	it('does not let the old timer recover a started successor', () => {
		const test = stopping();
		test.sender.stopGeneration();
		test.deps.update(s => ({ ...s, liveTurnId: 'turn-2', isStreaming: true }));
		vi.advanceTimersByTime(10000);
		expect(test.getState().isStreaming).toBe(true);
		expect(test.getState().stopTimedOutTurnId ?? null).toBeNull();
	});
});

/**
 * Restored-session race guard (e2e Bug A).
 *
 * init() adopts a persisted sessionId BEFORE its history has rendered — the UI
 * shows the "New Chat" empty state while _state.sessionId silently points at an
 * old session. A send fired in that window continues the invisible old session.
 * sendMessage must wait for the restore's initial history load to settle
 * (isRestoringSession → false) before targeting the session, and refuse with a
 * clear error if it never settles.
 */
describe('message-sender restored-session race guard', () => {
	function querySends(wsConn: { send: ReturnType<typeof vi.fn> }) {
		return wsConn.send.mock.calls.filter(([m]) => (m as any)?.type === 'query');
	}

	it('waits for the restore to settle, then sends into the restored session', async () => {
		vi.useFakeTimers();
		try {
			const { deps, wsConn } = makeDeps(baseState({
				sessionId: 'restored-1',
				messages: [],
				isRestoringSession: true,
			} as any));
			const sender = createMessageSender(deps);

			const pending = sender.sendMessage('hello restored');

			// Still restoring → the query must NOT have gone out yet.
			await vi.advanceTimersByTimeAsync(300);
			expect(querySends(wsConn)).toHaveLength(0);

			// History lands (poll applied) and the restore settles.
			deps.update(s => ({
				...s,
				isRestoringSession: false,
				messages: [{ id: 'm1', role: 'user', content: 'earlier' } as any],
			}));
			await vi.advanceTimersByTimeAsync(200);

			const result = await pending;
			expect(result).toBe(true);
			const sends = querySends(wsConn);
			expect(sends).toHaveLength(1);
			expect((sends[0][0] as any).session_id).toBe('restored-1');
		} finally {
			vi.useRealTimers();
		}
	});

	// #1077 review: the composer checked its chat before calling the store; New
	// chat pressed while the store waited on the restore moved the send there.
	it('sends nowhere when the caller\'s chat changed during the restore', async () => {
		vi.useFakeTimers();
		try {
			const { deps, wsConn, getState } = makeDeps(baseState({
				sessionId: 'restored-1',
				messages: [],
				isRestoringSession: true,
			} as any));
			const sender = createMessageSender(deps);

			const pending = sender.sendMessage('meant for restored-1', {
				stillAtDestination: () => getState().sessionId === 'restored-1',
			});
			await vi.advanceTimersByTimeAsync(300);
			// New chat: the restore is called off and the compose is empty.
			deps.update(s => ({ ...s, sessionId: null, isRestoringSession: false, messages: [], title: 'New Chat' }));
			await vi.advanceTimersByTimeAsync(200);

			expect(await pending).toBe(false);
			expect(querySends(wsConn)).toHaveLength(0);
			// The caller says why; the store sets no error of its own.
			expect(getState().error).toBeFalsy();
		} finally {
			vi.useRealTimers();
		}
	});

	it('refuses the send when the restore never settles', async () => {
		vi.useFakeTimers();
		try {
			const { deps, wsConn, getState } = makeDeps(baseState({
				sessionId: 'restored-1',
				messages: [],
				isRestoringSession: true,
			} as any));
			const sender = createMessageSender(deps);

			const pending = sender.sendMessage('hello stuck');
			await vi.advanceTimersByTimeAsync(6000);

			const result = await pending;
			expect(result).toBe(false);
			expect(querySends(wsConn)).toHaveLength(0);
			expect(getState().error).toMatch(/loading/i);
		} finally {
			vi.useRealTimers();
		}
	});
});

describe('createWorktree remote-only compose', () => {
	beforeEach(() => {
		apiMocks.post.mockReset();
		apiMocks.post.mockResolvedValue({
			session_id: 'ses-wt',
			branch_name: 'feat/x',
			base_branch: 'main',
			worktree_path: '/remote/wt',
			status: 'ok',
		});
	});

	it('posts project_v2_id and omits pending_upload_paths', async () => {
		const { deps } = makeDeps(baseState({
			project: '',
			projectV2Id: 'pv2-remote',
			worktreeBranch: 'feat/x',
			worktreeIntent: 'worktree',
		}));
		const sender = createMessageSender(deps);

		await sender.createWorktree('hello');

		expect(api.post).toHaveBeenCalledTimes(1);
		const [path, body] = apiMocks.post.mock.calls[0];
		expect(path).toBe('/sessions/with-worktree');
		expect(body.project_v2_id).toBe('pv2-remote');
		expect(body.project_id).toBeUndefined();
		expect(body.pending_upload_paths).toBeUndefined();
	});

	it('refuses uploads before POSTing when there is no local project', async () => {
		const { deps, getState } = makeDeps(baseState({
			project: '',
			projectV2Id: 'pv2-remote',
			worktreeBranch: 'feat/x',
			worktreeIntent: 'worktree',
		}));
		const sender = createMessageSender(deps);

		await sender.createWorktree('hello', ['/tmp/upload.txt']);

		expect(apiMocks.post).not.toHaveBeenCalled();
		expect(getState().worktreeError).toBe(ATTACHMENTS_NEED_RUNS_ON);
	});

	it('sends a chip staged before the project was picked to the worker that has it', async () => {
		// Attached with no project, then a project only another worker has
		// checked out: the server lifts the owner's chip to that worker.
		apiMocks.post.mockResolvedValue({ session_id: 'new-remote' });
		const { deps } = makeDeps(baseState({
			project: '',
			projectV2Id: 'pv2-remote',
			worktreeBranch: 'feat/x',
			worktreeIntent: 'worktree',
			deviceIntent: { id: 'runner-1', name: 'Runner' },
		}));
		const sender = createMessageSender(deps);

		await sender.createWorktree('hello', ['/workspace/chat-uploads/shot.png']);

		const [, body] = apiMocks.post.mock.calls[0];
		expect(body.pending_upload_paths).toEqual(['/workspace/chat-uploads/shot.png']);
		expect(body.target_instance_id).toBe('runner-1');
	});

	it('still posts project_id for a local project and may include uploads', async () => {
		const { deps } = makeDeps(baseState({
			project: 'proj-1',
			projectV2Id: 'pv2-local',
			worktreeBranch: 'feat/x',
			worktreeIntent: 'worktree',
		}));
		const sender = createMessageSender(deps);

		await sender.createWorktree('hello', ['/tmp/upload.txt']);

		const body = apiMocks.post.mock.calls[0][1];
		expect(body.project_id).toBe('proj-1');
		expect(body.project_v2_id).toBeUndefined();
		expect(body.pending_upload_paths).toEqual(['/tmp/upload.txt']);
	});

	// #1636: the created session's first message can still be refused (no
	// connection); the send reports that so the composer keeps the text.
	it('resolves null when the first message on the created session is refused', async () => {
		const { deps, getState } = makeDeps(baseState({
			project: 'proj-1', worktreeBranch: 'feat/x', worktreeIntent: 'worktree',
		}));
		const inner = deps.getActiveSession().sendMessage as ReturnType<typeof vi.fn>;
		inner.mockResolvedValueOnce(false);
		expect(await createMessageSender(deps).createWorktree('hello')).toBeNull();
		expect(inner).toHaveBeenCalledWith('hello', expect.objectContaining({ skipWorktreeSetup: true }));
		expect(getState().sessionId).toBe('ses-wt');
	});
});


/**
 * A first send from an unbound compose (no sessionId) must invalidate the
 * shared '__new_chat__' ephemeral entry — it holds the new-chat draft, and a
 * stale one made the NEXT New Chat restore the previous chat's prompt into the
 * composer. The invalidation has to fire on EVERY creation path, including the
 * worktree branches that return before the plain WS query path.
 */
describe('sendMessage clears the new-chat compose cache on first send', () => {
	const firstSendCases: Array<[string, Partial<ActiveSessionState>]> = [
		['plain local query', { worktreeIntent: 'local', sessionId: null, messages: [] }],
		['auto worktree creation', {
			worktreeIntent: 'worktree', sessionId: null, worktreeBranch: '', messages: [],
		}],
		['existing-worktree creation', {
			worktreeIntent: 'worktree', sessionId: null, messages: [],
			worktreeMode: 'existing', worktreeId: 'wt-1',
		}],
	];
	it.each(firstSendCases)('clears __new_chat__ for %s', async (_name, overrides) => {
		const { deps } = makeDeps(baseState({ ...overrides }));
		const sender = createMessageSender(deps);

		await sender.sendMessage('first message');

		expect(deps.sessionEphemeralCache.remove).toHaveBeenCalledWith('__new_chat__');
	});

	it('does NOT clear __new_chat__ on a follow-up send to an existing session', async () => {
		const { deps } = makeDeps(baseState({
			worktreeIntent: 'local',
			sessionId: 'existing-session',
			title: 'Existing',
			messages: [{ id: 'user-1', role: 'user', content: 'earlier' } as any],
		}));
		const sender = createMessageSender(deps);

		await sender.sendMessage('follow up');

		expect(deps.sessionEphemeralCache.remove).not.toHaveBeenCalled();
	});
});

describe('sendMessage remote-only compose', () => {
	it('sends project_v2_id, and refuses files with no worker picked', async () => {
		const { deps, wsConn } = makeDeps(baseState({
			project: '',
			projectV2Id: 'pv2-remote',
			worktreeIntent: 'local',
			sessionId: null,
			messages: [],
		}));
		const sender = createMessageSender(deps);

		expect(await sender.sendMessage('hello remote', { pendingUploadPaths: ['/tmp/a.txt'] })).toBe(false);
		expect(wsConn.send).not.toHaveBeenCalled();

		await sender.sendMessage('hello remote');
		const querySends = wsConn.send.mock.calls.filter(([m]) => (m as any)?.type === 'query');
		expect(querySends).toHaveLength(1);
		const frame = querySends[0][0] as any;
		expect(frame.project_v2_id).toBe('pv2-remote');
		expect(frame.project).toBeUndefined();
		expect(frame.upload_paths).toBeUndefined();
	});
});


/**
 * The optimistic pending bubble and the × that unsends it. Both edges exist
 * because the local `queued-local-*` id is private to this tab: the server has
 * never heard of it, and its own replace-all `queue_updated` snapshots are the
 * only thing that can retire it.
 */
describe('message-sender pending-bubble edges', () => {
	function streamingState() {
		return baseState({
			worktreeIntent: 'local',
			sessionId: 'ses-1',
			isStreaming: true,
			title: 'Existing chat',
			messages: [{ id: 'u0', role: 'user', content: 'earlier' } as any],
		});
	}

	beforeEach(() => {
		pendingQueue.reset('ses-1', true);
	});

	it('keeps a new command echo even when an unrelated snapshot races the send', async () => {
		// This snapshot predates the command id: it cannot admit this send even
		// when its text is identical. Text is not a send identity.
		const { deps, getState, wsConn } = makeDeps(streamingState());
		// Deliver after sendMessage records dispatchedAt, while it reads state.
		// Preloading before send only passed when both Date.now calls happened
		// in the same millisecond; an older snapshot must not suppress a new send.
		let delivered = false;
		deps.getState = () => {
			if (!delivered) {
				delivered = true;
				pendingQueue.noteAuthoritative('ses-1', [
					{ id: 'turn-q', content: 'answer this too', queuedAt: 1 },
				]);
			}
			return getState();
		};
		const sender = createMessageSender(deps);

		const result = await sender.sendMessage('answer this too');

		expect(result).toBe(true);
		expect(getState().queuedMessages).toHaveLength(1);
		expect(getState().queuedMessages[0].clientMessageId).toMatch(/^client-/);
		// Nor on the transcript (#2016): the turn is live, so the steer's own
		// `message.user` is the only copy that may land there.
		expect(getState().messages.map((m) => m.id)).toEqual(['u0']);
		// The send itself still goes out.
		expect(wsConn.send.mock.calls.filter(([m]) => (m as any)?.type === 'query')).toHaveLength(1);
	});

	it('does not suppress a new send with an older authoritative snapshot', async () => {
		const clock = vi.spyOn(Date, 'now').mockReturnValue(1000);
		try {
			const { deps, getState } = makeDeps(streamingState());
			pendingQueue.noteAuthoritative('ses-1', [
				{ id: 'earlier-turn', content: 'older prompt', queuedAt: 1 },
			]);
			clock.mockReturnValue(1001);
			const sender = createMessageSender(deps);
			expect(await sender.sendMessage('answer this too')).toBe(true);
			expect(getState().queuedMessages).toHaveLength(1);
			expect(getState().queuedMessages[0].content).toBe('answer this too');
		} finally {
			clock.mockRestore();
		}
	});

	it('unsends a server row by naming it', async () => {
		const { deps, wsConn, getState } = makeDeps(streamingState());
		deps.update((s) => ({
			...s,
			queuedMessages: [{ id: 'turn-q', content: 'nope', queuedAt: 1 }],
		}));
		const sender = createMessageSender(deps);

		expect(sender.removeQueuedMessage('turn-q')).toBeNull();

		expect(getState().queuedMessages).toHaveLength(1);
		expect(getState().queuedMessages[0].status).toBe('cancelling');
		expect(wsConn.send).toHaveBeenCalledWith({
			type: 'remove_queued_message',
			message_id: 'turn-q',
			client_message_id: undefined,
			session_id: 'ses-1',
		});
	});

	it('cancels the stable send identity after 15 seconds without awaiting a queue acknowledgement', async () => {
		const { deps, wsConn, getState } = makeDeps(streamingState());
		const sender = createMessageSender(deps);
		await sender.sendMessage('take it back');
		const localId = getState().queuedMessages[0].id;
		wsConn.send.mockClear();

		const clock = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 16000);
		try { sender.removeQueuedMessage(localId); } finally { clock.mockRestore(); }

		expect(getState().queuedMessages).toHaveLength(1);
		expect(getState().queuedMessages[0].status).toBe('cancelling');
		expect(wsConn.send).toHaveBeenCalledExactlyOnceWith({
			type: 'remove_queued_message', message_id: localId,
			client_message_id: localId, session_id: 'ses-1',
		});
		const rows = [{ id: 'turn-q', clientMessageId: localId, content: 'take it back', queuedAt: 2 }];
		pendingQueue.noteAuthoritative('ses-1', rows);
		expect(pendingQueue.reconcile('ses-1', rows)).toEqual([{ ...rows[0], status: 'cancelling' }]);
		pendingQueue.applyRemovalVerdict('ses-1', localId, 'withdrawn');
		expect(pendingQueue.reconcile('ses-1', rows)).toHaveLength(0);
	});

	it('keeps the chip and draft intact when the cancellation frame cannot be sent', async () => {
		const { deps, wsConn, getState } = makeDeps(streamingState());
		const sender = createMessageSender(deps);
		await sender.sendMessage('do not lose me');
		const entry = getState().queuedMessages[0];
		wsConn.send.mockReturnValue(false);
		expect(sender.removeQueuedMessage(entry.id)).toBeNull();
		expect(getState().queuedMessages).toEqual([entry]);
		expect(getState().error).toMatch(/cancellation was sent/);
		expect(pendingQueue.reconcile('ses-1', [entry])).toEqual([entry]);
	});

	it('makes an unacknowledged send removable and retries cancellation after a lost verdict', async () => {
		vi.useFakeTimers();
		try {
			const { deps, getState, wsConn } = makeDeps(streamingState());
			const sender = createMessageSender(deps);
			await sender.sendMessage('keep my words');
			vi.advanceTimersByTime(10_000);
			const entry = getState().queuedMessages[0];
			expect(entry.unconfirmed).toBe(true);
			expect(getState().error).toContain('Sending was not confirmed');
			sender.removeQueuedMessage(entry.id);
			expect(getState().queuedMessages[0].status).toBe('cancelling');
			vi.advanceTimersByTime(10_000);
			expect(getState().queuedMessages[0].status).toBeUndefined();
			expect(getState().error).toContain('Cancellation was not confirmed');
			sender.removeQueuedMessage(entry.id);
			expect(wsConn.send.mock.calls.filter(([m]) => m.type === 'remove_queued_message')).toHaveLength(2);
		} finally { pendingQueue.reset('ses-1', true); vi.useRealTimers(); }
	});

	it('ignores an × for a message that is no longer pending', () => {
		const { deps, wsConn } = makeDeps(streamingState());
		const sender = createMessageSender(deps);

		expect(sender.removeQueuedMessage('turn-gone')).toBeNull();

		expect(wsConn.send).not.toHaveBeenCalled();
	});
});

describe('sends to one chat are written in the order they were sent (#1444)', () => {
	const prompts = (wsConn: { send: { mock: { calls: [Record<string, unknown>][] } } }) =>
		wsConn.send.mock.calls.map(([frame]) => frame).filter((frame) => frame.type === 'query').map((frame) => frame.prompt);

	it('writes a send made just as a reload\'s restore settles after the send that waited for it', async () => {
		const { deps, wsConn } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat', isRestoringSession: true }));
		const sender = createMessageSender(deps);
		const first = sender.sendMessage('first');
		deps.update((s) => ({ ...s, isRestoringSession: false }));
		// Before the first send's restore poll resumes.
		const second = sender.sendMessage('second');
		expect(await first).toBe(true);
		expect(await second).toBe(true);
		expect(prompts(wsConn)).toEqual(['first', 'second']);
	});

	it('writes a send made while a voice call saves its settings after the send that is saving them', async () => {
		let saved!: () => void;
		voice.isCallActiveFor.mockImplementation((id: string) => id === 's1');
		context.persistVoiceContext.mockImplementationOnce(() => new Promise<void>((resolve) => { saved = resolve; }));
		voice.sendVoiceText.mockClear();
		try {
			const { deps } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
			const sender = createMessageSender(deps);
			const first = sender.sendMessage('first');
			const second = sender.sendMessage('second');
			await new Promise((resolve) => setTimeout(resolve, 20));
			expect(voice.sendVoiceText).not.toHaveBeenCalled();
			saved();
			expect(await first).toBe(true);
			expect(await second).toBe(true);
			expect(voice.sendVoiceText.mock.calls.map((call) => call[1])).toEqual(['first', 'second']);
		} finally {
			voice.isCallActiveFor.mockImplementation(() => false);
		}
	});

	it('does not hold a send to another chat behind a waiting one', async () => {
		let saved!: () => void;
		voice.isCallActiveFor.mockImplementation((id: string) => id === 's1');
		context.persistVoiceContext.mockImplementationOnce(() => new Promise<void>((resolve) => { saved = resolve; }));
		try {
			const { deps, wsConn } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
			const sender = createMessageSender(deps);
			const first = sender.sendMessage('to s1');
			deps.update((s) => ({ ...s, sessionId: 's2', title: 'Other chat' }));
			expect(await sender.sendMessage('to s2')).toBe(true);
			expect(prompts(wsConn)).toEqual(['to s2']);
			saved();
			expect(await first).toBe(true);
		} finally {
			voice.isCallActiveFor.mockImplementation(() => false);
		}
	});

	it('sends nothing, into either chat, when the chat a waiting send was made in is left', async () => {
		let saved!: () => void;
		voice.isCallActiveFor.mockImplementation((id: string) => id === 's1');
		context.persistVoiceContext.mockImplementationOnce(() => new Promise<void>((resolve) => { saved = resolve; }));
		voice.sendVoiceText.mockClear();
		try {
			const { deps, wsConn } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
			const sender = createMessageSender(deps);
			const first = sender.sendMessage('first');
			// A component that sends straight to the store, with no destination check.
			const second = sender.sendMessage('panel prompt');
			deps.update((s) => ({ ...s, sessionId: 's2', title: 'Other chat' }));
			saved();
			expect(await first).toBe(true);
			expect(await second).toBe(false);
			expect(voice.sendVoiceText.mock.calls.map((call) => call[1])).toEqual(['first']);
			expect(prompts(wsConn)).toEqual([]);
		} finally {
			voice.isCallActiveFor.mockImplementation(() => false);
		}
	});

	it('holds the next send until a compact-first send is admitted, so the socket cannot admit it first', async () => {
		let answer!: (value: unknown) => void;
		apiMocks.post.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
		const { deps, wsConn } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
		const sender = createMessageSender(deps);
		const first = sender.sendMessage('compact then this', { compactFirst: true });
		const second = sender.sendMessage('second');
		await new Promise((resolve) => setTimeout(resolve, 20));
		// The compact request is out but not yet admitted: nothing on the socket.
		expect(prompts(wsConn)).toEqual([]);
		answer({ turn_id: 'c', queued_turn_id: 'q', session_id: 's1' });
		expect(await first).toBe(true);
		expect(await second).toBe(true);
		expect(prompts(wsConn)).toEqual(['second']);
	});

	// Round 2 S2: admission, not elapsed time, ends a compact-first send's turn.
	it('keeps the next send behind a compact-first send whose admission takes longer than 10 s', async () => {
		vi.useFakeTimers();
		try {
			let answer!: (value: unknown) => void;
			apiMocks.post.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
			const { deps, wsConn } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
			const sender = createMessageSender(deps);
			const first = sender.sendMessage('compact then this', { compactFirst: true });
			const second = sender.sendMessage('second');
			await vi.advanceTimersByTimeAsync(11_000);
			expect(prompts(wsConn)).toEqual([]);
			answer({ turn_id: 'c', queued_turn_id: 'q', session_id: 's1' });
			expect(await first).toBe(true);
			expect(await second).toBe(true);
			expect(prompts(wsConn)).toEqual(['second']);
		} finally {
			vi.useRealTimers();
		}
	});

	it('refuses the later send, never the earlier one, when a compact-first answer never comes', async () => {
		vi.useFakeTimers();
		try {
			apiMocks.post.mockImplementationOnce(() => new Promise(() => {}));
			const { deps, wsConn } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
			const sender = createMessageSender(deps);
			void sender.sendMessage('compact then this', { compactFirst: true });
			const second = sender.sendMessage('second');
			await vi.advanceTimersByTimeAsync(16_000);
			expect(await second).toBe(false);
			expect(prompts(wsConn)).toEqual([]);
			expect(deps.getState().error).toContain('was not sent');
		} finally {
			vi.useRealTimers();
		}
	});

	it('writes a send made after a reserved place in line after the reserved send', async () => {
		const { deps, wsConn } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
		const sender = createMessageSender(deps);
		// The composer reserves at Send, then awaits its cold-cache check.
		const turn = sender.reserveSend();
		const panel = sender.sendMessage('panel prompt');
		await new Promise((resolve) => setTimeout(resolve, 20));
		expect(prompts(wsConn)).toEqual([]);
		expect(await sender.sendMessage('composer message', { turn })).toBe(true);
		expect(await panel).toBe(true);
		expect(prompts(wsConn)).toEqual(['composer message', 'panel prompt']);
	});

	// Round 2 S5: a reservation never lapses while its owner can still send.
	it('never lets a later send overtake a reserved place, however long its owner takes', async () => {
		vi.useFakeTimers();
		try {
			const { deps, wsConn } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
			const sender = createMessageSender(deps);
			// A generation choice reserves at the click, then its save is slow.
			const turn = sender.reserveSend();
			const panel = sender.sendMessage('panel prompt');
			await vi.advanceTimersByTimeAsync(16_000);
			expect(await panel).toBe(false);
			expect(prompts(wsConn)).toEqual([]);
			expect(await sender.sendMessage('picked option', { turn })).toBe(true);
			expect(prompts(wsConn)).toEqual(['picked option']);
		} finally {
			vi.useRealTimers();
		}
	});

	it('lets later sends go when a reserved place is given up', async () => {
		const { deps, wsConn } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
		const sender = createMessageSender(deps);
		const turn = sender.reserveSend();
		const panel = sender.sendMessage('panel prompt');
		turn.cancel();
		expect(await panel).toBe(true);
		expect(prompts(wsConn)).toEqual(['panel prompt']);
	});

	it('sends a new chat\'s second send to the chat its first send created, not as a second new chat', async () => {
		const { deps, wsConn, internal } = makeDeps(baseState({ worktreeIntent: 'local', sessionId: null, messages: [] }));
		const sender = createMessageSender(deps);
		expect(await sender.sendMessage('first')).toBe(true);
		const second = sender.sendMessage('second');
		await new Promise((resolve) => setTimeout(resolve, 120));
		expect(prompts(wsConn)).toEqual(['first']);
		// session_created echoes the first send's token: the chat adopts it.
		internal.pendingRequestId = null;
		internal.awaitingNewSession = false;
		deps.update((s) => ({ ...s, sessionId: 'created', title: 'first' }));
		expect(await second).toBe(true);
		const frames = wsConn.send.mock.calls.map(([frame]) => frame).filter((frame) => frame.type === 'query');
		expect(frames.map((frame) => [frame.prompt, frame.session_id ?? null])).toEqual([['first', null], ['second', 'created']]);
		expect(frames[1].request_id).toBeUndefined();
	});

	// Round 2 S3: an unadopted creation belongs to the lane, so a retry waits too.
	it('keeps a new chat\'s later sends, a retry included, unsent while the first send\'s chat is not adopted', async () => {
		vi.useFakeTimers();
		try {
			const { deps, wsConn, internal } = makeDeps(baseState({ worktreeIntent: 'local', sessionId: null, messages: [] }));
			const sender = createMessageSender(deps);
			expect(await sender.sendMessage('first')).toBe(true);
			const token = internal.pendingRequestId;
			const second = sender.sendMessage('second');
			await vi.advanceTimersByTimeAsync(16_000);
			expect(await second).toBe(false);
			expect(deps.getState().error).toContain('still being created');
			// Sent again at once: still behind the first creation.
			const retry = sender.sendMessage('second');
			await vi.advanceTimersByTimeAsync(1_000);
			expect(prompts(wsConn)).toEqual(['first']);
			await vi.advanceTimersByTimeAsync(15_000);
			expect(await retry).toBe(false);
			expect(prompts(wsConn)).toEqual(['first']);
			expect(internal.pendingRequestId).toBe(token);
		} finally {
			vi.useRealTimers();
		}
	});

	// Round 2 S6: one lane for the compose, before and after adoption.
	it('keeps a new chat\'s queued send ahead of one made just after the chat is adopted', async () => {
		const { deps, wsConn, internal } = makeDeps(baseState({ worktreeIntent: 'local', sessionId: null, messages: [] }));
		const sender = createMessageSender(deps);
		expect(await sender.sendMessage('A')).toBe(true);
		const b = sender.sendMessage('B');
		await new Promise((resolve) => setTimeout(resolve, 10));
		// session_created adopts A's chat; C is sent before B's next look.
		internal.pendingRequestId = null;
		internal.awaitingNewSession = false;
		deps.update((s) => ({ ...s, sessionId: 'created', title: 'A' }));
		const c = sender.sendMessage('C');
		expect(await b).toBe(true);
		expect(await c).toBe(true);
		const frames = wsConn.send.mock.calls.map(([frame]) => frame).filter((frame) => frame.type === 'query');
		expect(frames.map((frame) => [frame.prompt, frame.session_id ?? null])).toEqual([['A', null], ['B', 'created'], ['C', 'created']]);
	});

	it('does not turn a new chat\'s queued send into a second create when the first creation ends without a chat', async () => {
		const { deps, wsConn, internal } = makeDeps(baseState({ worktreeIntent: 'local', sessionId: null, messages: [] }));
		const sender = createMessageSender(deps);
		expect(await sender.sendMessage('A')).toBe(true);
		const b = sender.sendMessage('B');
		// The backend refused A's creation: its token is withdrawn, no chat.
		internal.pendingRequestId = null;
		internal.awaitingNewSession = false;
		expect(await b).toBe(false);
		expect(prompts(wsConn)).toEqual(['A']);
	});

	it('lets the next send go once a voice call\'s text frame is written, before its acknowledgement', async () => {
		let acknowledge!: (ok: boolean) => void;
		voice.isCallActiveFor.mockImplementation((id: string) => id === 's1');
		voice.sendVoiceText.mockClear();
		voice.sendVoiceText.mockImplementationOnce(() => new Promise<boolean>((resolve) => { acknowledge = resolve; }));
		try {
			const { deps } = makeDeps(baseState({ sessionId: 's1', title: 'Old chat' }));
			const sender = createMessageSender(deps);
			const first = sender.sendMessage('first');
			expect(await sender.sendMessage('second')).toBe(true);
			expect(voice.sendVoiceText.mock.calls.map((call) => call[1])).toEqual(['first', 'second']);
			// Lost: the first send reports false, so its words go back, and it is never written again.
			acknowledge(false);
			expect(await first).toBe(false);
			expect(voice.sendVoiceText).toHaveBeenCalledTimes(2);
		} finally {
			voice.isCallActiveFor.mockImplementation(() => false);
		}
	});
});
