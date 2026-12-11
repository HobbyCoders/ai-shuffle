import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const get = vi.hoisted(() => vi.fn());
const post = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/client', () => ({ api: { get, post, delete: vi.fn() } }));
const agentRefresh = vi.hoisted(() => vi.fn());
vi.mock('$lib/stores/agent.svelte', () => ({ ownerAgent: { refresh: agentRefresh } }));

import { agentActions } from './agentActions.svelte';
import { AgentActionError } from '$lib/api/owner-agent';

const HASH = 'b'.repeat(64);
function action(id: string, over: Record<string, unknown> = {}) {
	return {
		id, agent_id: 'a1', code: '1234', kind: 'mail.send', provider: 'gmail_connector', status: 'waiting',
		summary: `Send ${id}`, why: null, rule: 'ask', payload: { body: 'x' }, payload_hash: HASH,
		original_payload: null, edited: false, post_id: `action-${id}`, replaces_id: null, depends_on: null,
		decision: null, decided_via: null, attempts: 0, result: null, error: null, decided_at: null, executed_at: null,
		created_at: '2026-12-09T10:00:00Z', updated_at: '2026-12-09T10:00:00Z', card: { type: 'email', body: 'x' },
		...over
	};
}

/** Answer list requests from `rows` the way the server filters them. */
function serve(rows: () => Record<string, unknown>[]) {
	get.mockImplementation(async (path: string) => {
		const q = new URLSearchParams(path.split('?')[1]);
		const ids = q.get('ids')?.split(',');
		const needs = q.get('state') === 'needs_owner';
		const list = rows().filter((r) => (ids ? ids.includes(r.id as string) : true)
			&& (!needs || ['waiting', 'handed', 'unsure'].includes(r.status as string)));
		return { agent_id: 'a1', actions: list, remote: false };
	});
}

beforeEach(() => {
	get.mockReset();
	post.mockReset();
	agentRefresh.mockReset();
	agentActions.reset();
	vi.useFakeTimers();
});

afterEach(() => {
	vi.useRealTimers();
});

describe('agentActions store (#2261 phase 2)', () => {
	it('asks once for every card drawn at the same moment, with the waiting list', async () => {
		serve(() => [action('a'), action('b', { status: 'done', decision: 'approve' }), action('c', { status: 'handed' })]);
		agentActions.track(['a']);
		agentActions.track(['b']);
		await vi.advanceTimersByTimeAsync(60);
		const paths = get.mock.calls.map((c) => c[0]);
		expect(paths.filter((p: string) => p.includes('state=needs_owner'))).toHaveLength(1);
		expect(paths.filter((p: string) => p.includes('state=all'))).toEqual(['/owner/agent/actions?state=all&ids=a%2Cb&limit=100']);
		expect(agentActions.get('b')?.status).toBe('done');
		expect(agentActions.waiting.map((a) => a.id)).toEqual(['a', 'c']);
	});

	it('marks an id the server does not return as missing', async () => {
		serve(() => []);
		agentActions.track(['gone']);
		await vi.advanceTimersByTimeAsync(60);
		expect(agentActions.isMissing('gone')).toBe(true);
	});

	it('stores the decision at once, then asks for the list and the sidebar count again', async () => {
		let rows = [action('a')];
		serve(() => rows);
		agentActions.track(['a']);
		await vi.advanceTimersByTimeAsync(60);
		expect(agentActions.waiting).toHaveLength(1);
		const approved = action('a', { status: 'approved', decision: 'approve', decided_via: 'app', updated_at: '2026-12-09T11:00:00Z' });
		post.mockResolvedValueOnce({ action: approved, already: false });
		rows = [approved];
		const result = await agentActions.decide('a', 'approve', { expectedHash: HASH, requestId: 'r1' });
		expect(post).toHaveBeenCalledWith('/owner/agent/actions/a/decide', {
			decision: 'approve', expected_hash: HASH, edited_payload: null, request_id: 'r1'
		});
		expect(result.status).toBe('approved');
		expect(agentActions.get('a')?.status).toBe('approved');
		expect(agentActions.waiting).toHaveLength(0);
		await vi.advanceTimersByTimeAsync(0);
		expect(agentRefresh).toHaveBeenCalled();
		expect(get.mock.calls.length).toBeGreaterThan(2);
	});

	it('follows an approved send for a short while, then stops once it has finished', async () => {
		let rows = [action('a')];
		serve(() => rows);
		agentActions.track(['a']);
		await vi.advanceTimersByTimeAsync(60);
		const approved = action('a', { status: 'approved', decision: 'approve', decided_via: 'app', updated_at: '2026-12-09T11:00:00Z' });
		post.mockResolvedValueOnce({ action: approved, already: false });
		rows = [approved];
		await agentActions.decide('a', 'approve', { expectedHash: HASH, requestId: 'r1' });
		await vi.advanceTimersByTimeAsync(0);
		rows = [action('a', { status: 'done', decision: 'approve', decided_via: 'app', updated_at: '2026-12-09T11:00:05Z' })];
		await vi.advanceTimersByTimeAsync(2_100);
		expect(agentActions.get('a')?.status).toBe('done');
		const asked = get.mock.calls.length;
		await vi.advanceTimersByTimeAsync(40_000);
		expect(get.mock.calls.length).toBe(asked);
	});

	it('keeps the current version a refusal carries, so the card can redraw from it', async () => {
		serve(() => [action('a')]);
		agentActions.track(['a']);
		await vi.advanceTimersByTimeAsync(60);
		const current = action('a', { status: 'replaced', updated_at: '2026-12-09T12:00:00Z' });
		post.mockRejectedValueOnce({ status: 409, detail: 'x', body: { detail: { code: 'needs_card', message: 'This card was replaced.', action: current } } });
		const error = await agentActions.decide('a', 'approve', { expectedHash: HASH }).catch((e) => e);
		expect(error).toBeInstanceOf(AgentActionError);
		expect(error).toMatchObject({ code: 'needs_card', message: 'This card was replaced.' });
		expect(agentActions.get('a')?.status).toBe('replaced');
	});

	it('never lets an older answer replace a newer one', async () => {
		let rows = [action('a', { status: 'done', decision: 'approve', updated_at: '2026-12-09T12:00:00Z' })];
		serve(() => rows);
		agentActions.track(['a']);
		await vi.advanceTimersByTimeAsync(60);
		rows = [action('a', { status: 'waiting', updated_at: '2026-12-09T10:00:00Z' })];
		await agentActions.refresh();
		expect(agentActions.get('a')?.status).toBe('done');
	});

	it('keeps the last answer and says why when the agent’s worker cannot be reached', async () => {
		serve(() => [action('a')]);
		agentActions.track(['a']);
		await vi.advanceTimersByTimeAsync(60);
		get.mockRejectedValue({ status: 409, detail: 'x', body: { detail: { code: 'unavailable', message: "Your agent's worker can't be reached right now.", action: null } } });
		await agentActions.refresh();
		expect(agentActions.unavailable).toBe("Your agent's worker can't be reached right now.");
		expect(agentActions.get('a')?.status).toBe('waiting');
	});

	it('asks again every minute while watched, and stops when released', async () => {
		serve(() => [action('a')]);
		const stop = agentActions.watch();
		await vi.advanceTimersByTimeAsync(0);
		const first = get.mock.calls.length;
		await vi.advanceTimersByTimeAsync(60_000);
		expect(get.mock.calls.length).toBeGreaterThan(first);
		stop();
		const after = get.mock.calls.length;
		await vi.advanceTimersByTimeAsync(120_000);
		expect(get.mock.calls.length).toBe(after);
	});
});
