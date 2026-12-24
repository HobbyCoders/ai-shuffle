/**
 * Permission / question queue frames, session lock frames and api_error
 * reporting in ws-message-handlers.ts, driven through a STATEFUL harness: the
 * update() callbacks really fold into one ActiveSessionState and one attention
 * map, so these tests see what the modal queue and the sessions board show.
 */
import { describe, expect, it, vi } from 'vitest';
import { createMessageHandlers, type MessageHandlerDeps, type SessionAttention } from './ws-message-handlers';
import type { ActiveSessionState } from '../active-session';
import type { PermissionRequest } from '$lib/api/client';
import { get } from 'svelte/store';
import { vaultPending } from '../vault';

vi.mock('$lib/services/error-reporter', () => ({ reportClientError: vi.fn() }));
vi.mock('$lib/services/fix-with-ai', () => ({ startFixChat: vi.fn() }));
vi.mock('../notifications', () => ({ notify: { ingest: vi.fn(), error: vi.fn() } }));
vi.mock('./v2/feed-controller', () => ({
	feedController: { attach: vi.fn(), start: vi.fn(), stop: vi.fn(), restart: vi.fn(), isFeeding: vi.fn(() => false), invalidate: vi.fn() },
	OPTIMISTIC_STREAMING_ON: { isStreaming: true, optimisticStreaming: true },
}));

import { reportClientError } from '$lib/services/error-reporter';
import { notify } from '../notifications';

function perm(id: string, session_id = 'current'): PermissionRequest {
	return { request_id: id, session_id, tool_name: 'Bash', tool_input: { command: 'ls' } } as PermissionRequest;
}

function harness(initial: Partial<ActiveSessionState> = {}, extra: Partial<MessageHandlerDeps> = {}) {
	let state = {
		sessionId: 'current',
		error: null,
		pendingPermissions: [],
		deferredPermissions: [],
		pendingQuestions: [],
		...initial,
	} as unknown as ActiveSessionState;
	let attention = new Map<string, SessionAttention>();
	const deps = {
		update: (fn: (s: ActiveSessionState) => ActiveSessionState) => { state = fn(state); },
		getState: () => state,
		wsSend: vi.fn(() => true),
		streamingSessions: { update: vi.fn(), set: vi.fn() },
		backgroundPermissions: {
			update: (fn: (m: Map<string, SessionAttention>) => Map<string, SessionAttention>) => { attention = fn(attention); },
		},
		onNotifyWaitingForResponse: vi.fn(),
		...extra,
	} as unknown as MessageHandlerDeps;
	const { handleMessage } = createMessageHandlers(deps);
	return {
		handleMessage,
		deps,
		state: () => state,
		attention: () => attention,
		pendingIds: () => state.pendingPermissions.map((p) => p.request_id),
	};
}

