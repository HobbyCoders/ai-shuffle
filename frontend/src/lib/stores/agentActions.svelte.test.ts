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

	it('stops following an approval once the conversation is left', async () => {
		const rows = [action('a')];
		serve(() => rows);
		const stop = agentActions.watch();
		const release = agentActions.track(['a']);
		await vi.advanceTimersByTimeAsync(60);
		const approved = action('a', { status: 'approved', decision: 'approve', updated_at: '2026-12-09T11:00:00Z' });
		post.mockResolvedValueOnce({ action: approved, already: false });
		rows[0] = approved;
		await agentActions.decide('a', 'approve', { expectedHash: HASH });
		await vi.advanceTimersByTimeAsync(0);
		release();
		stop();
		const after = get.mock.calls.length;
		await vi.advanceTimersByTimeAsync(40_000);
		expect(get.mock.calls.length).toBe(after);
	});

	it('forgets every answer and decision on reset, asks nothing by itself, and asks again for cards still drawn', async () => {
		serve(() => [action('a')]);
		const release = agentActions.track(['a']);
		await vi.advanceTimersByTimeAsync(60);
		post.mockImplementationOnce(() => new Promise(() => {}));
		void agentActions.decide('a', 'approve', { expectedHash: HASH }).catch(() => {});
		expect(agentActions.busy('a')).toBe('approve');
		agentActions.reset();
		expect(agentActions.get('a')).toBeUndefined();
		expect(agentActions.busy('a')).toBeNull();
		expect(agentActions.waiting).toEqual([]);
		const asked = get.mock.calls.length;
		await vi.advanceTimersByTimeAsync(120_000);
		expect(get.mock.calls.length).toBe(asked);
		await agentActions.refresh();
		expect(get.mock.calls.some((c) => String(c[0]).includes('ids=a'))).toBe(true);
		expect(agentActions.get('a')?.status).toBe('waiting');
		release();
	});

	it('locks one decision per action, and reuses its id only for the same tap after no definite answer', async () => {
		serve(() => [action('a', { status: 'unsure', attempts: 1 })]);
		agentActions.track(['a'])();
		await vi.advanceTimersByTimeAsync(60);
		let fail!: () => void;
		post.mockImplementationOnce(() => new Promise((_, reject) => { fail = () => reject({ status: 409, detail: 'x', body: { detail: { code: 'unavailable', message: 'x', action: null } } }); }));
		const first = agentActions.decide('a', 'send_again', { expectedHash: HASH });
		// A second tap while the first is on its way sends nothing.
		const second = agentActions.decide('a', 'send_again', { expectedHash: HASH });
		expect(post).toHaveBeenCalledTimes(1);
		fail();
		await expect(first).rejects.toMatchObject({ code: 'unavailable' });
		await expect(second).rejects.toMatchObject({ code: 'unavailable' });
		const id = post.mock.calls[0][1].request_id;
		post.mockRejectedValueOnce({ status: 409, detail: 'x', body: { detail: { code: 'refused', message: 'x', action: null } } });
		await agentActions.decide('a', 'done', { expectedHash: HASH }).catch(() => {});
		// Another decision is another request.
		expect(post.mock.calls[1][1].request_id).not.toBe(id);
	});

	it('sends the attempt count with Send again, and takes a tap whose row moved on as delivered', async () => {
		let rows = [action('a', { status: 'unsure', decision: 'approve', attempts: 1 })];
		serve(() => rows);
		agentActions.track(['a']);
		await vi.advanceTimersByTimeAsync(60);
		let lose!: () => void;
		post.mockImplementationOnce(() => new Promise((_, reject) => { lose = () => reject(new TypeError('Failed to fetch')); }));
		const tap = agentActions.decide('a', 'send_again', { expectedHash: HASH });
		expect(post.mock.calls[0][1]).toMatchObject({ decision: 'send_again', expected_attempts: 1 });
		const first = post.mock.calls[0][1].request_id;
		// It went out and ended unsure again (one more attempt, same text); its reply is lost.
		rows = [action('a', { status: 'unsure', decision: 'send_again', attempts: 2, updated_at: '2026-12-09T12:30:00Z' })];
		await agentActions.refresh();
		lose();
		// No "couldn't reach, try again": the row shows the tap went through.
		await expect(tap).resolves.toMatchObject({ status: 'unsure', attempts: 2 });
		// Another tap is a new, informed send, made on the new count.
		post.mockResolvedValueOnce({ action: action('a', { status: 'approved', decision: 'send_again', attempts: 2, updated_at: '2026-12-09T12:31:00Z' }), already: false });
		await agentActions.decide('a', 'send_again', { expectedHash: HASH });
		expect(post.mock.calls[1][1]).toMatchObject({ expected_attempts: 2 });
		expect(post.mock.calls[1][1].request_id).not.toBe(first);
		// Only a resend carries the count.
		post.mockResolvedValueOnce({ action: action('a', { status: 'done', decision: 'done', attempts: 2, updated_at: '2026-12-09T12:32:00Z' }), already: false });
		await agentActions.decide('a', 'done', { expectedHash: HASH });
		expect(post.mock.calls[2][1]).not.toHaveProperty('expected_attempts');
	});

	it('refuses a Send again from a second copy still drawing the old attempt count, and redraws it', async () => {
		// The server, as #2277 plus the attempt check answers: a resend on another count is a stale card.
		let row = action('a', { status: 'unsure', decision: 'approve', attempts: 1 });
		let sends = 0;
		serve(() => [row]);
		post.mockImplementation(async (_path: string, body: Record<string, unknown>) => {
			if (body.expected_attempts !== row.attempts)
				throw { status: 409, detail: 'x', body: { detail: { code: 'needs_card', message: 'This was already sent again since that card was shown; look at it again.', action: row } } };
			sends += 1;
			row = action('a', { status: 'unsure', decision: 'send_again', attempts: row.attempts + 1, updated_at: `2026-12-09T12:3${sends}:00Z` });
			throw new TypeError('Failed to fetch'); // Sent, ended unsure again; the reply is lost.
		});
		agentActions.track(['a']);
		await vi.advanceTimersByTimeAsync(60);
		// A second device: its own copy of the store, drawing the same row.
		vi.resetModules();
		const other = (await import('./agentActions.svelte')).agentActions;
		other.track(['a']);
		await vi.advanceTimersByTimeAsync(60);
		expect(other.get('a')?.attempts).toBe(1);

		await agentActions.decide('a', 'send_again', { expectedHash: HASH }).catch(() => {});
		await vi.advanceTimersByTimeAsync(0);
		expect(sends).toBe(1);
		expect(agentActions.get('a')?.attempts).toBe(2);
		// The old copy taps: refused, nothing sent, and it now holds the current row.
		const stale = await other.decide('a', 'send_again', { expectedHash: HASH }).catch((e) => e);
		expect(stale).toMatchObject({ code: 'needs_card' });
		expect(sends).toBe(1);
		expect(other.get('a')?.attempts).toBe(2);
		// Its next tap is made on what it now shows.
		await other.decide('a', 'send_again', { expectedHash: HASH }).catch(() => {});
		expect(post.mock.calls.at(-1)?.[1]).toMatchObject({ expected_attempts: 2 });
		expect(sends).toBe(2);
		other.reset();
	});

	it('drops a row a by-id answer no longer has, and one a decision finds gone', async () => {
		let rows = [action('a'), action('b')];
		serve(() => rows);
		agentActions.track(['a', 'b']);
		await vi.advanceTimersByTimeAsync(60);
		expect(agentActions.get('a')?.status).toBe('waiting');
		// The agent was retired on another device: its actions are gone.
		rows = [action('b')];
		await agentActions.refresh();
		expect(agentActions.get('a')).toBeUndefined();
		expect(agentActions.isMissing('a')).toBe(true);
		expect(agentActions.waiting.map((w) => w.id)).toEqual(['b']);
		// Only the decision's 404 says so here: the list asked after it gets no answer.
		get.mockImplementation(() => new Promise(() => {}));
		post.mockRejectedValueOnce({ status: 404, detail: 'x', body: { detail: { code: 'not_found', message: 'That action does not exist.', action: null } } });
		await agentActions.decide('b', 'approve', { expectedHash: HASH }).catch(() => {});
		expect(agentActions.get('b')).toBeUndefined();
		expect(agentActions.isMissing('b')).toBe(true);
	});
});
