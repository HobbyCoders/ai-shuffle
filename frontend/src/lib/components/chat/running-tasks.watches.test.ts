/** Watch rows for the running-tasks panel (#371 step 3). */
import { describe, it, expect } from 'vitest';
import {
	buildWatchRows,
	chatExistsFrom,
	chatsToConfirm,
	listedInChat,
	visibleWatches,
	watchCount,
	watchesForChat,
	watchKey,
	watchSummary
} from './running-tasks';

const base = { what: 'Inbox', last_fired_at: null, cost_usd: 0, can_pause: true, can_stop: true };

describe('buildWatchRows', () => {
	it('carries where a watch runs, and fences a row mid-move (#565)', () => {
		const [placed, fenced] = buildWatchRows([
			{ ...base, id: 'a', status: 'active', placement_device_id: 'dev_server', worker_id: 'ServerWorker' },
			{ ...base, id: 'b', status: 'paused', reason: 'Transfer pending', placement_device_id: 'dev_desktop', worker_id: 'transfer:dev_server', can_pause: false }
		]);
		expect(placed).toMatchObject({ placementDeviceId: 'dev_server', workerId: 'ServerWorker', transferTo: null, canPause: true, canStop: true });
		// A fenced row does not run; the server ignores Pause, Resume and Stop on it.
		expect(fenced).toMatchObject({
			state: 'paused',
			transferTo: 'dev_server',
			workerId: null,
			reason: null,
			canPause: false,
			canResume: false,
			canStop: false
		});
	});

	it('keeps active and paused watches in server order and drops stopped ones', () => {
		const rows = buildWatchRows([
			{ ...base, id: 'a', status: 'active' },
			{ ...base, id: 'b', status: 'stopped', can_pause: false, can_stop: false },
			{ ...base, id: 'c', status: 'paused', can_pause: false, reason: 'Fired too often' }
		]);
		expect(rows.map((r) => [r.id, r.state])).toEqual([['a', 'active'], ['c', 'paused']]);
		expect(rows[0]).toMatchObject({ canPause: true, canResume: false, canStop: true, reason: null });
		expect(rows[1]).toMatchObject({ canPause: false, canResume: true, canStop: true, reason: 'Fired too often' });
	});

	it('keeps a watch stopped here as Stopped, with no actions', () => {
		const [row] = buildWatchRows([{ ...base, id: 'a', status: 'stopped', can_stop: false }], { stoppedHere: new Set(['a']) });
		expect(row).toMatchObject({ state: 'stopped', canPause: false, canResume: false, canStop: false });
	});

	it('marks a stop in flight and ignores a failure reason while active', () => {
		const [row] = buildWatchRows([{ ...base, id: 'a', status: 'active', reason: 'timeout' }], { stopping: new Set([watchKey('a')]) });
		expect(row.state).toBe('stopping');
		expect(row.reason).toBeNull();
		expect(row.canStop).toBe(false);
	});

	it('falls back to the description, and reads cost, budget and the reporting chat', () => {
		const [row] = buildWatchRows([
			{ id: 'a', status: 'active', what: '  ', description: 'GitHub CI on main', last_fired_at: '2026-10-01T00:00:00Z', cost_usd: 1.5, daily_budget_usd: 2, creating_session_id: 's1' }
		]);
		expect(row).toMatchObject({ name: 'GitHub CI on main', costUsd: 1.5, dailyBudgetUsd: 2, sessionId: 's1', lastFiredAt: Date.parse('2026-10-01T00:00:00Z') });
	});
});

describe('watches a chat lists', () => {
	const rows = buildWatchRows([
		{ ...base, id: 'own', status: 'active', creating_session_id: 'chat-x' },
		{ ...base, id: 'other', status: 'paused', can_pause: false, creating_session_id: 'chat-y' },
		{ ...base, id: 'gone', status: 'active', creating_session_id: 'chat-deleted' },
		{ ...base, id: 'checking', status: 'active', creating_session_id: 'chat-unloaded' },
		// A row synced from an offline worker names no creating chat.
		{ ...base, id: 'synced', status: 'active', creating_session_id: null }
	]);
	const listed = new Set(['chat-x', 'chat-y']);
	const answers: Record<string, boolean> = { 'chat-deleted': false };
	const exists = chatExistsFrom(listed, (id) => answers[id] ?? null);
	const ids = (chat: string | null) => watchesForChat(rows, chat, exists).map((r) => r.id);

	it('lists a watch in the chat that created it, not in another chat', () => {
		expect(ids('chat-x')).toEqual(['own', 'gone', 'synced']);
		expect(ids('chat-y')).toEqual(['other', 'gone', 'synced']);
	});

	it('lists a watch whose creating chat is gone, or not named, in every chat', () => {
		expect(listedInChat('chat-deleted', 'chat-x', exists)).toBe(true);
		expect(listedInChat('chat-deleted', null, exists)).toBe(true);
		expect(listedInChat(null, 'chat-x', exists)).toBe(true);
		expect(ids(null)).toEqual(['gone', 'synced']);
	});

	it('holds a watch back only while its chat is still being looked up', () => {
		expect(exists('chat-unloaded')).toBeNull();
		expect(listedInChat('chat-unloaded', 'chat-x', exists)).toBe(false);
		// Its own chat lists it whatever the lookup says.
		expect(listedInChat('chat-unloaded', 'chat-unloaded', exists)).toBe(true);
		const answered = chatExistsFrom(listed, (id) => (id === 'chat-unloaded' ? false : answers[id] ?? null));
		expect(listedInChat('chat-unloaded', 'chat-x', answered)).toBe(true);
	});

	it('looks up only creating chats the sessions list cannot vouch for', () => {
		expect(chatsToConfirm(rows, 'chat-x', listed).sort()).toEqual(['chat-deleted', 'chat-unloaded']);
		expect(chatsToConfirm(rows, 'chat-unloaded', listed)).toEqual(['chat-deleted']);
	});

	it('counts and sums up only the watches a chat lists', () => {
		// chat-y: its own paused watch, the deleted chat's and the synced one.
		const shown = watchesForChat(rows, 'chat-y', exists);
		expect(watchSummary(shown)).toBe('3 watches · 1 paused');
		// chat-x does not count chat-y's paused watch.
		expect(watchSummary(watchesForChat(rows, 'chat-x', exists))).toBe('3 watches');
		expect(visibleWatches(shown, 'watches', '')).toHaveLength(3);
		// With every named chat known to exist, chat-x counts its own and the unnamed one.
		const allKnown = chatExistsFrom(new Set(['chat-x', 'chat-y', 'chat-deleted', 'chat-unloaded']), () => null);
		expect(watchCount(watchesForChat(rows, 'chat-x', allKnown).length)).toBe('2 watches');
		expect(watchesForChat(rows, 'chat-x', allKnown).map((r) => r.id)).toEqual(['own', 'synced']);
	});
});

describe('watch labels', () => {
	const now = Date.parse('2026-10-24T12:00:00Z');

	it('shows watches under All and Watches only, and searches their names', () => {
		const rows = buildWatchRows([{ ...base, id: 'a', status: 'active', what: 'Mail from Alex' }]);
		expect(visibleWatches(rows, 'all', '')).toHaveLength(1);
		expect(visibleWatches(rows, 'watches', 'alex')).toHaveLength(1);
		expect(visibleWatches(rows, 'watches', 'bob')).toHaveLength(0);
		expect(visibleWatches(rows, 'agents', '')).toHaveLength(0);
		expect(visibleWatches(rows, 'shell', '')).toHaveLength(0);
	});
});