describe('permission queue frames', () => {
	it('drops only the resolved requests of the open session, and tracks a background session as a count', () => {
		const h = harness({ pendingPermissions: [perm('a'), perm('b'), perm('c')] });

		h.handleMessage({ type: 'permission_queue_update', session_id: 'current', resolved_ids: ['a', 'c'], remaining_count: 1 });
		expect(h.pendingIds()).toEqual(['b']);

		// A background session's queue never touches the open modal queue; it
		// lights the sessions board with the remaining count and clears at zero.
		h.handleMessage({ type: 'permission_queue_update', session_id: 'bg', resolved_ids: ['b'], remaining_count: 2 });
		expect(h.pendingIds()).toEqual(['b']);
		expect(h.attention().get('bg')).toEqual({ count: 2, kind: 'permission' });
		h.handleMessage({ type: 'permission_queue_update', session_id: 'bg', resolved_ids: ['x'], remaining_count: 0 });
		expect(h.attention().has('bg')).toBe(false);
	});

	it('tracks the Vault waiting count from vault_changed (#1807)', () => {
		const h = harness();
		const counts = () => get(vaultPending);
		h.handleMessage({ type: 'vault_changed', session_id: 'bg', pending: 2 });
		expect(counts().get('bg')).toBe(2);
		// An older worker sends no count: the mark is left as it is.
		h.handleMessage({ type: 'vault_changed', session_id: 'bg' });
		expect(counts().get('bg')).toBe(2);
		h.handleMessage({ type: 'vault_changed', session_id: 'bg', pending: 0 });
		expect(counts().has('bg')).toBe(false);
	});

	// Every prompt reaches a page up to three times: the count the server keeps
	// (session_attention) and the prompt itself on two sockets.
	it.each([
		['permission', { type: 'permission_request', tool_name: 'Bash', tool_input: {} }],
		['question', { type: 'user_question', tool_use_id: 't', questions: [{ question: '?' }] }],
	] as const)('counts one background %s once, however many frames carry it', (kind, frame) => {
		const h = harness();
		const count = () => h.attention().get('bg')?.count;
		h.handleMessage({ type: 'session_attention', session_id: 'bg', count: 1, kind });
		h.handleMessage({ ...frame, session_id: 'bg', request_id: 'a' });
		h.handleMessage({ ...frame, session_id: 'bg', request_id: 'a' });
		expect(count()).toBe(1);
		h.handleMessage({ type: 'session_attention', session_id: 'bg', count: 2, kind });
		h.handleMessage({ ...frame, session_id: 'bg', request_id: 'b' });
		h.handleMessage({ ...frame, session_id: 'bg', request_id: 'b' });
		expect(count()).toBe(2);
		h.handleMessage({ type: 'session_attention', session_id: 'bg', count: 1, kind });
		expect(count()).toBe(1);
		h.handleMessage({ type: 'session_attention', session_id: 'bg', count: 0, kind });
		expect(h.attention().has('bg')).toBe(false);
	});

	it('counts different background prompts apart when no count came with them', () => {
		const h = harness();
		for (const request_id of ['a', 'a', 'b']) {
			h.handleMessage({ type: 'permission_request', session_id: 'bg', request_id, tool_name: 'Bash', tool_input: {} });
		}
		expect(h.attention().get('bg')).toMatchObject({ count: 2, kind: 'permission' });
	});

	it('a queue reply that lands after the chat was left never drops the other queue\'s prompts', () => {
		const h = harness();
		const permissions = (requests: unknown[]) => h.handleMessage({ type: 'pending_permissions', session_id: 'bg', requests });
		const questions = (items: unknown[]) => h.handleMessage({ type: 'pending_questions', session_id: 'bg', questions: items });

		permissions([perm('p', 'bg')]);
		questions([]);
		expect(h.attention().get('bg')).toEqual({ count: 1, kind: 'permission' });

		// One of each: the server's total stands, and a permission names it.
		h.handleMessage({ type: 'session_attention', session_id: 'bg', count: 2, kind: 'permission' });
		permissions([perm('p', 'bg')]);
		questions([{ request_id: 'q', questions: [] }]);
		expect(h.attention().get('bg')).toEqual({ count: 2, kind: 'permission' });

		permissions([]);
		expect(h.attention().has('bg')).toBe(false);
	});

	it('a deleted open chat leaves no attention behind, though leaving it records its prompts', () => {
		const h = harness({ pendingPermissions: [perm('a')] }, {
			appLoadSessions: vi.fn(),
			onNewChat: () => h.deps.backgroundPermissions.update(() => new Map([['current', { count: 1, kind: 'permission' }]])),
		});
		h.handleMessage({ type: 'user_session_deleted', session_id: 'current' });
		expect(h.attention().has('current')).toBe(false);
	});

	it('keeps the worker tag on a live request so a relayed prompt can name its worker (#1803)', () => {
		const h = harness();
		const tag = { worker_session_id: 'child-1', label: 'Task worker on DesktopWorker', worker_name: 'DesktopWorker', remote_approval_id: 'a'.repeat(32) };
		h.handleMessage({ type: 'permission_request', session_id: 'current', request_id: 'relayed', tool_name: 'Write', tool_input: { file_path: '/tmp/x' }, provider_agent: tag });
		expect(h.state().pendingPermissions[0].provider_agent).toEqual(tag);
	});

	it('keeps deferrable: false on a Switch model prompt and adds nothing to ordinary ones (#1881)', () => {
		const h = harness();
		h.handleMessage({ type: 'permission_request', session_id: 'current', request_id: 'switch', tool_name: 'ModelSwitch', tool_input: { model: 'gpt-6' }, deferrable: false });
		h.handleMessage({ type: 'permission_request', session_id: 'current', request_id: 'card', tool_name: 'Bash', tool_input: { command: 'ls' } });
		expect(h.state().pendingPermissions[0].deferrable).toBe(false);
		expect(h.state().pendingPermissions[1]).not.toHaveProperty('deferrable');
	});

	it('a live card starts one-shot and asks the pending projection how long an answer may be kept', async () => {
		const h = harness();
		h.handleMessage({ type: 'permission_request', session_id: 'current', request_id: 'a', tool_name: 'Bash', tool_input: { command: 'ls' } });
		h.handleMessage({ type: 'permission_request', session_id: 'current', request_id: 'b', tool_name: 'Edit', tool_input: { file_path: '/x' } });
		// The frame itself never offers a kept answer.
		expect(h.state().pendingPermissions.every((p) => !('remember_scopes' in p))).toBe(true);
		await Promise.resolve();
		// One refresh for the burst.
		const sends = (h.deps.wsSend as ReturnType<typeof vi.fn>).mock.calls.map(([f]) => (f as { type: string }).type);
		expect(sends.filter((t) => t === 'get_pending_permissions')).toHaveLength(1);

		h.handleMessage({
			type: 'pending_permissions',
			session_id: 'current',
			pending: [
				{ ...perm('a'), remember_scopes: ['none', 'session', 'profile'] },
				{ ...perm('b'), tool_name: 'Edit', remember_scopes: ['none'] },
			],
			deferred: [],
		});
		expect(h.state().pendingPermissions.map((p) => [p.request_id, p.remember_scopes])).toEqual([
			['a', ['none', 'session', 'profile']],
			['b', ['none']],
		]);
	});

	it('keeps a card whose answer was refused, with the reason and fresher scopes', () => {
		const h = harness({ pendingPermissions: [{ ...perm('a'), remember_scopes: ['none', 'session', 'profile'] }, perm('b')] });
		h.handleMessage({
			type: 'permission_response_ack', session_id: 'current', request_id: 'a',
			result: { error: 'Remember scope unavailable', remember_scopes: ['none', 'session'] },
		});
		const a = h.state().pendingPermissions.find((p) => p.request_id === 'a')!;
		expect(a.remember_scopes).toEqual(['none', 'session']);
		expect(a.answer_error).toMatch(/can't be saved for an agent here/);

		// Answered, or already gone: the card closes as before.
		h.handleMessage({ type: 'permission_response_ack', session_id: 'current', request_id: 'b', result: { error: 'Request not found' } });
		h.handleMessage({ type: 'permission_response_ack', session_id: 'current', request_id: 'a', result: { resolved: true, auto_resolved_count: 0, auto_resolved_ids: [] } });
		expect(h.pendingIds()).toEqual([]);
	});

	it('an echoed or background-session card asks for nothing', async () => {
		const h = harness({ pendingPermissions: [perm('a')] });
		h.handleMessage({ type: 'permission_request', session_id: 'current', request_id: 'a', tool_name: 'Bash', tool_input: { command: 'ls' } });
		h.handleMessage({ type: 'permission_request', session_id: 'other', request_id: 'z', tool_name: 'Bash', tool_input: { command: 'ls' } });
		await Promise.resolve();
		expect(h.deps.wsSend).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'get_pending_permissions' }));
	});

	it('accepts the requeue reply, which names requeued_ids and no resolved_ids (backend requeue_deferred_permissions)', () => {
		const h = harness({ pendingPermissions: [perm('a')], deferredPermissions: [perm('d')] });
		// Regression: `resolved_ids` is absent on this frame; the handler used to
		// call `.includes` on undefined and throw, aborting the dispatch.
		expect(() => h.handleMessage({
			type: 'permission_queue_update',
			session_id: 'current',
			requeued_ids: ['d'],
			remaining_count: 2,
		})).not.toThrow();
		expect(h.pendingIds()).toEqual(['a']);
		// The requeued request then arrives as a fresh permission_request and
		// moves from the deferred list into the modal queue exactly once.
		const rebroadcast = { type: 'permission_request', session_id: 'current', request_id: 'd', tool_name: 'Bash', tool_input: {} };
		h.handleMessage(rebroadcast);
		h.handleMessage(rebroadcast); // the device fan-out echo
		expect(h.pendingIds()).toEqual(['a', 'd']);
		expect(h.state().deferredPermissions).toEqual([]);
	});

	it.each(['permission_response_ack', 'permission_timeout'])(
		'%s removes that request only, and ignores a frame for another session',
		(type) => {
			const h = harness({ pendingPermissions: [perm('a'), perm('b')] });
			// Out-of-order: a late ack for a session this tab switched away from
			// shares a request id with the open queue; it must not close the modal.
			h.handleMessage({ type, session_id: 'previous', request_id: 'a' });
			expect(h.pendingIds()).toEqual(['a', 'b']);
			h.handleMessage({ type, session_id: 'current', request_id: 'a' });
			expect(h.pendingIds()).toEqual(['b']);
			// Without a session id (legacy frame) it applies to the open session.
			h.handleMessage({ type, request_id: 'b' });
			expect(h.pendingIds()).toEqual([]);
		}
	);

	it('keeps a question open when the answer could not be relayed, and closes it on any other failed ack', () => {
		const q = { request_id: 'q1', session_id: 'current', tool_use_id: 't', questions: [] };
		const h = harness({ pendingQuestions: [q] as never });
		h.handleMessage({ type: 'user_question_response_ack', session_id: 'current', request_id: 'q1', success: false, reason: 'relay_offline' });
		expect(h.state().pendingQuestions).toHaveLength(1);
		expect(notify.error).toHaveBeenCalledOnce();
		// Another session's ack is ignored even when the id matches.
		h.handleMessage({ type: 'user_question_timeout', session_id: 'other', request_id: 'q1' });
		expect(h.state().pendingQuestions).toHaveLength(1);
		h.handleMessage({ type: 'user_question_response_ack', session_id: 'current', request_id: 'q1', success: false, reason: 'not_pending' });
		expect(h.state().pendingQuestions).toHaveLength(0);
	});
});
